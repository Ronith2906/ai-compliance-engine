"""How people resolve escalations.

Every role named on a document decides separately, and only a reviewer who holds that role
can decide for it. A decision is final and is written to the evidence chain in the same
transaction as the tables.
"""

import hashlib
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.evidence.store import EvidenceStore, canonical
from app.models.db import Document, EvidenceEntry, HumanDecision, Reviewer
from app.pipeline import lock_document, summarise

_OPENING_EVENTS = ("supervisor_decided", "pipeline_failed")


class DecisionError(Exception):
    def __init__(self, status: int, detail: Any):
        super().__init__(detail)
        self.status, self.detail = status, detail


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _reviewer(session: Session, token: str, *, lock: bool = False) -> Reviewer:
    query = select(Reviewer).where(Reviewer.token_sha256 == hash_token(token), Reviewer.active)
    # Locked while deciding, so a deactivation cannot slip in before the sign-off commits.
    reviewer = session.scalar(query.with_for_update(read=True) if lock else query)
    if reviewer is None:
        raise DecisionError(401, "unknown or deactivated reviewer token")
    return reviewer


def queue(session: Session, token: str, status: str, limit: int) -> dict[str, Any]:
    """The caller's own work list, oldest first."""
    reviewer = _reviewer(session, token)
    rows = session.execute(
        select(HumanDecision, Document)
        .join(Document, Document.id == HumanDecision.document_id)
        .where(HumanDecision.status == status, HumanDecision.assigned_to.in_(reviewer.roles))
        .order_by(HumanDecision.created_at, HumanDecision.id)
        .limit(limit + 1)
    ).all()
    page = rows[:limit]
    ids = {d.id for _, d in page}
    opening = _opening_entries(session, ids)
    siblings: dict[uuid.UUID, list[HumanDecision]] = {}
    for d in session.scalars(
        select(HumanDecision).where(HumanDecision.document_id.in_(ids)).order_by(HumanDecision.assigned_to)
    ):
        siblings.setdefault(d.document_id, []).append(d)
    return {
        "reviewer": reviewer.name,
        "roles": reviewer.roles,
        "items": [_item(h, d, opening.get(d.id), siblings[d.id]) for h, d in page],
        "more": len(rows) > limit,
    }


def detail(session: Session, token: str, decision_id: uuid.UUID) -> dict[str, Any]:
    """Everything on record that bears on one decision."""
    reviewer = _reviewer(session, token)
    decision = session.get(HumanDecision, decision_id)
    if decision is None:
        raise DecisionError(404, "no such decision")
    _check_role(reviewer, decision.assigned_to)
    document = session.get_one(Document, decision.document_id)
    siblings = _siblings(session, document.id)
    entries = EvidenceStore(session).entries_for(document.id)
    opening = next((e for e in entries if e.event_type in _OPENING_EVENTS), None)
    supervisor = (opening.payload.get("decision") if opening else None) or {}
    return _item(decision, document, opening, siblings) | {
        "rules": supervisor.get("rules", []),
        "not_checked": supervisor.get("not_checked", []),
        "checks": [f for e in entries if e.event_type == "worker_completed" for f in e.payload["findings"]],
        "source_values": document.source_values,
        "source_provenance": "caller-supplied, unverified",
    }


def decide(
    session: Session, token: str, decision_id: uuid.UUID, *,
    decision: str, rationale: str, document_sha256: str, manual_check: str | None,
) -> dict[str, Any]:
    reviewer = _reviewer(session, token, lock=True)
    document_id = session.scalar(select(HumanDecision.document_id).where(HumanDecision.id == decision_id))
    if document_id is None:
        raise DecisionError(404, "no such decision")
    # The document is locked first. If two roles decide at once, the second waits here and
    # then sees the first one's decision, so the document always gets its final status.
    document = lock_document(session, document_id)
    row = session.get_one(HumanDecision, decision_id, populate_existing=True, with_for_update=True)
    _check_role(reviewer, row.assigned_to)
    if row.status != "pending":
        raise DecisionError(409, {"message": "already decided; decisions are final", "existing": _outcome(row)})

    # Cleaned once, so the table and the evidence hold the identical text.
    rationale = canonical(rationale).strip()
    manual_check = canonical(manual_check or "").strip() or None
    if not rationale:
        raise DecisionError(422, "rationale must not be blank")
    if document_sha256.strip().lower() != document.sha256:
        raise DecisionError(422, "document_sha256 does not match; you may have opened a different file")
    unverified = [r["item"] for r in row.reasons if r["category"] == "could_not_verify"]
    if decision == "accepted" and unverified and not manual_check:
        raise DecisionError(
            422,
            {"message": "these were never checked by the system; say in manual_check what you checked, "
                        "and against what, or reject", "items": unverified},
        )

    row.status, row.decision, row.rationale, row.manual_check = "decided", decision, rationale, manual_check
    row.reviewer_id, row.decided_by, row.decided_at = reviewer.id, reviewer.name, datetime.now(UTC)
    session.flush()

    siblings = _siblings(session, document_id)
    outstanding = [d.assigned_to for d in siblings if d.status == "pending"]
    if not outstanding:
        document.status = _final_status(siblings)
    also_signed = [d.assigned_to for d in siblings if d.reviewer_id == reviewer.id and d.id != row.id]
    opening = _opening_entries(session, {document_id}).get(document_id)
    entry = EvidenceStore(session).append(
        "human_decided",
        {
            "decision_id": row.id, "assigned_to": row.assigned_to,
            "reviewer_id": reviewer.id, "reviewer_name": reviewer.name,
            "decision": decision, "rationale": rationale, "manual_check": manual_check,
            "decided_at": row.decided_at,
            "reasons_on_record": row.reasons,
            "decided_on": {"seq": opening.seq, "hash": opening.entry_hash} if opening else None,
            "document_sha256_stated_by_reviewer": document.sha256,
            "same_reviewer_also_signed_for": also_signed,
            "independence": "not verified: the uploader is unknown",
            "roles_outstanding": outstanding, "document_status": document.status,
        },
        document_id,
    )
    return {
        "decision_id": str(row.id), "document_id": str(document_id), **_outcome(row),
        "document_status": document.status, "roles_outstanding": outstanding,
        "evidence": {"seq": entry.seq, "hash": entry.entry_hash},
    }


def _final_status(decisions: list[HumanDecision]) -> str:
    if any(d.decision == "rejected" for d in decisions):
        return "rejected"
    # Acceptance must not hide that the system never checked something.
    if any(r["category"] == "could_not_verify" for d in decisions for r in d.reasons):
        return "accepted_unverified"
    return "accepted"


def _check_role(reviewer: Reviewer, role: str) -> None:
    if role not in reviewer.roles:
        raise DecisionError(403, f"this decision belongs to {role}")


def _siblings(session: Session, document_id: uuid.UUID) -> list[HumanDecision]:
    return list(
        session.scalars(
            select(HumanDecision).where(HumanDecision.document_id == document_id).order_by(HumanDecision.assigned_to)
        )
    )


def _opening_entries(session: Session, document_ids: set[uuid.UUID]) -> dict[uuid.UUID, Any]:
    """The evidence entry that sent each document to people."""
    rows = session.execute(
        select(EvidenceEntry.seq, EvidenceEntry.document_id, EvidenceEntry.event_type,
               EvidenceEntry.payload, EvidenceEntry.entry_hash)
        .where(EvidenceEntry.document_id.in_(document_ids), EvidenceEntry.event_type.in_(_OPENING_EVENTS))
    )
    return {r.document_id: r for r in rows}


def _outcome(d: HumanDecision) -> dict[str, Any]:
    return {
        "assigned_to": d.assigned_to, "status": d.status, "decision": d.decision, "decided_by": d.decided_by,
        "decided_at": d.decided_at, "rationale": d.rationale, "manual_check": d.manual_check,
    }


def _item(row: HumanDecision, document: Document, opening: Any, siblings: list[HumanDecision]) -> dict[str, Any]:
    decided = opening.payload.get("decision") if opening else None
    return {
        "decision_id": str(row.id), "document_id": str(document.id), "filename": document.filename,
        "document_sha256": document.sha256, "document_type": document.document_type,
        "document_status": document.status, "received_at": document.created_at,
        "summary": summarise(decided) if decided else "Processing did not finish, so nothing was checked.",
        "reasons": row.reasons,
        **_outcome(row),
        "all_roles": [{"assigned_to": d.assigned_to, "status": d.status, "decision": d.decision} for d in siblings],
    }
