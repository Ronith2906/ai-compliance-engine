"""Subrogation claims: the Recovery Desk's trust layer.

The desk scores a paid claim and proposes a decision. This module takes that proposal
and the claim notes, has the AI model read the notes and cite each liability signal,
checks the desk's signals against what the model could cite, and lets the deterministic
supervisor (no LLM) pass the decision or send it to a person. Every step is written to
the same hash-chained evidence log as documents, so /replay and /decisions work for
claims unchanged.
"""

import hashlib
import json
import logging
import uuid
from collections.abc import Callable
from dataclasses import asdict
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.agents.claim_intake import SIGNALS, ClaimIntakeResult
from app.agents.types import Finding, WorkerResult
from app.auth import UPLOAD, authenticate, require
from app.config import ENGINE_VERSION
from app.evidence.store import EvidenceStore, canonical
from app.models.db import AgentRun, Document, Playbook
from app.pipeline import PipelineFailed, _fail, _open_decisions, _warnings, _worker_gaps, lock_document, summarise
from app.playbook.repository import applicable_rules
from app.resubmissions import compare_source_values
from app.supervisor.engine import decide

log = logging.getLogger(__name__)
ClaimIntake = Callable[[str], ClaimIntakeResult]
DOCUMENT_TYPE = "subrogation_claim"
WORKER = "desk_cross_check"


def claim_filename(claim_id: str) -> str:
    return f"claim:{claim_id}"


def latest_claim_document(session: Session, claim_id: str) -> uuid.UUID | None:
    return session.scalar(
        select(Document.id).where(Document.filename == claim_filename(claim_id))
        .order_by(Document.created_at.desc()).limit(1)
    )


def cross_check(desk: dict[str, Any], reading: ClaimIntakeResult) -> WorkerResult:
    """Compare what the desk scored with what the model could cite from the notes.
    The desk's own numbers are passed on as facts either way; the AI facts are left
    out when there was no AI reading, so rules on them cannot be evaluated."""
    facts: dict[str, Any] = {
        "desk_decision": desk["decision"],
        "liability_score": desk["liability_score"],
        "net_recovery": desk["net_recovery"],
        "days_to_deadline": desk["days_to_deadline"],
    }
    if reading.error:
        return WorkerResult(WORKER, facts=facts, findings=[
            Finding("AI reading", "not_checked", {"needed": "an AI reading of the claim notes"})
        ])
    findings, unsupported = [], 0
    for name in SIGNALS:
        claimed = bool(desk["signals"].get(name))
        cited = name in reading.signals
        if claimed and not cited:
            unsupported += 1
        if claimed or cited:
            findings.append(Finding(f"signal {name}", "compared", {
                "desk_scored": claimed, "ai_cited": cited,
                "quote": reading.signals.get(name, {}).get("quote"),
                "result": "supported" if claimed and cited else "unsupported" if claimed else "not_scored",
            }))
    facts |= {
        "unsupported_signal_count": unsupported,
        "adverse_party_cited": reading.adverse_party is not None,
        "payment_proof_cited": reading.payment_proof is not None,
    }
    return WorkerResult(WORKER, facts=facts, findings=findings)


def assess(
    sessions: sessionmaker[Session], claim: dict[str, Any], intake: ClaimIntake, token_sha256: str
) -> dict[str, Any]:
    """`claim` is {claim_id, notes, desk}. The desk's numbers are logged as caller-supplied."""
    document_id = uuid.uuid4()
    data = json.dumps(canonical(claim), sort_keys=True, separators=(",", ":")).encode()
    sha256 = hashlib.sha256(data).hexdigest()
    desk = claim["desk"]
    with sessions.begin() as s:
        user = authenticate(s, token_sha256, lock=True)
        require(user, UPLOAD)
        user_id, actor = user.id, {"user_id": user.id, "name": user.name, "kind": user.kind}
        previous = [
            str(i) for i in s.scalars(select(Document.id).where(Document.sha256 == sha256).order_by(Document.created_at))
        ]
        s.add(Document(
            id=document_id, filename=claim_filename(claim["claim_id"]), sha256=sha256, size_bytes=len(data),
            source_values=canonical(desk), status="processing", uploaded_by=user_id,
        ))
        s.flush()
        EvidenceStore(s).append("document_received", {
            "filename": claim_filename(claim["claim_id"]), "sha256": sha256, "size_bytes": len(data),
            "source_values": desk, "source_provenance": "Recovery Desk proposal, caller-supplied, unverified",
            "previous_document_ids": previous, "actor": actor, "submitted_by_stated_not_verified": None,
        }, document_id)
    try:
        result = _run(sessions, document_id, claim, intake)
        return result | {
            "warnings": _warnings(sessions, result, user_id, False),
            "filename": claim_filename(claim["claim_id"]), "sha256": sha256, "previous_document_ids": previous,
        }
    except Exception as exc:
        log.exception("claim assessment failed for document %s", document_id)
        with sessions.begin() as s:
            _fail(s, document_id, type(exc).__name__)
        raise PipelineFailed(document_id) from exc


def _run(
    sessions: sessionmaker[Session], document_id: uuid.UUID, claim: dict[str, Any], intake: ClaimIntake
) -> dict[str, Any]:
    gaps: list[dict[str, str]] = []
    text = canonical(claim["notes"])
    with sessions.begin() as s:
        document = s.get_one(Document, document_id)
        document.text = text
        text_sha256 = hashlib.sha256(text.encode()).hexdigest()
        document.text_sha256 = text_sha256
        document.document_type = DOCUMENT_TYPE
        s.flush()
        EvidenceStore(s).append(
            "text_extracted", {"text_sha256": text_sha256, "characters": len(text), "problem": None}, document_id
        )

    reading = intake(text)
    if reading.error:
        gaps.append({"item": "AI reading of the claim notes", "reason": reading.error})
    gaps += [{"item": r["item"], "reason": r["reason"]} for r in reading.rejected]
    as_of = datetime.now(UTC).date()
    with sessions.begin() as s:
        playbook = s.scalar(select(Playbook).where(Playbook.document_type == DOCUMENT_TYPE))
        rules = applicable_rules(s, playbook.id, as_of) if playbook else []
        if playbook is None:
            gaps.append({"item": "playbook", "reason": f"no playbook covers document type {DOCUMENT_TYPE!r}"})
        playbook_name = playbook.name if playbook else None
        document = s.get_one(Document, document_id)
        document.playbook_id = playbook.id if playbook else None
        output = canonical(asdict(reading))
        s.add(AgentRun(
            document_id=document_id, agent="claim_intake", status="failed" if reading.error else "succeeded",
            model=reading.model, prompt_version=reading.prompt_version, output=output, error=reading.error,
        ))
        s.flush()
        EvidenceStore(s).append(
            "intake_completed",
            output | {"playbook": playbook_name, "applicable_rules": [f"{r['rule_id']} v{r['version']}" for r in rules]},
            document_id,
        )

    checked = cross_check(claim["desk"], reading)
    facts: dict[str, Any] = {"document_type": DOCUMENT_TYPE} | checked.facts
    with sessions.begin() as s:
        output = canonical(asdict(checked))
        s.add(AgentRun(document_id=document_id, agent=WORKER, status="succeeded", output=output))
        s.flush()
        EvidenceStore(s).append("worker_completed", output, document_id)
        gaps += _worker_gaps(checked)

    with sessions() as s:
        changed = compare_source_values(s, document_id)
    inputs = canonical({"as_of": as_of, "facts": facts, "rules": rules, "gaps": gaps, "source_values_changed": changed})
    decision = decide(inputs)
    with sessions.begin() as s:
        document = lock_document(s, document_id)
        if document.status != "processing":
            raise RuntimeError("the claim was closed while it was being assessed")
        document.status = decision["status"]
        decision_ids = _open_decisions(s, document_id, decision["reasons_by_role"])
        entry = EvidenceStore(s).append("supervisor_decided", {
            "engine_version": ENGINE_VERSION, "inputs": inputs, "decision": decision, "human_decision_ids": decision_ids,
        }, document_id)
        head = {"seq": entry.seq, "hash": entry.entry_hash}

    fired = [r for r in decision["rules"] if r["outcome"] in ("governing", "outranked")]
    return {
        "document_id": str(document_id),
        "claim_id": claim["claim_id"],
        "status": decision["status"],
        "summary": summarise(decision),
        "escalation_categories": decision["escalation_categories"],
        "assigned_to": decision["assigned_to"],
        "human_decision_ids": decision_ids,
        "document_type": DOCUMENT_TYPE,
        "playbook": playbook_name,
        "fired_rules": fired,
        "rules": decision["rules"],
        "ai_reading": {
            "model": reading.model, "prompt_version": reading.prompt_version, "error": reading.error,
            "signals": reading.signals, "adverse_party": reading.adverse_party,
            "payment_proof": reading.payment_proof, "rejected": reading.rejected,
        },
        "checks": [canonical(asdict(f)) for f in checked.findings if f.status == "compared"],
        "facts": facts,
        "not_checked": decision["not_checked"],
        "evidence_head": head,
    }
