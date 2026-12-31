import json

import pytest
from fastapi.testclient import TestClient

from app.agents.claim_intake import ClaimIntakeOutput, ClaimIntakeResult, check_claim_output, claim_output_schema
from app.api.routes import get_claim_intake
from app.playbook.seed import seed
from app.users import add_user

BY = {"by": "Test", "reason": "Test setup"}

NOTES = (
    "Section 12 of the lease requires the tenant to indemnify the landlord for fire from tenant operations. "
    "The fire marshal places the origin at the fryer. The tenant's manager told the marshal the suppression "
    "system had been tagged out of service for a week. The tenant is Hearth & Rye LLC, insured with Foundry "
    "Commercial. Indemnity of $28,400 was paid to the insured on June 30, 2026."
)


def desk(**overrides):
    base = {
        "decision": "release", "liability_score": 0.95, "collectability": 0.92, "net_recovery": 19938.96,
        "days_to_deadline": 870, "adverse_party_named": True, "proof_of_payment": True,
        "signals": {"contractual_indemnity": True, "adverse_admission": True, "insured_statement": False},
    }
    return base | overrides


def reading(**output):
    base = {"signals": {}, "adverse_party": None, "payment_proof": None}
    return ClaimIntakeOutput.model_validate(base | output)


GOOD = dict(
    signals={
        "contractual_indemnity": {"present": True, "quote": "Section 12 of the lease requires the tenant to indemnify"},
        "adverse_admission": {"present": True, "quote": "suppression system had been tagged out of service for a week"},
    },
    adverse_party={"name": "Hearth & Rye LLC", "quote": "The tenant is Hearth & Rye LLC"},
    payment_proof={"quote": "Indemnity of $28,400 was paid to the insured"},
)


def test_only_quoted_signals_survive():
    out = reading(signals={
        "witness": {"present": True, "quote": "A neighbour saw the tenant leave the fryer on"},
        "contractual_indemnity": {"present": True, "quote": "Section 12 of the lease"},
        "citation": {"present": False, "quote": None},
    })
    result = check_claim_output(out, NOTES, "fake")
    assert set(result.signals) == {"contractual_indemnity"}
    assert result.rejected == [{"item": "signal witness", "reason": "quote not found in the claim notes"}]


def test_adverse_party_quote_must_name_the_party():
    out = reading(adverse_party={"name": "Foundry Commercial", "quote": "The tenant is Hearth & Rye LLC"})
    result = check_claim_output(out, NOTES, "fake")
    assert result.adverse_party is None and result.rejected[0]["item"] == "adverse_party"


def test_schema_lists_every_signal():
    schema = claim_output_schema()
    assert schema["properties"]["signals"]["required"] == [
        "citation", "impact_consistent", "insured_statement", "adverse_admission", "witness", "word_vs_word",
        "contractual_indemnity",
    ]


@pytest.fixture
def api(sessions):
    from app.main import app

    seed()
    with sessions.begin() as s:
        _, feed = add_user(s, "Recovery Desk feed", permissions=["upload"], kind="system", **BY)
        _, examiner = add_user(s, "Rae Examiner", roles=["Recovery Examiner"], **BY)
        _, manager = add_user(s, "Max Manager", roles=["Claims Manager"], **BY)
    with TestClient(app, raise_server_exceptions=False, headers={"Authorization": f"Bearer {feed}"}) as client:
        client.tokens = {"examiner": examiner, "manager": manager}
        yield client
    app.dependency_overrides.clear()


def fake(output=None, error=None):
    from app.main import app

    if error:
        app.dependency_overrides[get_claim_intake] = lambda: lambda t: ClaimIntakeResult(model="fake", error=error)
    else:
        parsed = reading(**output)
        app.dependency_overrides[get_claim_intake] = lambda: lambda t: check_claim_output(parsed, t, "fake-model")


def assess(api, claim_id="CLM-19550", **desk_overrides):
    body = {"claim_id": claim_id, "notes": NOTES, "desk": desk(**desk_overrides)}
    return api.post("/claims/assess", content=json.dumps(body), headers={"Content-Type": "application/json"})


def test_high_value_release_goes_to_claims_manager_with_ai_citations(api):
    fake(GOOD)
    body = assess(api).json()
    assert body["status"] == "escalated"
    assert body["assigned_to"] == ["Claims Manager"]
    assert [r["rule_id"] for r in body["fired_rules"]] == ["SUBRO-HIGH-VALUE"]
    assert set(body["ai_reading"]["signals"]) == {"contractual_indemnity", "adverse_admission"}
    assert body["facts"]["unsupported_signal_count"] == 0
    latest = api.get("/claims/CLM-19550/latest").json()
    assert latest["document_id"] == body["document_id"]
    replay = api.get(f"/replay/{body['document_id']}").json()
    assert replay["evidence_valid"] and replay["supervisor_decision_reproduced"]


def test_signal_the_ai_cannot_cite_goes_to_recovery_examiner(api):
    fake(GOOD)
    body = assess(api, net_recovery=5000, signals={"contractual_indemnity": True, "witness": True}).json()
    assert body["assigned_to"] == ["Recovery Examiner"]
    assert body["facts"]["unsupported_signal_count"] == 1
    witness = next(c for c in body["checks"] if c["item"] == "signal witness")
    assert witness["detail"]["result"] == "unsupported"


def test_small_supported_release_passes(api):
    fake(GOOD)
    body = assess(api, net_recovery=5000).json()
    assert body["status"] == "passed" and body["assigned_to"] == []


def test_closed_file_is_logged_but_not_escalated(api):
    fake({"signals": {}, "adverse_party": None, "payment_proof": None})
    body = assess(api, decision="close", net_recovery=0, adverse_party_named=False, signals={}).json()
    assert body["status"] == "passed"


def test_no_ai_reading_goes_to_a_person(api):
    fake(error="ANTHROPIC_API_KEY is not set")
    body = assess(api, net_recovery=5000).json()
    assert body["status"] == "escalated"
    assert "could_not_verify" in body["escalation_categories"]


def test_reviewer_signs_off_through_decisions(api):
    fake(GOOD)
    body = assess(api).json()
    decision_id = body["human_decision_ids"]["Claims Manager"]
    manager = {"Authorization": f"Bearer {api.tokens['manager']}"}
    signed = api.post(f"/decisions/{decision_id}", headers=manager, json={
        "decision": "accepted", "rationale": "Lease section 12 read", "document_sha256": body["sha256"],
    })
    assert signed.status_code == 200, signed.text
    replay = api.get(f"/replay/{body['document_id']}", headers=manager).json()
    assert replay["document_status"] == "accepted"


def test_floats_and_unknown_fields_are_refused(api):
    fake(GOOD)
    body = {"claim_id": "CLM-1", "notes": NOTES, "desk": desk(extra=1)}
    response = api.post("/claims/assess", content=json.dumps(body), headers={"Content-Type": "application/json"})
    assert response.status_code == 422
