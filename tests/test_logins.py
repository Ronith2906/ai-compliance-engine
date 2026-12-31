import hashlib
import json
import subprocess
import sys
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError

from app import auth, config, users
from app.evidence.store import EvidenceStore
from app.models.db import Document, User
from tests.test_api import BY, api, fake_model, nav_model, upload  # noqa: F401  (api is a fixture)

ROLE = "Fund Operations Manager"


@pytest.fixture
def new_user(api, sessions):  # noqa: F811
    def make(name, **access):
        with sessions.begin() as s:
            user, token = users.add_user(s, name, **access, **BY)
        return user, {"Authorization": f"Bearer {token}"}

    return make


def breach(api, make_pdf, **kwargs):  # noqa: F811
    nav_model()
    return upload(api, make_pdf("Net Asset Value 10,062,000"), {"nav": 10000000}, **kwargs).json()


def accept(api, doc, headers, decision="accepted", **changes):  # noqa: F811
    body = {"decision": decision, "rationale": "Timing", "document_sha256": doc["sha256"]} | changes
    return api.post(f"/decisions/{doc['human_decision_ids'][ROLE]}", json=body, headers=headers)


def documents(sessions):
    with sessions() as s:
        return s.scalar(select(func.count()).select_from(Document))


def test_every_route_needs_a_token(api):  # noqa: F811
    from app.main import app

    def flat(routes):  # newer FastAPI keeps an included router as one entry
        for route in routes:
            yield from flat(route.original_router.routes) if hasattr(route, "original_router") else [route]

    checked = 0
    for route in flat(app.routes):
        path = route.path.replace("{document_id}", str(uuid.uuid4())).replace("{decision_id}", str(uuid.uuid4()))
        for method in route.methods:
            for header in ("", "Bearer", "Bearer ", "Bearer wrong", "Basic abc"):
                r = api.request(method, path, headers={"Authorization": header})
                assert r.status_code == (200 if route.path in auth._OPEN_PATHS else 401), (method, path)
                checked += 1
    assert checked >= 50 and "/upload" in {r.path for r in flat(app.routes)}
    assert api.get("/no-such-page", headers={"Authorization": ""}).status_code == 401
    assert api.get("/verify-chain", headers={"Authorization": ""}).headers["www-authenticate"] == "Bearer"


def test_what_each_kind_of_user_can_open(api, make_pdf, new_user):  # noqa: F811
    feed_id, feed = new_user("NAV feed", kind="system", permissions=["upload"])
    _, auditor = new_user("Examiner", permissions=["audit"])
    _, manager = new_user("Fay", roles=[ROLE])
    _, cco = new_user("Cody", roles=["CCO"])
    by_feed = breach(api, make_pdf, headers=feed)["document_id"]
    by_uma = breach(api, make_pdf)["document_id"]

    def status(path, headers):
        return api.get(path, headers=headers).status_code

    assert [status(f"/replay/{by_feed}", h) for h in (feed, auditor, manager, cco)] == [200, 200, 200, 404]
    assert [status(f"/replay/{by_uma}", h) for h in (feed, auditor, manager, cco)] == [404, 200, 200, 404]
    assert [status("/verify-chain", h) for h in (feed, auditor, manager, cco)] == [403, 200, 200, 200]
    assert [upload(api, make_pdf("x"), headers=h).status_code for h in (auditor, manager)] == [403, 403]
    hidden = api.get(f"/replay/{by_uma}", headers=feed)
    assert hidden.json() == api.get(f"/replay/{uuid.uuid4()}", headers=feed).json()


def test_uploader_is_recorded(api, make_pdf, sessions, new_user):  # noqa: F811
    feed_user, feed = new_user("NAV feed", kind="system", permissions=["upload"])
    nav_model()
    doc = api.post("/upload", files={"file": ("d.pdf", make_pdf("Net Asset Value 10,062,000"))},
                   data={"submitted_by": "Jo at the administrator"}, headers=feed).json()
    replayed = api.get(f"/replay/{doc['document_id']}").json()
    assert replayed["document"]["actor"] == {"user_id": str(feed_user.id), "name": "NAV feed", "kind": "system"}
    assert replayed["document"]["submitted_by_stated_not_verified"] == "Jo at the administrator"
    assert replayed["uploader_matches_evidence"] is True
    with pytest.raises(DBAPIError, match="cannot change"), sessions.begin() as s:
        s.execute(text("UPDATE documents SET uploaded_by = NULL"))
    with sessions.begin() as s:
        s.execute(text("ALTER TABLE documents DISABLE TRIGGER USER"))
        s.execute(text("UPDATE documents SET uploaded_by = NULL"))
    assert api.get(f"/replay/{doc['document_id']}").json()["uploader_matches_evidence"] is False


@pytest.mark.parametrize("change", ["rotate", "deactivate", "revoke", "expire"])
def test_access_taken_away_while_the_file_is_arriving(api, make_pdf, sessions, new_user, monkeypatch, change):  # noqa: F811
    from app.api import routes

    user, headers = new_user("Leaver", permissions=["upload"])
    real = routes.process

    def slow(*args, **kwargs):  # runs after the first check, before anything is stored
        with sessions.begin() as s:
            if change == "rotate":
                users.rotate_token(s, user.id, **BY)
            elif change == "deactivate":
                users.deactivate_user(s, user.id, **BY)
            elif change == "revoke":
                users.change_access(s, user.id, permissions=["upload"], remove=True, **BY)
            else:
                s.get(User, user.id).token_expires_at = datetime.now(UTC) - timedelta(seconds=1)
        return real(*args, **kwargs)

    monkeypatch.setattr(routes, "process", slow)
    nav_model()
    r = upload(api, make_pdf("Net Asset Value 10,062,000"), headers=headers)
    assert r.status_code == (403 if change == "revoke" else 401) and documents(sessions) == 0


def test_oversized_bodies_are_cut_off(api, sessions, monkeypatch):  # noqa: F811
    monkeypatch.setattr(auth, "_UPLOAD_BODY", 1000)
    assert upload(api, b"%PDF-" + b"x" * 5000).status_code == 413
    sent = []

    def stream():  # no Content-Length, so only the running count can stop it
        for i in range(100):
            sent.append(i)
            yield b"x" * 500

    assert api.post("/upload", content=stream(), headers={"Content-Type": "multipart/form-data; boundary=b"}).status_code == 413
    assert api.post(f"/decisions/{uuid.uuid4()}", content=b"x" * 300_000).status_code == 413
    assert documents(sessions) == 0


def test_nobody_accepts_their_own_upload_by_default(api, make_pdf, new_user, sessions):  # noqa: F811
    owner, headers = new_user("Owner", roles=[ROLE], permissions=["upload"])
    doc = breach(api, make_pdf, headers=headers)
    assert doc["warnings"] == [f"Nobody other than the uploader can accept this for {ROLE}."]
    [item] = api.get("/decisions", headers=headers).json()["items"]
    assert "someone else" in item["accept_blocked"] and item["uploaded_by"]["name"] == "Owner"
    assert accept(api, doc, headers, self_review_reason="Only me here").status_code == 403
    with pytest.raises(DBAPIError, match="your own upload"), sessions.begin() as s:
        s.execute(text("UPDATE human_decisions SET status = 'decided', decision = 'accepted', rationale = 'x', "
                       "decided_by = 'Owner', decided_at = now(), reviewer_id = :id"), {"id": owner.id})

    _, other = new_user("Fay", roles=[ROLE])
    assert breach(api, make_pdf, headers=headers)["warnings"] == []
    assert accept(api, doc, other).json()["independence"] == "the reviewer's account differs from the uploader's"


def test_uploader_may_always_reject(api, make_pdf, new_user):  # noqa: F811
    _, headers = new_user("Owner", roles=[ROLE], permissions=["upload"])
    r = accept(api, breach(api, make_pdf, headers=headers), headers, "rejected").json()
    assert r["document_status"] == "rejected" and r["independence"].startswith("NOT INDEPENDENT")


def test_one_person_firm_can_opt_in_and_it_shows(api, make_pdf, new_user, monkeypatch):  # noqa: F811
    monkeypatch.setattr(config, "ALLOW_SELF_REVIEW", True)
    _, headers = new_user("Owner", roles=[ROLE], permissions=["upload"])
    doc = breach(api, make_pdf, headers=headers)
    assert doc["warnings"] == []
    assert accept(api, doc, headers).status_code == 422
    assert accept(api, doc, headers, self_review_reason="  ").status_code == 422
    assert accept(api, doc, headers, self_review_reason="Sole principal").json()["document_status"] == "accepted"
    replayed = api.get(f"/replay/{doc['document_id']}", headers=headers).json()
    assert replayed["human_decisions"][0]["independence"].startswith("NOT INDEPENDENT")
    assert replayed["human_decisions"][0]["self_review_reason"] == "Sole principal"
    assert replayed["human_decisions_match_evidence"]


def test_system_uploads_are_never_called_independent(api, make_pdf, new_user):  # noqa: F811
    _, feed = new_user("NAV feed", kind="system", permissions=["upload"])
    _, manager = new_user("Fay", roles=[ROLE])
    doc = breach(api, make_pdf, headers=feed)
    assert accept(api, doc, manager, self_review_reason="x").status_code == 422
    assert "unknown" in accept(api, doc, manager).json()["independence"]


def test_a_pass_on_the_uploaders_own_numbers_says_so(api, make_pdf):  # noqa: F811
    nav_model()
    doc = upload(api, make_pdf("Net Asset Value 10,062,000"), {"nav": 10062000}).json()
    assert doc["status"] == "passed" and "no second person" in doc["warnings"][0]


def test_expiry_and_rotation(api, sessions, new_user):  # noqa: F811
    user, old = new_user("Fay", roles=[ROLE], permissions=["audit"])
    with sessions.begin() as s:
        _, token = users.rotate_token(s, user.id, days=1, **BY)
    new = {"Authorization": f"bearer {token}"}
    assert api.get("/decisions", headers=old).status_code == 401
    body = api.get("/decisions", headers=new).json()
    assert body["roles"] == [ROLE] and body["token_expires_at"]
    with sessions.begin() as s:
        s.get(User, user.id).token_expires_at = datetime.now(UTC)
    assert "expired" in api.get("/decisions", headers=new).json()["detail"]
    with sessions() as s:
        assert users.roles_nobody_can_accept_for(s, {ROLE}) == [ROLE]


@pytest.mark.parametrize("access,problem", [
    ({"roles": ["Typo"]}, "unknown role"), ({"permissions": ["admin"]}, "permissions are"), ({}, "at least one"),
    ({"kind": "system", "roles": ["CCO"]}, "only upload"), ({"kind": "system", "permissions": ["audit"]}, "only upload"),
    ({"roles": ["CCO"], "days": 0}, "between"), ({"roles": ["CCO"], "days": 366}, "between"),
    ({"roles": ["CCO"], "reason": " "}, "blank"),
])
def test_bad_user_changes_are_refused(api, sessions, access, problem):  # noqa: F811
    with pytest.raises(ValueError, match=problem), sessions.begin() as s:
        users.add_user(s, "X", **(BY | access))
    with sessions() as s:
        assert s.scalar(select(func.count()).select_from(User)) == 1


def test_database_refuses_a_system_that_signs_off(api, sessions, new_user):  # noqa: F811
    new_user("NAV feed", kind="system", permissions=["upload"])
    with pytest.raises(DBAPIError, match="ck_users_kind"), sessions.begin() as s:
        s.execute(text("UPDATE users SET roles = '[\"CCO\"]' WHERE kind = 'system'"))


def test_command_line(api, sessions):  # noqa: F811
    def run(*args, ok=True):
        r = subprocess.run([sys.executable, "-m", "app.users", *args], capture_output=True, text=True)
        assert (r.returncode == 0) is ok, r.stderr
        return r.stdout + r.stderr

    who = ("--by", "Al Lee", "--reason", "New hire")
    out = run("add", "Jo", "--role", "CCO", *who)
    token, user_id = out.split("only once: ")[1].split()[0], out.split("Jo (")[1].split(")")[0]
    headers = {"Authorization": f"Bearer {token}"}
    assert "nobody can sign off for Human Reviewer" in out and "for CCO" not in out
    assert api.get("/decisions", headers=headers).status_code == 200
    run("grant", user_id, "--can", "audit", *who)
    assert "for CCO" in run("revoke", user_id, "--role", "CCO", *who)
    assert "does not have" in run("revoke", user_id, "--role", "CCO", *who, ok=False)
    assert "required" in run("rotate", user_id, ok=False)
    run("deactivate", user_id, *who)
    assert "no active user" in run("rotate", user_id, *who, ok=False)
    assert api.get("/decisions", headers=headers).status_code == 401
    assert "inactive" in run("list")
    history = run("history")
    assert history.count("Jo") == 4 and "by Al Lee: New hire" in history and token not in history


def test_access_is_logged_without_secrets(api, make_pdf, new_user, caplog):  # noqa: F811
    user, headers = new_user("Examiner", permissions=["audit"])
    document_id = breach(api, make_pdf)["document_id"]
    api.get(f"/replay/{document_id}", headers=headers)
    upload(api, make_pdf("x"), headers=headers)
    api.get("/verify-chain", headers={"Authorization": "Bearer guess"})
    lines = [r.getMessage() for r in caplog.records if r.name == "app.auth"]
    assert any(str(user.id) in line and document_id in line and "200" in line for line in lines)
    assert any("refused" in line and str(user.id) in line and "upload" in line for line in lines)
    assert "guess" not in caplog.text and headers["Authorization"][7:] not in caplog.text
    assert user.token_sha256 not in caplog.text


def test_upgrading_a_database_that_already_has_reviewers(api, make_pdf, sessions, new_user):  # noqa: F811
    from alembic import command
    from alembic.config import Config

    from app.models.db import get_engine

    _, expired = new_user("Old", roles=["CCO"])
    with sessions.begin() as s:
        s.execute(text("UPDATE users SET token_expires_at = now() WHERE name = 'Old'"))
    doc = breach(api, make_pdf)
    get_engine().dispose()
    command.downgrade(Config("alembic.ini"), "0002")
    with sessions.begin() as s:
        s.execute(text("INSERT INTO reviewers (id, name, roles, token_sha256, active) VALUES (:i, 'Fay', :r, :t, true)"),
                  {"i": uuid.uuid4(), "r": json.dumps([ROLE]), "t": hashlib.sha256(b"old-token").hexdigest()})
        old_doc = uuid.uuid4()
        s.execute(text("INSERT INTO documents (id, filename, sha256, size_bytes, source_values, status) "
                       "VALUES (:i, 'x', 'y', 1, '{}', 'processing')"), {"i": old_doc})
        EvidenceStore(s).append("document_received", {"actor": "unauthenticated"}, old_doc)
    get_engine().dispose()
    command.upgrade(Config("alembic.ini"), "head")

    fay = {"Authorization": "Bearer old-token"}
    assert accept(api, doc, fay).json()["independence"] == "unknown: the uploader was not recorded"
    assert upload(api, make_pdf("x"), headers=fay).status_code == 403
    assert api.get("/decisions", headers=expired).status_code == 401
    with sessions.begin() as s:
        _, token = users.add_user(s, "Aud", permissions=["audit"], **BY)
    replayed = api.get(f"/replay/{old_doc}", headers={"Authorization": f"Bearer {token}"}).json()
    assert replayed["uploader_matches_evidence"] is True and replayed["evidence_valid"]
