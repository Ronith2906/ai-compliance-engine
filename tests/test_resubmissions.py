from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import text

from app.supervisor.engine import decide
from app.users import add_user
from tests.test_api import BY, api, fake_model, nav_model, upload  # noqa: F401  (api is a fixture)

CHANGED = "source_values_changed"
OPS, CO = "Fund Operations Manager", "Compliance Officer"


@pytest.fixture
def send(api, make_pdf):  # noqa: F811
    nav_model()
    pdf = make_pdf("Net Asset Value 10,062,000")
    return lambda nav, data=pdf: upload(api, data, {} if nav is None else {"nav": nav}).json()


@pytest.fixture
def people(api, sessions):  # noqa: F811
    with sessions.begin() as s:
        return {r: {"Authorization": f"Bearer {add_user(s, r, roles=[r], **BY)[1]}"} for r in (OPS, CO)}


def sign(api, people, doc, role, **changes):  # noqa: F811
    body = {"decision": "accepted", "rationale": "Typo", "document_sha256": doc["sha256"]} | changes
    return api.post(f"/decisions/{doc['human_decision_ids'][role]}", json=body, headers=people[role])


def test_changing_the_number_until_it_passes_reaches_a_person(api, send, people):  # noqa: F811
    first, second = send(10000000), send(10062000)
    assert second["status"] == "escalated" and second["escalation_categories"] == [CHANGED]
    assert second["assigned_to"] == [CO, OPS]  # the role that saw the breach hears about it too
    assert "different source values" in second["summary"] and "10000000" not in second["summary"]
    detail = api.get(f"/decisions/{second['human_decision_ids'][OPS]}", headers=people[OPS]).json()
    assert "10000000" in detail["reasons"][0]["reason"] and "10062000" in detail["reasons"][0]["reason"]
    [other] = detail["other_uploads_of_this_document"]
    assert other["document_id"] == first["document_id"] and other["uploaded_by"] == "Uma"
    older = api.get(f"/decisions/{first['human_decision_ids'][OPS]}", headers=people[OPS]).json()
    assert older["other_uploads_of_this_document"][0]["document_id"] == second["document_id"]
    replayed = api.get(f"/replay/{second['document_id']}").json()
    assert replayed["supervisor_decision_reproduced"] and replayed["human_decisions_match_evidence"]


def test_flagged_even_after_a_pass_and_against_every_upload(send):
    assert send(10062000)["status"] == "passed"
    assert CHANGED in send(10062001)["escalation_categories"]
    assert send(10062000)["escalation_categories"] == [CHANGED]


@pytest.mark.parametrize("before,after,flagged", [
    (10062000, "10062000.00", False), (None, 10062000, False), (10062000, None, True),
])
def test_what_counts_as_a_different_number(send, before, after, flagged):
    send(before)
    assert (CHANGED in send(after)["escalation_categories"]) is flagged


def test_accepting_needs_the_source_and_then_the_same_numbers_pass(api, send, people):  # noqa: F811
    send(10000000)
    second = send(10062000)
    assert sign(api, people, second, CO).status_code == 422
    sign(api, people, second, CO, manual_check="Custodian statement")
    assert send(10062000)["status"] == "escalated"  # still one role to go
    done = sign(api, people, second, OPS, manual_check="Administrator email").json()
    assert done["document_status"] == "accepted"
    confirmed = send(10062000)
    assert confirmed["status"] == "passed"
    inputs = api.get(f"/replay/{confirmed['document_id']}").json()["timeline"][-1]["payload"]["inputs"]
    assert inputs["source_values_changed"]["numbers_confirmed_on"] == second["document_id"]
    assert CHANGED in send(10000000)["escalation_categories"]
    assert CHANGED in send(10062001)["escalation_categories"]


def test_a_rejected_change_is_not_a_confirmation(api, send, people):  # noqa: F811
    send(10000000)
    second = send(10062000)
    for role in (CO, OPS):
        sign(api, people, second, role, decision="rejected")
    assert send(10062000)["escalation_categories"] == [CHANGED]


def test_edited_file_with_the_same_text_still_matches(api, send, make_pdf, sessions):  # noqa: F811
    send(10000000)
    with sessions.begin() as s:  # blanking text for a deletion request must not hide it either
        s.execute(text("UPDATE documents SET text = NULL"))
    second = send(10062000, make_pdf("Net Asset Value 10,062,000") + b"\n% edited")
    assert second["previous_document_ids"] == [] and second["escalation_categories"] == [CHANGED]
    assert send(10062000, make_pdf("Another fund", "Net Asset Value 10,062,000"))["status"] == "passed"


def test_unreadable_scans_do_not_match_each_other(send, make_pdf):
    send(1, make_pdf())
    assert CHANGED not in send(2, make_pdf() + b"\n% other")["escalation_categories"]


def test_positions_ignore_spelling_but_not_omission(api, make_pdf):  # noqa: F811
    fake_model(document_type="position_report", positions=[{"name": "ACME", "value": "101", "quote": "ACME 101"}])

    def go(prior):
        return upload(api, make_pdf("ACME 101"), {"prior_positions": prior})

    go({"ACME": 100, "SOLD": 7})
    assert CHANGED not in go({" acme ": "100.0", "sold": 7}).json()["escalation_categories"]
    assert go({"ACME": 100}).json()["escalation_categories"] == [CHANGED]
    assert go({"ACME": 100, "acme": 101}).status_code == 422


def test_uploads_at_the_same_moment_cannot_both_slip_through(api, send):  # noqa: F811
    with ThreadPoolExecutor(6) as pool:
        docs = list(pool.map(send, [10062000 + i for i in range(6)]))
    assert sum(d["status"] == "passed" for d in docs) <= 1
    assert api.get("/verify-chain").json()["valid"]


def test_a_crash_does_not_hide_the_change(api, send, people):  # noqa: F811
    from app.api.routes import get_intake
    from app.main import app

    send(10000000)
    app.dependency_overrides[get_intake] = lambda: lambda _: 1 / 0
    document_id = send(10062000)["detail"]["document_id"]
    replayed = api.get(f"/replay/{document_id}").json()
    assert [d["assigned_to"] for d in replayed["human_decisions"]] == [CO, OPS]
    assert {r["category"] for r in replayed["human_decisions"][0]["reasons"]} == {CHANGED, "could_not_verify"}
    assert replayed["human_decisions_match_evidence"]


def test_reviewer_who_uploaded_it_before_is_noted(api, sessions, make_pdf, send, people):  # noqa: F811
    with sessions.begin() as s:
        token = add_user(s, "Jo", roles=[CO], permissions=["upload"], **BY)[1]
    jo = {"Authorization": f"Bearer {token}"}
    upload(api, make_pdf("Net Asset Value 10,062,000"), {"nav": 10000000}, headers=jo)
    doc = send(10062000)
    r = sign(api, people | {CO: jo}, doc, CO, manual_check="Statement").json()
    assert "also uploaded this same document" in r["independence"]


def test_evidence_from_before_this_version_replays_the_same():
    assert decide({"as_of": "2026-01-01", "facts": {}, "rules": [], "gaps": []})["escalation_categories"] == ["could_not_verify"]


def test_older_documents_are_matched_after_the_upgrade(send, sessions, make_pdf):
    from alembic import command
    from alembic.config import Config

    from app.models.db import get_engine

    send(10000000)
    send(1, make_pdf())
    get_engine().dispose()
    command.downgrade(Config("alembic.ini"), "0003")
    command.upgrade(Config("alembic.ini"), "head")
    with sessions() as s:
        assert [bool(h) for h in s.scalars(text("SELECT text_sha256 FROM documents ORDER BY created_at"))] == [True, False]
    edited = make_pdf("Net Asset Value 10,062,000") + b"\n% edited"
    assert send(10062000, edited)["escalation_categories"] == [CHANGED]
