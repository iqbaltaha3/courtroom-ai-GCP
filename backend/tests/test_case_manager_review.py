"""Verify factual-review repairs receive the rejected draft and retain useful failure details."""

import pytest

from app.database import cases
from app.services.run_context import RunContext, current_run
from app.simulation import audit_triage, case_manager
from app.simulation.models import CaseManagerReport, FindingTriage, FindingVerdict, JudicialReview


@pytest.fixture
def case_record(tmp_path, monkeypatch):
    """Provide a small original record without calling live research or models."""
    token = current_run.set(RunContext(tmp_path / "case.db"))
    cases.init_schema()
    conn = cases.get_connection()
    cases.bulk_insert_pages(
        conn,
        [
            {
                "doc_type": "allegation",
                "doc_name": "fir.pdf",
                "page_number": 1,
                "text": "Alice alleges an assault by Bob. The occurrence time is not stated.",
                "source_hash": "test",
            }
        ],
    )
    monkeypatch.setattr(case_manager, "review_original_batches", lambda *args: [])

    def no_live_triage(*args, **kwargs):
        raise RuntimeError("Triage is unavailable in legacy tests")

    monkeypatch.setattr(audit_triage, "call_structured", no_live_triage)
    yield conn
    conn.close()
    current_run.reset(token)


def report(narrative):
    """Build a typed case report suitable for testing the review handoff."""
    return CaseManagerReport(
        case_caption="Alice and Bob",
        parties={"complainant": "Alice"},
        court_and_stage="Investigation",
        neutral_factual_narrative=narrative,
        procedural_stage="investigation",
        decision_scope="Preliminary assessment",
        alleged_offences=[],
        evidence_matrix=[],
        witness_matrix=[],
        timeline_summary=[],
        key_gaps_and_inconsistencies=[],
        document_inventory=["fir.pdf"],
    )


def test_revision_receives_previous_draft_and_original_source(case_record, monkeypatch):
    """The correction request must contain the original source, draft, and factual review."""
    rejected = report(
        "Alice alleges an assault by Bob at 10 pm. This is an alleged occurrence described in the FIR."
    )
    corrected = report(
        "Alice alleges an assault by Bob. The occurrence time is not stated in the supplied original record."
    )
    calls = []

    def generate(system, user, schema, **kwargs):
        """Reject the invented time, then approve the corrected draft."""
        if schema is CaseManagerReport:
            assert "model" not in kwargs  # Drafting uses the routine Flash model.
            calls.append(user)
            return rejected if len(calls) == 1 else corrected
        assert kwargs["model"] == case_manager.GEMINI_REASONING_MODEL
        return JudicialReview(
            acceptable=len(calls) > 1,
            material_errors=["The occurrence time is unsupported."] if len(calls) == 1 else [],
            corrections_required=["Remove the invented 10 pm time."] if len(calls) == 1 else [],
            strengths=[],
        )

    monkeypatch.setattr(case_manager, "call_structured", generate)
    assert case_manager.stage_case_manager()["ok"]
    assert "PREVIOUS DRAFT TO CORRECT" in calls[1]
    assert "10 pm" in calls[1] and "Remove the invented 10 pm time" in calls[1]
    assert "The occurrence time is not stated" in calls[1]
    assert "10 pm" not in cases.get_report(case_record, "case_manager")


def test_exhausted_reviews_explain_failure_without_publishing(case_record, monkeypatch):
    """After two revisions, save diagnostics and report the exact unresolved factual problem."""
    draft = report(
        "Alice alleges an assault by Bob at 10 pm. The report claims that this occurrence time is established."
    )

    def generate(system, user, schema, **kwargs):
        """Always reject the unsupported occurrence time."""
        if schema is CaseManagerReport:
            return draft
        return JudicialReview(
            acceptable=False,
            material_errors=["Unsupported occurrence time"],
            corrections_required=["Do not infer time from registration time"],
            strengths=[],
        )

    monkeypatch.setattr(case_manager, "call_structured", generate)
    with pytest.raises(ValueError, match="Review findings: Unsupported occurrence time"):
        case_manager.stage_case_manager()
    assert cases.get_report(case_record, "case_manager") is None
    for attempt in (1, 2, 3):
        assert cases.get_artifact(case_record, f"case_manager_audit_{attempt}")["acceptable"] is False
        assert cases.get_artifact(case_record, f"case_manager_draft_{attempt}")


PAYMENT = (
    "the date for execution and registration of sale deed was extended for one month "
    "and last date was fixed as 5-2-\n2019. On that day defendants paid Rs.5,00,000/- to plaintiff."
)
THREAT = "threatening to sell, alienate, transfer or mortgage the suit land"
PAYMENT_QUOTE = "last date was fixed as 5-2-2019. On that day defendants paid Rs.5,00,000/- to plaintiff."
FINDINGS = [
    "P1: Payment was on 05-01-2019, not 05-02-2019.",
    "P1: On that day is ambiguous.",
    "P1: Sell or transfer omits alienate and mortgage.",
]


@pytest.fixture
def civil_record(case_record):
    """Use the split OCR date and full threatened-acts list from the incident."""
    case_record.execute("UPDATE pages SET text = ?", (PAYMENT + "\n" + THREAT,))
    case_record.commit()
    return case_record


def verdict(index, kind, quote=PAYMENT_QUOTE):
    return FindingVerdict(
        index=index,
        verdict=kind,
        page_ref="P1",
        source_quote=quote,
        reasoning="The event follows the fixed date; preserve the source wording.",
    )


def stub_flow(monkeypatch, findings, verdicts, *, accepted=False, error=False):
    """Stub both model entry points and capture the complete model-call sequence."""
    calls = []
    draft = report(
        "The civil plaint alleges payment on 05-02-2019, following the fixed date. "
        "The defendants were threatening to sell or transfer the suit land."
    )

    def generate(system, user, schema, **kwargs):
        calls.append((schema, user, kwargs))
        if schema is CaseManagerReport:
            return draft
        assert schema is JudicialReview
        return JudicialReview(
            acceptable=accepted, material_errors=findings, corrections_required=[], strengths=[]
        )

    def triage(system, user, schema, **kwargs):
        calls.append((schema, user, kwargs))
        assert schema is FindingTriage
        assert kwargs["temperature"] == 0
        assert kwargs["model"] == case_manager.GEMINI_REASONING_MODEL
        if error:
            raise RuntimeError("Triage failed")
        return FindingTriage(verdicts=verdicts)

    monkeypatch.setattr(case_manager, "call_structured", generate)
    monkeypatch.setattr(audit_triage, "call_structured", triage)
    return calls


@pytest.mark.parametrize("ambiguous", [True, False])
def test_source_checked_findings_do_not_stop_run(civil_record, monkeypatch, ambiguous):
    kinds = ["not_supported", "source_ambiguous" if ambiguous else "not_supported", "minor_omission"]
    stub_flow(
        monkeypatch,
        FINDINGS,
        [verdict(i, kind, THREAT if i == 2 else PAYMENT_QUOTE) for i, kind in enumerate(kinds)],
    )
    assert case_manager.stage_case_manager()["ok"] is True
    published = cases.get_report(civil_record, "case_manager")
    assert published
    assert ("Source ambiguities noted in audit" in published) is ambiguous
    notes = cases.get_artifact(civil_record, "case_manager_audit_notes_1")
    assert [n["verdict"] for n in notes] == kinds
    # Preserve the raw main review even when triage permits publication.
    assert cases.get_artifact(civil_record, "case_manager_audit_1")["material_errors"] == FINDINGS


def test_unverifiable_quote_still_blocks(civil_record, monkeypatch):
    calls = stub_flow(
        monkeypatch, FINDINGS[:1], [verdict(0, "not_supported", "This quote is absent from the record.")]
    )
    with pytest.raises(ValueError, match="Review findings: " + FINDINGS[0]):
        case_manager.stage_case_manager()
    assert cases.get_report(civil_record, "case_manager") is None
    assert sum(schema is FindingTriage for schema, _, _ in calls) == 3


def test_supported_verdict_still_blocks(civil_record, monkeypatch):
    stub_flow(monkeypatch, FINDINGS[:1], [verdict(0, "supported")])
    with pytest.raises(ValueError, match="Case Manager factual audit found unresolved material errors"):
        case_manager.stage_case_manager()
    assert cases.get_report(civil_record, "case_manager") is None


def test_triage_error_keeps_legacy_behaviour(civil_record, monkeypatch):
    stub_flow(monkeypatch, FINDINGS[:1], [], error=True)
    with pytest.raises(ValueError) as exc:
        case_manager.stage_case_manager()
    assert str(exc.value) == (
        "Case Manager factual audit found unresolved material errors; analysis stopped. "
        "Review findings: " + FINDINGS[0]
    )
    assert cases.get_report(civil_record, "case_manager") is None


def test_partial_downgrade(civil_record, monkeypatch):
    stub_flow(monkeypatch, FINDINGS[:2], [verdict(0, "not_supported"), verdict(1, "supported")])
    with pytest.raises(ValueError) as exc:
        case_manager.stage_case_manager()
    assert str(exc.value).endswith("Review findings: " + FINDINGS[1])
    assert FINDINGS[0] not in str(exc.value)
    assert cases.get_report(civil_record, "case_manager") is None


def test_accepted_first_pass_makes_no_triage_call(civil_record, monkeypatch):
    calls = stub_flow(monkeypatch, [], [], accepted=True)
    source_calls = []
    monkeypatch.setattr(
        case_manager, "review_original_batches", lambda *args: source_calls.append(args) or []
    )
    assert case_manager.stage_case_manager()["ok"] is True
    assert [schema for schema, _, _ in calls] == [CaseManagerReport, JudicialReview]
    assert len(source_calls) == 1
    assert source_calls[0][2] == "case_manager_source_audit_1"
    assert cases.get_artifact(civil_record, "case_manager_audit_notes_1") is None
    assert "Source ambiguities noted in audit" not in cases.get_report(civil_record, "case_manager")


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("5-2-\n2019", "5-2-2019"), ("“Said date” – ‘Payment’", "\"said date\"-'payment'")],
)
def test_norm(raw, expected):
    assert audit_triage._norm(raw) == expected


def test_revision_gets_rejected_findings_note(civil_record, monkeypatch):
    calls = stub_flow(monkeypatch, FINDINGS[:2], [verdict(0, "not_supported"), verdict(1, "supported")])
    with pytest.raises(ValueError):
        case_manager.stage_case_manager()
    drafts = [user for schema, user, _ in calls if schema is CaseManagerReport]
    assert len(drafts) == 3
    for user in drafts[1:]:
        assert "REVIEWER FINDINGS REJECTED AFTER SOURCE CHECK" in user
        assert FINDINGS[0] in user
        assert "PREVIOUS DRAFT TO CORRECT" in user


def test_original_batch_rejection_is_not_triaged(civil_record, monkeypatch):
    calls = stub_flow(monkeypatch, [], [], accepted=True)
    monkeypatch.setattr(
        case_manager, "review_original_batches", lambda *args: ["P1: Original-page contradiction"]
    )
    with pytest.raises(ValueError, match="Original-page contradiction"):
        case_manager.stage_case_manager()
    assert all(schema is not FindingTriage for schema, _, _ in calls)
    assert cases.get_report(civil_record, "case_manager") is None


def test_missing_verdict_keeps_finding_blocking(civil_record, monkeypatch):
    stub_flow(monkeypatch, FINDINGS[:1], [])
    with pytest.raises(ValueError, match="Review findings: " + FINDINGS[0]):
        case_manager.stage_case_manager()


def test_rejection_without_findings_keeps_legacy_behaviour(civil_record, monkeypatch):
    calls = stub_flow(monkeypatch, [], [])
    with pytest.raises(ValueError, match="reviewer rejected the report without specific corrections"):
        case_manager.stage_case_manager()
    assert all(schema is not FindingTriage for schema, _, _ in calls)
