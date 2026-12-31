import json
import os
import subprocess
import sys

import anthropic
import httpx
import openai
import pytest

from app.agents.intake import output_schema, run_intake
from app.agents.types import WorkerInput, WorkerResult
from app.agents.workers import MathCheckWorker, Worker, run_workers

TEXT = "Net Asset Value: $10,062,\n000.00 as of 30 June 2026. Account No: 123456789"


def client(reply, status=200, stop="end_turn", seen=None):
    """The real SDK over a fake transport, including the thinking block current models return."""

    def handler(request):
        if seen is not None:
            seen.update(json.loads(request.content))
        if status != 200:
            return httpx.Response(status, json={"type": "error", "error": {"type": "x", "message": "x"}})
        return httpx.Response(200, json={
            "id": "m", "type": "message", "role": "assistant", "model": "claude-sonnet-5-6", "stop_reason": stop,
            "stop_sequence": None, "usage": {"input_tokens": 1, "output_tokens": 1},
            "content": [{"type": "thinking", "thinking": "", "signature": "s"}, {"type": "text", "text": reply}],
        })

    return anthropic.Anthropic(
        api_key="test", max_retries=0, http_client=httpx.Client(transport=httpx.MockTransport(handler))
    )


def reply(**changes):
    base = {"document_type": "nav_statement", "as_of_date": "2026-06-30", "nav": None, "positions": [],
            "disciplinary_event": None}
    return json.dumps(base | changes)


def test_intake_uses_sonnet_with_a_schema_and_keeps_supported_figures():
    seen = {}
    r = run_intake(TEXT, client(reply(nav={"value": "$10,062,000.00", "quote": "Net Asset Value: $10,062,000.00"}), seen=seen))
    assert r.error is None and r.document_type == "nav_statement" and r.model == "claude-sonnet-5-6"
    assert r.figures["nav"]["value"] == "10062000.00"
    assert seen["model"] == "claude-sonnet-5-6"
    assert seen["output_config"]["format"]["type"] == "json_schema"


@pytest.mark.parametrize("nav,reason", [
    ({"value": "1", "quote": "Net Asset Value: $1"}, "not found"),
    ({"value": "10,062", "quote": "Net Asset Value: $10,062"}, "not found"),
    ({"value": "062000", "quote": "062,000.00"}, "not found"),
    ({"value": "10,026,000.00", "quote": "Net Asset Value: $10,062,000.00"}, "does not contain"),
    ({"value": "about ten", "quote": "Net Asset Value"}, "not a number"),
])
def test_unsupported_figures_are_rejected(nav, reason):
    r = run_intake(TEXT, client(reply(nav=nav)))
    assert "nav" not in r.figures and reason in r.rejected[0]["reason"]


def test_account_numbers_are_masked_in_quotes():
    quote = "$10,062,000.00 as of 30 June 2026. Account No: 123456789"
    r = run_intake(TEXT, client(reply(nav={"value": "10,062,000.00", "quote": quote})))
    assert "123456789" not in r.figures["nav"]["quote"]


@pytest.mark.parametrize("c", [
    client("", status=500), client("", status=401), client("not json"), client('{"document_type": "nav_statement"}'),
    client(reply(), stop="refusal"), client(reply(), stop="max_tokens"),
])
def test_model_trouble_becomes_an_error_not_an_exception(c):
    r = run_intake(TEXT, c)
    assert r.error and r.document_type == "unknown"


def test_a_missing_api_key_is_named(monkeypatch):
    for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    assert run_intake(TEXT).error == "ANTHROPIC_API_KEY is not set"


def nav(extracted, source):
    figures = {"nav": {"value": extracted, "quote": "q"}}
    return MathCheckWorker().run(WorkerInput("nav_statement", figures, {"nav": source}))


def test_math_check_nav():
    assert nav("10050000", "10000000").facts == {"nav_mismatch_bps": "50.000"}
    assert nav("9940000", "10000000").facts == {"nav_mismatch_bps": "60.000"}
    assert nav("1", "0").facts == {} and nav("1", None).facts == {}


def test_math_check_positions_reports_every_gap():
    figures = {"positions": [
        {"name": "ACME  Corp", "value": "106", "quote": "q"}, {"name": "New Co", "value": "5", "quote": "q"},
        {"name": "Dup", "value": "1", "quote": "q"}, {"name": "Dup", "value": "2", "quote": "q"},
    ]}
    r = MathCheckWorker().run(
        WorkerInput("position_report", figures, {"prior_positions": {"acme corp": "100", "Dup": "1", "Gone": "7"}})
    )
    assert r.facts == {"max_position_change_pct": "6.00"}
    assert {f.item for f in r.findings if f.status == "not_checked"} == {"New Co", "Dup", "Gone"}


def test_new_workers_plug_in_and_crashes_are_contained():
    class Extra(Worker):
        name, document_types = "extra", frozenset({"nav_statement"})

        def run(self, data):
            return WorkerResult(self.name, {"x": 1})

    class Broken(Extra):
        name = "broken"

        def run(self, data):
            raise ValueError("boom")

    results = run_workers(WorkerInput("nav_statement", {}, {}), [MathCheckWorker(), Extra(), Broken()])
    assert [r.worker for r in results] == ["math_check", "extra", "broken"]
    assert results[1].facts == {"x": 1} and "boom" in results[2].error


def openai_client(reply_text="", status=200, state="completed", refusal=False, code=None, seen=None):
    def handler(request):
        if seen is not None:
            seen.update(json.loads(request.content), path=request.url.path)
        if status != 200:
            return httpx.Response(status, json={"error": {"message": "secret", "type": "x", "code": code}})
        part = {"type": "refusal", "refusal": "no"} if refusal else {"type": "output_text", "text": reply_text, "annotations": []}
        return httpx.Response(200, json={
            "id": "r", "object": "response", "created_at": 1, "model": "gpt-test-1", "status": state,
            "incomplete_details": {"reason": "max_output_tokens"} if state == "incomplete" else None,
            "output": [
                {"id": "a", "type": "reasoning", "summary": []},
                {"id": "b", "type": "message", "role": "assistant", "status": "completed", "content": [part]},
            ],
            "parallel_tool_calls": True, "tool_choice": "auto", "tools": [],
        })

    return openai.OpenAI(api_key="test", max_retries=0, http_client=httpx.Client(transport=httpx.MockTransport(handler)))


def test_openai_gets_the_same_schema_and_the_same_checks():
    seen, quote = {}, "Net Asset Value: $10,062,000.00"
    r = run_intake(TEXT, openai_client(reply(nav={"value": "$10,062,000.00", "quote": quote}), seen=seen), "openai")
    assert r.error is None and r.model == "gpt-test-1" and r.figures["nav"]["value"] == "10062000.00"
    assert seen["path"] == "/v1/responses" and seen["store"] is False
    assert seen["text"]["format"]["strict"] is True and seen["text"]["format"]["schema"] == output_schema()
    invented = run_intake(TEXT, openai_client(reply(nav={"value": "1", "quote": "Net Asset Value: $1"})), "openai")
    assert "nav" not in invented.figures and "not found" in invented.rejected[0]["reason"]


def test_schema_meets_openai_strict_rules():
    """Strict mode refuses a schema with optional fields or open objects."""
    def walk(node):
        if isinstance(node, list):
            [walk(n) for n in node]
        elif isinstance(node, dict):
            if node.get("type") == "object":
                assert node["additionalProperties"] is False and set(node["required"]) == set(node["properties"])
            assert not node.keys() & {"default", "$ref", "$defs", "allOf", "oneOf"}
            walk(list(node.values()))

    walk(output_schema())


@pytest.mark.parametrize("kwargs,problem", [
    ({"status": 401, "code": "invalid_api_key"}, "HTTP 401 (invalid_api_key)"),
    ({"status": 429, "code": "insufficient_quota"}, "HTTP 429 (insufficient_quota)"),
    ({"status": 500, "code": "Odd <text>"}, "HTTP 500"),
    ({"state": "incomplete"}, "max_output_tokens"), ({"refusal": True}, "refusal"), ({"reply_text": "not json"}, "schema"),
])
def test_openai_trouble_becomes_an_error(kwargs, problem):
    r = run_intake(TEXT, openai_client(**kwargs), "openai")
    assert r.document_type == "unknown" and problem in r.error
    assert "secret" not in r.error and "Odd" not in r.error


@pytest.mark.parametrize("key", [None, "", " "])
def test_a_missing_openai_key_is_named(monkeypatch, key):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    if key is not None:
        monkeypatch.setenv("OPENAI_API_KEY", key)
    assert run_intake(TEXT, provider="openai").error == "OPENAI_API_KEY is not set"


@pytest.mark.parametrize("env,expected", [
    ({}, "anthropic claude-sonnet-5-6"), ({"INTAKE_PROVIDER": "OpenAI", "INTAKE_MODEL": ""}, "openai gpt-6.2-sol"),
    ({"INTAKE_PROVIDER": "openai", "INTAKE_MODEL": "gpt-x"}, "openai gpt-x"), ({"INTAKE_PROVIDER": "chatgpt"}, "must be one of"),
])
def test_choosing_the_provider(env, expected):
    clean = {k: v for k, v in os.environ.items() if not k.startswith("INTAKE_")}
    code = "from app.config import *; print(INTAKE_PROVIDER, INTAKE_MODEL)"
    r = subprocess.run([sys.executable, "-c", code], env=clean | env, capture_output=True, text=True)
    assert expected in r.stdout + r.stderr
