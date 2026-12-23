"""One upload, start to finish. Each step commits together with its evidence, and no
transaction (so no chain lock) is open while Claude or a worker is running."""

import hashlib
import io
import logging
import os
import uuid
from collections.abc import Callable
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from typing import Any

from pypdf import PdfReader
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from app import config
from app.agents.intake import IntakeResult
from app.agents.types import WorkerInput, WorkerResult
from app.agents.workers import WORKERS, run_workers
from app.auth import UPLOAD, authenticate, require
from app.config import ENGINE_VERSION
from app.evidence.store import EvidenceStore, canonical, row_hash_ok
from app.models.db import AgentRun, Document, HumanDecision, Playbook
from app.playbook.repository import applicable_rules
from app.resubmissions import compare_source_values
from app.supervisor.engine import DEFAULT_ROLE, VALUES_CHANGED, changed_reasons, decide
from app.users import roles_nobody_can_accept_for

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
    sessions: sessionmaker[Session], filename: str, data: bytes, source_values: dict[str, Any], intake: Intake,
    token_sha256: str, submitted_by: str | None = None,
) -> dict[str, Any]:
    document_id = uuid.uuid4()
    sha256 = hashlib.sha256(data).hexdigest()
    with sessions.begin() as s:
        # Checked again here: the token may have been revoked while the file was arriving.
        # Once this commits, the run finishes whatever happens to the token.
        user = authenticate(s, token_sha256, lock=True)
        require(user, UPLOAD)
        user_id, actor = user.id, {"user_id": user.id, "name": user.name, "kind": user.kind}
        previous = [
            str(i) for i in s.scalars(select(Document.id).where(Document.sha256 == sha256).order_by(Document.created_at))
        ]
        s.add(
            Document(
                id=document_id, filename=filename, sha256=sha256, size_bytes=len(data),
                source_values=canonical(source_values), status="processing", uploaded_by=user_id,
            )
        )
        s.flush()
        EvidenceStore(s).append(
            "document_received",
            {
                "filename": filename, "sha256": sha256, "size_bytes": len(data),
                "source_values": source_values, "source_provenance": "caller-supplied, unverified",
                "previous_document_ids": previous, "actor": actor,
                "submitted_by_stated_not_verified": submitted_by,
            },
            document_id,
        )
    try:
        result = _run(sessions, document_id, data, source_values, intake)
        return result | {
            "warnings": _warnings(sessions, result, user_id, bool(source_values)),
            "filename": filename, "sha256": sha256, "previous_document_ids": previous,
        }
    except Exception as exc:
        log.exception("pipeline failed for document %s", document_id)
        with sessions.begin() as s:
            _fail(s, document_id, type(exc).__name__)
        raise PipelineFailed(document_id) from exc


def _warnings(
    sessions: sessionmaker[Session], result: dict[str, Any], user_id: uuid.UUID, has_source_values: bool
) -> list[str]:
    if result["status"] == "passed":
        return ["Passed against numbers the uploader supplied; no second person reviewed them."] if has_source_values else []
    with sessions() as s:
        stuck = roles_nobody_can_accept_for(s, set(result["assigned_to"]), None if config.ALLOW_SELF_REVIEW else user_id)
    return [f"Nobody other than the uploader can accept this for {role}." for role in stuck]


def _fail(session: Session, document_id: uuid.UUID, error: str) -> None:
    """Send an unfinished document to a person. A finished one is left alone, so a late
    error can never overwrite a decision."""
    document = lock_document(session, document_id)
    if document.status != "processing":
        return
    document.status = "failed"
    changed = compare_source_values(session, document_id)
    reasons = changed_reasons(changed)
    reasons.setdefault(DEFAULT_ROLE, []).append({"category": "could_not_verify", "item": "pipeline", "reason": error})
    decision_ids = _open_decisions(session, document_id, reasons)
    EvidenceStore(session).append(
        "pipeline_failed",
        {
            "error": error, "assigned_to": sorted(reasons), "human_decision_ids": decision_ids,
            "source_values_changed": changed,
        },
        document_id,
    )


def lock_document(session: Session, document_id: uuid.UUID) -> Document:
    """Lock order everywhere: user, document, then its decisions, then the evidence chain."""
    return session.scalars(
        select(Document).where(Document.id == document_id).with_for_update(key_share=True)
        .execution_options(populate_existing=True)
    ).one()


def _open_decisions(session: Session, document_id: uuid.UUID, reasons_by_role: dict[str, Any]) -> dict[str, str]:
    ids = {}
    for role, reasons in reasons_by_role.items():
        ids[role] = uuid.uuid4()
        session.add(HumanDecision(id=ids[role], document_id=document_id, assigned_to=role, reasons=reasons))
    session.flush()
    return {role: str(i) for role, i in ids.items()}


def recover_interrupted(sessions: sessionmaker[Session], older_than: timedelta = timedelta(hours=1)) -> int:
    """A killed process leaves a document "processing" with nobody assigned. Find those
    that cannot still be running and send them to a person."""
    with sessions() as s:
        stale = list(
            s.scalars(
                select(Document.id).where(Document.status == "processing", Document.created_at < func.now() - older_than)
            )
        )
    for document_id in stale:
        with sessions.begin() as s:
            _fail(s, document_id, "Interrupted")
    return len(stale)


def _run(
    sessions: sessionmaker[Session], document_id: uuid.UUID, data: bytes, source_values: dict[str, Any], intake: Intake
) -> dict[str, Any]:
    gaps: list[dict[str, str]] = []

    text, text_problem = extract_text(data)
    if text_problem:
        gaps.append({"item": "document text", "reason": text_problem})
    with sessions.begin() as s:
        document = s.get_one(Document, document_id)
        document.text = text
        text_sha256 = hashlib.sha256(text.encode()).hexdigest()
        document.text_sha256 = text_sha256 if text else None
        s.flush()
        EvidenceStore(s).append(
            "text_extracted",
            {"text_sha256": text_sha256, "characters": len(text), "problem": text_problem},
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
    worker_results = run_workers(WorkerInput(result.document_type, result.figures, source_values, text, data))
    facts: dict[str, Any] = {"document_type": result.document_type}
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

    # In its own transaction, after this upload's own hashes and numbers are committed.
    with sessions() as s:
        changed = compare_source_values(s, document_id)
    inputs = canonical(
        {"as_of": as_of, "facts": facts, "rules": rules, "gaps": gaps, "source_values_changed": changed}
    )
    decision = decide(inputs)
    with sessions.begin() as s:
        document = lock_document(s, document_id)
        if document.status != "processing":
            raise RuntimeError("the document was closed while it was being processed")
        document.status = decision["status"]
        decision_ids = _open_decisions(s, document_id, decision["reasons_by_role"])
        entry = EvidenceStore(s).append(
            "supervisor_decided",
            {
                "engine_version": ENGINE_VERSION, "inputs": inputs, "decision": decision,
                "human_decision_ids": decision_ids,
            },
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
        "human_decision_ids": decision_ids,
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
    if VALUES_CHANGED in decision["escalation_categories"]:
        parts.append("this document was also uploaded with different source values")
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
    Claude is never called. Matching proves the logic, not that the PDF was read correctly.
    The session must be REPEATABLE READ: evidence and tables have to be read at one moment."""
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
    decisions = list(session.scalars(
        select(HumanDecision).where(HumanDecision.document_id == document_id).order_by(HumanDecision.assigned_to)
    ))
    signed = {e.payload["decision_id"]: e.payload for e in entries if e.event_type == "human_decided"}
    status, uploaded_by = session.execute(
        select(Document.status, Document.uploaded_by).where(Document.id == document_id)
    ).one_or_none() or (None, None)
    actor = events.get("document_received", {}).get("actor")
    # Before logins the actor was the text "unauthenticated".
    logged_uploader = actor.get("user_id") if isinstance(actor, dict) else None
    return {
        "document_id": str(document_id),
        "document": events.get("document_received"),
        "outcome": "decided" if decided else "failed" if "pipeline_failed" in events else "incomplete",
        "evidence_valid": report.valid and all(t["hash_ok"] for t in timeline),
        "timeline": timeline,
        "original_decision": decided and decided["decision"],
        "recomputed_decision": recomputed,
        "supervisor_decision_reproduced": decided is not None and recomputed == decided["decision"],
        "document_status": status,
        "uploader_matches_evidence": (str(uploaded_by) if uploaded_by else None) == logged_uploader,
        "human_decisions_match_evidence": _decisions_match(events, signed, decisions, status),
        "engine_version": {"original": decided and decided["engine_version"], "current": ENGINE_VERSION},
        "human_decisions": [
            {
                "id": str(d.id), "assigned_to": d.assigned_to, "status": d.status, "reasons": d.reasons,
                "decided_by": d.decided_by, "decision": d.decision, "rationale": d.rationale,
                "manual_check": d.manual_check, "self_review_reason": d.self_review_reason,
                "independence": signed.get(str(d.id), {}).get("independence"), "decided_at": d.decided_at,
            }
            for d in decisions
        ],
    }


def _decisions_match(
    events: dict[str, Any], signed: dict[str, Any], decisions: list[HumanDecision], status: str | None
) -> bool:
    """Do the working tables still say what the evidence says about people's decisions?"""
    opened = events.get("supervisor_decided") or events.get("pipeline_failed") or {}
    roles = sorted((opened.get("decision") or opened).get("assigned_to", []))
    if sorted(d.assigned_to for d in decisions) != roles:
        return False
    for d in decisions:
        record = signed.get(str(d.id))
        table = {
            "assigned_to": d.assigned_to, "reviewer_id": d.reviewer_id, "reviewer_name": d.decided_by,
            "decision": d.decision, "rationale": d.rationale, "manual_check": d.manual_check,
            "self_review_reason": d.self_review_reason, "decided_at": d.decided_at,
        }
        if (d.status == "decided") != (record is not None):
            return False
        if record and canonical(table) != {k: record.get(k) for k in table}:
            return False
    if len(signed) != sum(d.status == "decided" for d in decisions):
        return False
    if signed:
        expected = list(signed.values())[-1]["document_status"]
    else:
        expected = "failed" if "pipeline_failed" in events else opened.get("decision", {}).get("status", "processing")
    return status == expected
