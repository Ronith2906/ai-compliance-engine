import json

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text

from app.agents.intake import IntakeOutput, check_output
from app.api.routes import get_intake
from app.models.db import AgentRun, Document, HumanDecision, Rule
from app.playbook.seed import seed


@pytest.fixture
def api(sessions):
    from app.main import app

    seed()
    with TestClient(app, raise_server_exceptions=False) as client:
        yield client
    app.dependency_overrides.clear()


def fake_model(**output):
    """Stands in for Claude only; the quote checks are the real ones."""
    base = {"as_of_date": None, "nav": None, "positions": [], "disciplinary_event": None}
    parsed = IntakeOutput.model_validate(base | output)
    from app.main import app

    app.dependency_overrides[get_intake] = lambda: lambda t: check_output(parsed, t, "fake-model")


def upload(api, pdf, source=None):
    data = {"source_values": json.dumps(source)} if source is not None else {}
    return api.post("/upload", files={"file": ("doc.pdf", pdf, "application/pdf")}, data=data)


def nav_model():
    fake_model(document_type="nav_statement", nav={"value": "10,062,000", "quote": "Net Asset Value 10,062,000"})


def test_nav_breach_end_to_end(api, make_pdf, sessions):
    nav_model()
    pdf = make_pdf("Example Fund", "Net Asset Value 10,062,000")
    body = upload(api, pdf, {"nav": 10000000}).json()
    assert body["status"] == "escalated" and body["assigned_to"] == ["Fund Operations Manager"]
    assert [r["rule_id"] for r in body["fired_rules"]] == ["NAV-MISMATCH-50BPS"]
    assert "62" in body["summary"] and body["not_checked"] == []

    replayed = api.get(f"/replay/{body['document_id']}").json()
    assert [t["event_type"] for t in replayed["timeline"]] == [
        "document_received", "text_extracted", "intake_completed", "worker_completed", "supervisor_decided",
    ]
    assert replayed["supervisor_decision_reproduced"] and replayed["evidence_valid"]
    assert replayed["human_decisions"][0]["status"] == "pending"

    chain = api.get("/verify-chain").json()
    assert chain["valid"] and chain["head_hash"] == body["evidence_head"]["hash"]
    assert upload(api, pdf, {"nav": 10000000}).json()["previous_document_ids"] == [body["document_id"]]
    with sessions() as s:
        assert s.scalar(select(func.count()).select_from(AgentRun)) == 4


def test_nav_within_tolerance_passes(api, make_pdf, sessions):
    nav_model()
    body = upload(api, make_pdf("Net Asset Value 10,062,000"), {"nav": "10061999.5"}).json()
    assert body["status"] == "passed" and body["fired_rules"] == []
    with sessions() as s:
        assert s.scalar(select(func.count()).select_from(HumanDecision)) == 0


def test_nothing_to_compare_against_is_not_a_pass(api, make_pdf):
    nav_model()
    body = upload(api, make_pdf("Net Asset Value 10,062,000")).json()
    assert body["status"] == "escalated" and body["escalation_categories"] == ["could_not_verify"]


def test_position_change_flags_the_cco(api, make_pdf):
    fake_model(document_type="position_report", positions=[{"name": "ACME", "value": "106", "quote": "ACME 106"}])
    body = upload(api, make_pdf("ACME 106"), {"prior_positions": {"ACME": 100}}).json()
    assert body["assigned_to"] == ["CCO"] and body["fired_rules"][0]["action"]["type"] == "flag"


@pytest.mark.parametrize("disclosed,status", [(True, "escalated"), (False, "passed")])
def test_form_adv_disciplinary_event(api, make_pdf, disclosed, status):
    fake_model(document_type="form_adv", disciplinary_event={"disclosed": disclosed, "quote": "There are no disciplinary events"})
    body = upload(api, make_pdf("There are no disciplinary events to report")).json()
    assert body["status"] == status
    assert body["assigned_to"] == (["Human Reviewer"] if disclosed else [])


@pytest.mark.parametrize("setup", [
    lambda: fake_model(document_type="other"),
    lambda: fake_model(document_type="form_adv"),
    lambda: fake_model(document_type="form_adv", disciplinary_event={"disclosed": False, "quote": "invented"}),
    lambda: fake_model(document_type="form_adv", disciplinary_event={"disclosed": False, "quote": "Some text"}),
])
def test_uncheckable_documents_escalate(api, make_pdf, setup):
    setup()
    body = upload(api, make_pdf("Some text")).json()
    assert body["status"] == "escalated" and body["escalation_categories"] == ["could_not_verify"]


def test_unreadable_item_11_tick_marks_never_pass(api, make_pdf):
    """Real Part 1A filings: the questions are in the text, the Yes/No marks are not."""
    fake_model(document_type="form_adv", disciplinary_event={"disclosed": False, "quote": "There are no events"})
    pdf = make_pdf("Do any of the events below involve you or any of your supervised persons?", "There are no events")
    body = upload(api, pdf).json()
    assert body["status"] == "escalated" and "tick marks" in str(body["not_checked"])


def test_pages_that_repeat_earlier_pages_are_not_duplicated(monkeypatch):
    from types import SimpleNamespace

    from app import pipeline

    texts = ["one\n" * 300, "one\n" * 300 + "two\n", "one\n" * 300 + "two\nthree", "Header\n1", "Header\n2"]
    pages = [SimpleNamespace(extract_text=lambda t=t: t) for t in texts]
    monkeypatch.setattr(pipeline, "PdfReader", lambda _: SimpleNamespace(pages=pages))
    text, problem = pipeline.extract_text(b"")
    assert text.split() == ["one"] * 300 + ["two", "three", "Header", "1", "Header", "2"] and problem is None


def test_blank_and_damaged_pdfs_escalate_without_calling_the_model(api, make_pdf):
    from app.main import app

    app.dependency_overrides[get_intake] = lambda: lambda t: pytest.fail("model was called")
    for data in (make_pdf(), b"%PDF-1.7 garbage"):
        body = upload(api, data).json()
        assert body["status"] == "escalated"


def test_crash_is_recorded_and_sent_to_a_human(api, make_pdf, sessions):
    from app.main import app

    def explode(_):
        raise RuntimeError("secret detail")

    app.dependency_overrides[get_intake] = lambda: explode
    response = upload(api, make_pdf("x"))
    assert response.status_code == 500 and "secret" not in response.text
    replayed = api.get(f"/replay/{response.json()['detail']['document_id']}").json()
    assert replayed["outcome"] == "failed" and replayed["human_decisions"][0]["status"] == "pending"
    with sessions() as s:
        assert s.scalar(select(Document.status)) == "failed"


@pytest.mark.parametrize("source", ['{"nav": NaN}', '{"nav": 1, "nav": 2}', '{"typo": 1}', "[", '{"nav": "abc"}', "[1]"])
def test_bad_source_values_are_rejected(api, make_pdf, source):
    r = api.post("/upload", files={"file": ("d.pdf", make_pdf("x"))}, data={"source_values": source})
    assert r.status_code == 422


def test_other_bad_requests(api):
    assert upload(api, b"hello").status_code == 415
    assert api.get("/replay/00000000-0000-0000-0000-000000000000").status_code == 404
    assert api.get("/replay/nope").status_code == 422


def test_replay_exposes_tampering(api, make_pdf, sessions):
    nav_model()
    body = upload(api, make_pdf("Net Asset Value 10,062,000"), {"nav": 10000000}).json()
    with sessions.begin() as s:
        s.execute(text("ALTER TABLE evidence_entries DISABLE TRIGGER USER"))
        s.execute(text(
            "UPDATE evidence_entries SET payload = jsonb_set(payload, '{decision,status}', '\"passed\"') "
            "WHERE event_type = 'supervisor_decided'"
        ))
    replayed = api.get(f"/replay/{body['document_id']}").json()
    assert not replayed["evidence_valid"] and not replayed["supervisor_decision_reproduced"]
    assert api.get("/verify-chain").json()["valid"] is False


def test_seed_is_repeatable_and_rules_are_immutable(api, sessions):
    assert seed() == 0
    with sessions() as s:
        assert s.scalar(select(func.count()).select_from(Rule)) == 3
        with pytest.raises(Exception, match="append-only"):
            s.execute(text("UPDATE rules SET precedence = 99"))


def test_migration_matches_the_models(sessions):
    from alembic import command
    from alembic.config import Config

    command.check(Config("alembic.ini"))
