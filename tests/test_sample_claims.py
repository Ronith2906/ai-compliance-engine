"""The made-up claim files in samples/claims load through /claims/assess and route as
samples/claims/expected.json says, both with a careful AI reader and with no AI at all."""

import json
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.agents.claim_intake import ClaimIntakeOutput, ClaimIntakeResult, check_claim_output
from app.api.routes import get_claim_intake
from app.playbook.seed import seed
from app.users import add_user

FOLDER = Path(__file__).resolve().parent.parent / "samples" / "claims"
EXPECTED = {k: v for k, v in json.loads((FOLDER / "expected.json").read_text()).items() if not k.startswith("_")}
FILES = sorted(FOLDER.glob("CLM-*.json"))
BY = {"by": "Test", "reason": "Test setup"}


@pytest.fixture
def api(sessions):
    from app.main import app

    seed()
    with sessions.begin() as s:
        _, feed = add_user(s, "Recovery Desk feed", permissions=["upload"], kind="system", **BY)
    with TestClient(app, raise_server_exceptions=False, headers={"Authorization": f"Bearer {feed}"}) as client:
        yield client
    app.dependency_overrides.clear()


def post(api, path):
    return api.post("/claims/assess", content=path.read_bytes(), headers={"Content-Type": "application/json"})


def test_every_file_has_an_expectation_and_looks_fictional():
    assert sorted(p.stem for p in FILES) == sorted(EXPECTED)
    for path in FILES:
        claim = json.loads(path.read_text())
        assert claim["claim_id"] == path.stem
        assert claim["notes"].startswith("FICTIONAL TEST FILE.")
        assert all(re.fullmatch(r"555-01\d\d", p) for p in re.findall(r"\b\d{3}-\d{4}\b", claim["notes"]))
        assert all(e.endswith("@example.com") for e in re.findall(r"[\w.]+@[\w.]+", claim["notes"]))


@pytest.mark.parametrize("path", FILES, ids=lambda p: p.stem)
def test_careful_reader_routes_as_expected(api, path):
    from app.main import app

    want = EXPECTED[path.stem]
    reading = ClaimIntakeOutput.model_validate(want["careful_reader"])
    app.dependency_overrides[get_claim_intake] = lambda: lambda text: check_claim_output(reading, text, "careful-reader")
    response = post(api, path)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["ai_reading"]["rejected"] == []  # every quote is really in the notes
    assert body["status"] == want["expected"]["status"]
    assert body["assigned_to"] == want["expected"]["assigned_to"]
    assert sorted(r["rule_id"] for r in body["fired_rules"]) == sorted(want["expected"]["rules"])


@pytest.mark.parametrize("path", FILES, ids=lambda p: p.stem)
def test_without_an_ai_key_every_file_goes_to_a_person(api, path):
    from app.main import app

    app.dependency_overrides[get_claim_intake] = lambda: lambda text: ClaimIntakeResult(
        model=None, error="ANTHROPIC_API_KEY is not set"
    )
    response = post(api, path)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "escalated"
    assert "could_not_verify" in body["escalation_categories"]
