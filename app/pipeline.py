"""One upload, start to finish. Each step commits together with its evidence, and no
transaction (so no chain lock) is open while Claude or a worker is running."""

import hashlib
import io
import logging
import os
import uuid
from collections.abc import Callable
from dataclasses import asdict
from datetime import UTC, datetime
from typing import Any

from pypdf import PdfReader
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.agents.intake import IntakeResult
from app.agents.types import WorkerInput, WorkerResult
from app.agents.workers import WORKERS, run_workers
from app.config import ENGINE_VERSION
from app.evidence.store import EvidenceStore, canonical, row_hash_ok
from app.models.db import AgentRun, Document, HumanDecision, Playbook
from app.playbook.repository import applicable_rules
from app.supervisor.engine import DEFAULT_ROLE, decide

log = logging.getLogger(__name__)
Intake = Callable[[str], IntakeResult]


class PipelineFailed(RuntimeError):
    def __init__(self, document_id: uuid.UUID):
        super().__init__(f"processing failed for document {document_id}")
        self.document_id = document_id


def extract_text(data: bytes) -> tuple[str, str | None]:
    """Text and, when it cannot be trusted as complete, why."""
    try:
        reader = PdfReader(io.BytesIO(data))
        pages = [canonical(page.extract_text() or "") for page in reader.pages]
    except Exception as exc:  # pypdf raises many types on damaged files
        return "", f"PDF could not be read ({type(exc).__name__})"
    blank = [str(i) for i, p in enumerate(pages, 1) if not p.strip()]
    if len(blank) == len(pages):
        return "", "PDF has no readable text (it may be a scan)"
    # Form ADV PDFs from the SEC draw the whole form on every page, clipped, so each page's
    # text repeats all earlier pages. Keep only what a page adds.
    unique = [page[_repeated(before, page):] for before, page in zip(["", *pages], pages)]
    return "\n\n".join(p for p in unique if p.strip()), f"no readable text on page(s) {', '.join(blank)}" if blank else None


def _repeated(before: str, page: str) -> int:
    """Length of the opening that `page` shares with the page before it, cut at a line
    break so no number is split. Short overlaps are ordinary page headers: keep those."""
    shared = len(os.path.commonprefix([before, page]))
    if shared < len(page):
        shared = page.rfind("\n", 0, shared) + 1
    return shared if shared >= 1000 else 0


def process(
    sessions: sessionmaker[Session], filename: str, data: bytes, source_values: dict[str, Any], intake: Intake
) -> dict[str, Any]:
    document_id = uuid.uuid4()
    sha256 = hashlib.sha256(data).hexdigest()
    with sessions.begin() as s:
        previous = [
            str(i) for i in s.scalars(select(Document.id).where(Document.sha256 == sha256).order_by(Document.created_at))
        ]
        s.add(
            Document(
                id=document_id, filename=filename, sha256=sha256, size_bytes=len(data),
                source_values=canonical(source_values), status="processing",
            )
        )
        s.flush()
        EvidenceStore(s).append(
            "document_received",
            {
                "filename": filename, "sha256": sha256, "size_bytes": len(data),
                "source_values": source_values, "source_provenance": "caller-supplied, unverified",
                "previous_document_ids": previous, "actor": "unauthenticated",
            },
            document_id,
        )
    try:
        return _run(sessions, document_id, data, source_values, intake) | {
            "filename": filename, "sha256": sha256, "previous_document_ids": previous,
        }
    except Exception as exc:
        log.exception("pipeline failed for document %s", document_id)
        reason = {"category": "could_not_verify", "item": "pipeline", "reason": type(exc).__name__}
        with sessions.begin() as s:
            s.get_one(Document, document_id).status = "failed"
            s.add(HumanDecision(document_id=document_id, assigned_to=DEFAULT_ROLE, reasons=[reason]))
            s.flush()
            EvidenceStore(s).append(
                "pipeline_failed", {"error": type(exc).__name__, "assigned_to": [DEFAULT_ROLE]}, document_id
            )
        raise PipelineFailed(document_id) from exc


def _run(
    sessions: sessionmaker[Session], document_id: uuid.UUID, data: bytes, source_values: dict[str, Any], intake: Intake
) -> dict[str, Any]:
    gaps: list[dict[str, str]] = []

    text, text_problem = extract_text(data)
    if text_problem:
        gaps.append({"item": "document text", "reason": text_problem})
    with sessions.begin() as s:
        s.get_one(Document, document_id).text = text
        s.flush()
        EvidenceStore(s).append(
            "text_extracted",
            {"text_sha256": hashlib.sha256(text.encode()).hexdigest(), "characters": len(text), "problem": text_problem},
            document_id,
        )

    result = intake(text) if text else IntakeResult("unknown", error="there was no text to classify")
    if result.error:
        gaps.append({"item": "document classification", "reason": result.error})
    gaps += [{"item": r["item"], "reason": r["reason"]} for r in result.rejected]
    # Fixed once here: which rules apply must not depend on how long the run takes.
    as_of = datetime.now(UTC).date()
    with sessions.begin() as s:
        playbook = s.scalar(select(Playbook).where(Playbook.document_type == result.document_type))
        rules = applicable_rules(s, playbook.id, as_of) if playbook else []
        if playbook is None and not result.error:
            gaps.append({"item": "playbook", "reason": f"no playbook covers document type {result.document_type!r}"})
        playbook_name = playbook.name if playbook else None
        document = s.get_one(Document, document_id)
        document.document_type = result.document_type
        document.playbook_id = playbook.id if playbook else None
        output = canonical(asdict(result))
        s.add(
            AgentRun(
                document_id=document_id, agent="intake", status="failed" if result.error else "succeeded",
                model=result.model, prompt_version=result.prompt_version, output=output, error=result.error,
            )
        )
        s.flush()
        EvidenceStore(s).append(
            "intake_completed",
            output | {"playbook": playbook_name, "applicable_rules": [f"{r['rule_id']} v{r['version']}" for r in rules]},
            document_id,
        )

    expected = [w.name for w in WORKERS if result.document_type in w.document_types]
    worker_results = run_workers(WorkerInput(result.document_type, result.figures, source_values))
    facts: dict[str, Any] = {"document_type": result.document_type, **result.facts}
    with sessions.begin() as s:
        for wr in worker_results:
            output = canonical(asdict(wr))
            s.add(
                AgentRun(
                    document_id=document_id, agent=wr.worker, status="failed" if wr.error else "succeeded",
                    output=output, error=wr.error,
                )
            )
            s.flush()
            EvidenceStore(s).append("worker_completed", output, document_id)
            gaps += _worker_gaps(wr)
            clash = sorted(facts.keys() & wr.facts.keys())
            if clash:
                raise RuntimeError(f"{wr.worker} would overwrite facts: {clash}")
            facts |= wr.facts
    if len(worker_results) != len(expected):
        raise RuntimeError("a worker did not report")

    inputs = canonical({"as_of": as_of, "facts": facts, "rules": rules, "gaps": gaps})
    decision = decide(inputs)
    with sessions.begin() as s:
        s.get_one(Document, document_id).status = decision["status"]
        for role, reasons in decision["reasons_by_role"].items():
            s.add(HumanDecision(document_id=document_id, assigned_to=role, reasons=reasons))
        s.flush()
        entry = EvidenceStore(s).append(
            "supervisor_decided",
            {"engine_version": ENGINE_VERSION, "inputs": inputs, "decision": decision},
            document_id,
        )
        head = {"seq": entry.seq, "hash": entry.entry_hash}

    checks = [canonical(asdict(f)) for wr in worker_results for f in wr.findings]
    fired = [r for r in decision["rules"] if r["outcome"] in ("governing", "outranked")]
    return {
        "document_id": str(document_id),
        "status": decision["status"],
        "summary": summarise(decision),
        "escalation_categories": decision["escalation_categories"],
        "assigned_to": decision["assigned_to"],
        "document_type": result.document_type,
        "document_as_of_date": result.as_of_date,
        "playbook": playbook_name,
        "fired_rules": fired,
        "checks": [c for c in checks if c["status"] == "compared"],
        "not_checked": decision["not_checked"],
        "evidence_head": head,
    }


def _worker_gaps(result: WorkerResult) -> list[dict[str, str]]:
    if result.error:
        return [{"item": result.worker, "reason": f"worker failed: {result.error}"}]
    return [
        {"item": f.item, "reason": f"needs {f.detail['needed']}"} for f in result.findings if f.status == "not_checked"
    ]


def summarise(decision: dict[str, Any]) -> str:
    """Built from the decision by template; never written by the model."""
    if decision["status"] == "passed":
        return f"Passed: {len(decision['rules'])} rule(s) considered, none fired, nothing left unchecked." if not any(
            r["outcome"] == "governing" for r in decision["rules"]
        ) else "Passed: only pass rules fired, nothing left unchecked."
    parts = []
    for r in decision["rules"]:
        if r["outcome"] in ("governing", "outranked") and r["action"]["type"] != "pass":
            values = ", ".join(f"{k} = {_short(v)}" for k, v in r["values"].items())
            parts.append(f"{r['rule_id']} fired ({values}; rule: {r['condition']})")
    if "rule_conflict" in decision["escalation_categories"]:
        parts.append("rules of equal precedence disagree")
    if decision["not_checked"]:
        parts.append(f"{len(decision['not_checked'])} item(s) could not be checked")
    return f"Sent to {', '.join(decision['assigned_to'])}: {'; '.join(parts)}."


def _short(value: Any) -> str:
    if isinstance(value, str) and "." in value:
        whole, _, fraction = value.partition(".")
        if whole.lstrip("-").isdigit() and len(fraction) > 4:
            return f"{whole}.{fraction[:4]}..."
    return str(value)


def replay(session: Session, document_id: uuid.UUID) -> dict[str, Any] | None:
    """Rebuild the decision from evidence alone and run the supervisor again.
    Claude is never called. Matching proves the logic, not that the PDF was read correctly."""
    store = EvidenceStore(session)
    entries = store.entries_for(document_id)
    if not entries:
        return None
    timeline = [
        {
            "seq": e.seq, "event_type": e.event_type, "created_at": e.created_at.astimezone(UTC).isoformat(),
            "payload": e.payload, "prev_hash": e.prev_hash, "entry_hash": e.entry_hash, "hash_ok": row_hash_ok(e),
        }
        for e in entries
    ]
    events = {e.event_type: e.payload for e in entries}
    decided = events.get("supervisor_decided")
    recomputed = None
    if decided:
        try:
            recomputed = canonical(decide(decided["inputs"]))
        except Exception as exc:  # tampered or incompatible inputs must still be displayable
            log.warning("replay of %s failed: %s", document_id, exc)
    report = store.inspect()
    decisions = session.scalars(
        select(HumanDecision).where(HumanDecision.document_id == document_id).order_by(HumanDecision.assigned_to)
    )
    return {
        "document_id": str(document_id),
        "document": events.get("document_received"),
        "outcome": "decided" if decided else "failed" if "pipeline_failed" in events else "incomplete",
        "evidence_valid": report.valid and all(t["hash_ok"] for t in timeline),
        "timeline": timeline,
        "original_decision": decided and decided["decision"],
        "recomputed_decision": recomputed,
        "supervisor_decision_reproduced": decided is not None and recomputed == decided["decision"],
        "engine_version": {"original": decided and decided["engine_version"], "current": ENGINE_VERSION},
        "human_decisions": [
            {
                "assigned_to": d.assigned_to, "status": d.status, "reasons": d.reasons, "decided_by": d.decided_by,
                "decision": d.decision, "rationale": d.rationale, "decided_at": d.decided_at,
            }
            for d in decisions
        ],
    }
