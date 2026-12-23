import json
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError

from app.evidence.store import EvidenceStore
from app.models.db import Document, HumanDecision
from app.pipeline import recover_interrupted
from app.reviewers import add_reviewer, deactivate_reviewer
from tests.test_api import api, fake_model, nav_model, upload  # noqa: F401  (api is a fixture)


@pytest.fixture
def people(api, sessions):  # noqa: F811
    with sessions.begin() as s:
        return {
            name: add_reviewer(s, name, roles)
            for name, roles in {
                "Fay": ["Fund Operations Manager"], "Cody": ["CCO"], "Olu": ["Compliance Officer"],
                "Duo": ["CCO", "Compliance Officer"],
            }.items()
        }


def auth(people, name):
    return {"Authorization": f"Bearer {people[name][1]}"}


def nav_breach(api, make_pdf):  # noqa: F811
    nav_model()
    return upload(api, make_pdf("Net Asset Value 10,062,000"), {"nav": 10000000}).json()


def two_roles(api, make_pdf):  # noqa: F811
    """A position breach (CCO) plus a position nobody could check (Compliance Officer)."""
    fake_model(document_type="position_report", positions=[
        {"name": "ACME", "value": "106", "quote": "ACME 106"}, {"name": "NEWCO", "value": "5", "quote": "NEWCO 5"},
    ])
    return upload(api, make_pdf("ACME 106", "NEWCO 5"), {"prior_positions": {"ACME": 100}}).json()


def decide(api, people, who, doc, role, decision="accepted", **changes):  # noqa: F811
    body = {"decision": decision, "rationale": "Known timing difference", "document_sha256": doc["sha256"]} | changes
    return api.post(f"/decisions/{doc['human_decision_ids'][role]}", json=body, headers=auth(people, who))


def test_accepting_a_breach_end_to_end(api, make_pdf, people):  # noqa: F811
    doc = nav_breach(api, make_pdf)
    queue = api.get("/decisions", headers=auth(people, "Fay")).json()
    [item] = queue["items"]
    assert item["document_id"] == doc["document_id"] and "62" in item["summary"] and item["filename"] == "doc.pdf"
    detail = api.get(f"/decisions/{item['decision_id']}", headers=auth(people, "Fay")).json()
    assert detail["checks"][0]["detail"]["quote"] and detail["rules"][0]["approver"]

    r = decide(api, people, "Fay", doc, "Fund Operations Manager", rationale="  Known timing\x00 difference ")
    assert r.status_code == 200, r.text
    assert r.json()["document_status"] == "accepted" and r.json()["roles_outstanding"] == []

    replayed = api.get(f"/replay/{doc['document_id']}").json()
    last = replayed["timeline"][-1]
    assert last["event_type"] == "human_decided" and last["payload"]["reviewer_name"] == "Fay"
    assert last["payload"]["decided_on"]["hash"] == doc["evidence_head"]["hash"]
    assert replayed["human_decisions_match_evidence"] and replayed["evidence_valid"]
    assert replayed["supervisor_decision_reproduced"] and replayed["outcome"] == "decided"
    assert api.get("/decisions", headers=auth(people, "Fay")).json()["items"] == []
    assert len(api.get("/decisions?status=decided", headers=auth(people, "Fay")).json()["items"]) == 1


def test_every_role_must_decide_and_a_rejection_wins(api, make_pdf, people):  # noqa: F811
    doc = two_roles(api, make_pdf)
    first = decide(api, people, "Cody", doc, "CCO", "rejected").json()
    assert first["document_status"] == "escalated" and first["roles_outstanding"] == ["Compliance Officer"]
    assert api.get(f"/replay/{doc['document_id']}").json()["human_decisions_match_evidence"]
    second = decide(api, people, "Olu", doc, "Compliance Officer", manual_check="Read the custodian statement").json()
    assert second["document_status"] == "rejected"


def test_accepting_something_unchecked_needs_a_manual_check_and_stays_visible(api, make_pdf, people):  # noqa: F811
    doc = two_roles(api, make_pdf)
    refused = decide(api, people, "Olu", doc, "Compliance Officer", manual_check="  ")
    assert refused.status_code == 422 and "NEWCO" in refused.text
    decide(api, people, "Olu", doc, "Compliance Officer", manual_check="Read the custodian statement")
    assert decide(api, people, "Cody", doc, "CCO").json()["document_status"] == "accepted_unverified"


def test_one_person_with_two_roles_signs_twice_and_it_is_recorded(api, make_pdf, people):  # noqa: F811
    doc = two_roles(api, make_pdf)
    assert decide(api, people, "Duo", doc, "CCO").json()["document_status"] == "escalated"
    decide(api, people, "Duo", doc, "Compliance Officer", manual_check="x")
    last = api.get(f"/replay/{doc['document_id']}").json()["timeline"][-1]["payload"]
    assert last["same_reviewer_also_signed_for"] == ["CCO"]


def test_two_roles_deciding_at_the_same_moment_always_finish_the_document(api, make_pdf, people, sessions):  # noqa: F811
    for _ in range(8):
        doc, gate = two_roles(api, make_pdf), threading.Barrier(2)

        def go(args):
            gate.wait()
            return decide(api, people, *args, manual_check="x").status_code

        with ThreadPoolExecutor(2) as pool:
            codes = list(pool.map(go, [("Cody", doc, "CCO"), ("Olu", doc, "Compliance Officer")]))
        assert codes == [200, 200]
        with sessions() as s:
            assert s.get(Document, doc["document_id"]).status == "accepted_unverified"
    assert api.get("/verify-chain").json()["valid"]


def test_the_same_decision_twice_at_once_counts_once(api, make_pdf, people):  # noqa: F811
    doc = nav_breach(api, make_pdf)
    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(lambda d: decide(api, people, "Fay", doc, "Fund Operations Manager", d),
                                ["accepted", "rejected"] * 2))
    assert sorted(r.status_code for r in results) == [200, 409, 409, 409]
    winner = next(r for r in results if r.status_code == 200).json()
    loser = next(r for r in results if r.status_code == 409).json()
    assert loser["detail"]["existing"]["decision"] == winner["decision"]


def test_who_may_decide(api, make_pdf, people, sessions):  # noqa: F811
    doc = nav_breach(api, make_pdf)
    url = f"/decisions/{doc['human_decision_ids']['Fund Operations Manager']}"
    assert api.get("/decisions").status_code == 401
    assert api.get("/decisions", headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert decide(api, people, "Cody", doc, "Fund Operations Manager").status_code == 403
    assert api.get(url, headers=auth(people, "Cody")).status_code == 403
    assert api.get("/decisions", headers=auth(people, "Cody")).json()["items"] == []
    missing = "/decisions/00000000-0000-0000-0000-000000000000"
    assert api.get(missing, headers=auth(people, "Fay")).status_code == 404
    with sessions.begin() as s:
        assert deactivate_reviewer(s, people["Fay"][0].id) and not deactivate_reviewer(s, people["Fay"][0].id)
    assert decide(api, people, "Fay", doc, "Fund Operations Manager").status_code == 401


@pytest.mark.parametrize("changes", [
    {"rationale": "   "}, {"document_sha256": "0" * 64}, {"decision": "approve"}, {"extra": 1},
])
def test_bad_decisions_are_refused_and_leave_no_trace(api, make_pdf, people, changes):  # noqa: F811
    doc = nav_breach(api, make_pdf)
    before = api.get("/verify-chain").json()["head_seq"]
    assert decide(api, people, "Fay", doc, "Fund Operations Manager", **changes).status_code == 422
    assert api.get("/verify-chain").json()["head_seq"] == before


def test_a_failed_document_can_be_resolved_but_never_looks_checked(api, make_pdf, people):  # noqa: F811
    from app.api.routes import get_intake
    from app.main import app

    def explode(_):
        raise RuntimeError

    app.dependency_overrides[get_intake] = lambda: explode
    document_id = upload(api, make_pdf("x")).json()["detail"]["document_id"]
    [item] = api.get("/decisions", headers=auth(people, "Olu")).json()["items"]
    assert item["document_id"] == document_id and "nothing was checked" in item["summary"]
    doc = {"sha256": item["document_sha256"], "human_decision_ids": {"Compliance Officer": item["decision_id"]}}
    r = decide(api, people, "Olu", doc, "Compliance Officer", manual_check="Read all pages")
    assert r.json()["document_status"] == "accepted_unverified"
    replayed = api.get(f"/replay/{document_id}").json()
    assert replayed["outcome"] == "failed" and replayed["human_decisions_match_evidence"]


def test_database_refuses_to_change_or_invent_decisions(api, make_pdf, people, sessions):  # noqa: F811
    doc = nav_breach(api, make_pdf)
    pending = "UPDATE human_decisions SET "
    for statement in (
        pending + "status = 'decided'", pending + "reasons = '[]'", pending + "assigned_to = 'CCO'",
        "DELETE FROM human_decisions", "TRUNCATE human_decisions", "DELETE FROM reviewers",
        "INSERT INTO human_decisions (id, document_id, assigned_to, status, reasons) "
        "SELECT gen_random_uuid(), document_id, 'CCO', 'decided', '[]' FROM human_decisions",
    ):
        with pytest.raises(DBAPIError), sessions.begin() as s:
            s.execute(text(statement))
    decide(api, people, "Fay", doc, "Fund Operations Manager")
    with pytest.raises(DBAPIError, match="final"), sessions.begin() as s:
        s.execute(text(pending + "decision = 'rejected'"))


@pytest.mark.parametrize("statement", [
    "UPDATE human_decisions SET decision = 'rejected'", "UPDATE human_decisions SET decided_by = 'Someone Else'",
    "UPDATE documents SET status = 'passed'", "DELETE FROM human_decisions",
])
def test_replay_flags_tables_that_disagree_with_the_evidence(api, make_pdf, people, sessions, statement):  # noqa: F811
    doc = nav_breach(api, make_pdf)
    decide(api, people, "Fay", doc, "Fund Operations Manager")
    with sessions.begin() as s:
        s.execute(text("ALTER TABLE human_decisions DISABLE TRIGGER USER"))
        s.execute(text(statement))
    replayed = api.get(f"/replay/{doc['document_id']}").json()
    assert replayed["human_decisions_match_evidence"] is False and replayed["evidence_valid"] is True


def test_reviewers_are_logged_without_their_token(people, sessions):
    reviewer, token = people["Fay"]
    with sessions() as s:
        payloads = json.dumps([r[0] for r in s.execute(text("SELECT payload FROM evidence_entries"))])
        assert "Fay" in payloads and token not in payloads and reviewer.token_sha256 not in payloads
    with sessions() as s, pytest.raises(ValueError, match="unknown role"):
        add_reviewer(s, "Typo", ["Compliance Oficer"])


def test_interrupted_documents_reach_a_person_and_finished_ones_are_left_alone(api, make_pdf, sessions):  # noqa: F811
    done = nav_breach(api, make_pdf)
    with sessions.begin() as s:
        stuck = Document(filename="x.pdf", sha256="0" * 64, size_bytes=1, source_values={}, status="processing")
        s.add(stuck)
        s.flush()
        EvidenceStore(s).append("document_received", {}, stuck.id)
    assert recover_interrupted(sessions) == 0  # may still be running
    assert recover_interrupted(sessions, timedelta(0)) == 1
    with sessions() as s:
        assert s.get(Document, stuck.id).status == "failed"
        assert s.scalar(select(HumanDecision.assigned_to).where(HumanDecision.document_id == stuck.id)) == "Compliance Officer"
        assert s.get(Document, done["document_id"]).status == "escalated"


def test_a_late_error_cannot_overwrite_a_finished_document(api, make_pdf, sessions, monkeypatch):  # noqa: F811
    from app import pipeline

    nav_model()
    monkeypatch.setattr(pipeline, "summarise", lambda _: 1 / 0)
    r = upload(api, make_pdf("Net Asset Value 10,062,000"), {"nav": 10000000})
    assert r.status_code == 500
    with sessions() as s:
        assert s.scalar(select(Document.status)) == "escalated"
        assert list(s.scalars(select(HumanDecision.assigned_to))) == ["Fund Operations Manager"]
