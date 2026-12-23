"""How people resolve escalations.

Every role named on a document decides separately, and only a reviewer who holds that role
can decide for it. A decision is final and is written to the evidence chain in the same
transaction as the tables.
"""

import logging
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app import config
from app.auth import Refused, authenticate
from app.evidence.store import EvidenceStore, canonical
from app.models.db import Document, EvidenceEntry, HumanDecision, User
from app.pipeline import lock_document, summarise
from app.resubmissions import other_uploads
from app.supervisor.engine import VALUES_CHANGED

log = logging.getLogger(__name__)
_OPENING_EVENTS = ("supervisor_decided", "pipeline_failed")


def queue(session: Session, user: User, status: str, limit: int) -> dict[str, Any]:
    """The caller's own work list, oldest first."""
    rows = session.execute(
        select(HumanDecision, Document)
        .join(Document, Document.id == HumanDecision.document_id)
        .where(HumanDecision.status == status, HumanDecision.assigned_to.in_(user.roles))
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
        "reviewer": user.name,
        "roles": user.roles,
        "token_expires_at": user.token_expires_at,
        "items": [_item(session, user, h, d, opening.get(d.id), siblings[d.id]) for h, d in page],
        "more": len(rows) > limit,
    }


def detail(session: Session, user: User, decision_id: uuid.UUID) -> dict[str, Any]:
    """Everything on record that bears on one decision."""
    decision = session.get(HumanDecision, decision_id)
    if decision is None or decision.assigned_to not in user.roles:
        raise Refused(404, "no such decision for you")
    document = session.get_one(Document, decision.document_id)
    siblings = _siblings(session, document.id)
    entries = EvidenceStore(session).entries_for(document.id)
    opening = next((e for e in entries if e.event_type in _OPENING_EVENTS), None)
    others = other_uploads(session, document.id)
    names = dict(session.execute(select(User.id, User.name).where(User.id.in_({d.uploaded_by for d in others}))).all())
    supervisor = (opening.payload.get("decision") if opening else None) or {}
    return _item(session, user, decision, document, opening, siblings) | {
        "rules": supervisor.get("rules", []),
        "not_checked": supervisor.get("not_checked", []),
        "checks": [f for e in entries if e.event_type == "worker_completed" for f in e.payload["findings"]],
        "source_values": document.source_values,
        "source_provenance": "caller-supplied, unverified",
        # Live, so someone deciding an older upload can see that a newer one exists.
        "other_uploads_of_this_document": [
            {
                "document_id": str(d.id), "document_status": d.status, "received_at": d.created_at,
                "uploaded_by": names.get(d.uploaded_by), "source_values": d.source_values,
            }
            for d in others
        ],
    }


def decide(
    session: Session, token_sha256: str, decision_id: uuid.UUID, *,
    decision: str, rationale: str, document_sha256: str, manual_check: str | None,
    self_review_reason: str | None,
) -> dict[str, Any]:
    reviewer = authenticate(session, token_sha256, lock=True)
    document_id = session.scalar(
        select(HumanDecision.document_id)
        .where(HumanDecision.id == decision_id, HumanDecision.assigned_to.in_(reviewer.roles))
    )
    if document_id is None:  # the same answer for "missing" and "not yours"
        raise Refused(404, "no such decision for you")
    # The document is locked first. If two roles decide at once, the second waits here and
    # then sees the first one's decision, so the document always gets its final status.
    document = lock_document(session, document_id)
    row = session.get_one(HumanDecision, decision_id, populate_existing=True, with_for_update=True)
    if row.status != "pending":
        raise Refused(409, {"message": "already decided; decisions are final", "existing": _outcome(row)})

    # Cleaned once, so the table and the evidence hold the identical text.
    rationale = canonical(rationale).strip()
    manual_check = canonical(manual_check or "").strip() or None
    self_review_reason = canonical(self_review_reason or "").strip() or None
    if not rationale:
        raise Refused(422, "rationale must not be blank")
    if document_sha256.strip().lower() != document.sha256:
        raise Refused(422, "document_sha256 does not match; you may have opened a different file")
    by_hand = [r["item"] for r in row.reasons if r["category"] in ("could_not_verify", VALUES_CHANGED)]
    if decision == "accepted" and by_hand and not manual_check:
        raise Refused(
            422,
            {"message": "the system could not settle these; say in manual_check what you checked and against what "
                        "(for changed numbers: which is right, and the source), or reject", "items": by_hand},
        )

    own_upload = document.uploaded_by == reviewer.id
    if self_review_reason and not own_upload:
        raise Refused(422, "self_review_reason is only for a document you uploaded")
    if decision == "accepted" and own_upload:
        blocked = _accept_blocked(reviewer, document)
        if blocked:
            log.warning("self-acceptance refused: user %s, document %s", reviewer.id, document_id)
            raise Refused(403, blocked)
        if not self_review_reason:
            raise Refused(422, "you uploaded this document; say in self_review_reason why nobody else can decide")
    independence = _independence(session, reviewer, document)

    row.status, row.decision, row.rationale, row.manual_check = "decided", decision, rationale, manual_check
    row.self_review_reason = self_review_reason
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
            "self_review_reason": self_review_reason, "independence": independence,
            "roles_outstanding": outstanding, "document_status": document.status,
        },
        document_id,
    )
    return {
        "decision_id": str(row.id), "document_id": str(document_id), **_outcome(row),
        "independence": independence,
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


def _accept_blocked(user: User, document: Document) -> str | None:
    if document.uploaded_by == user.id and not config.ALLOW_SELF_REVIEW:
        return "you uploaded this document, so someone else has to accept it; you may still reject it"
    return None


def _independence(session: Session, reviewer: User, document: Document) -> str:
    """Claims no more than the accounts show: one person could hold two."""
    if document.uploaded_by is None:
        return "unknown: the uploader was not recorded"
    if document.uploaded_by == reviewer.id:
        return "NOT INDEPENDENT: the reviewer uploaded this document"
    if session.get_one(User, document.uploaded_by).kind == "system":
        text = "uploaded by a system; the person behind it is unknown"
    else:
        text = "the reviewer's account differs from the uploader's"
    if any(d.uploaded_by == reviewer.id for d in other_uploads(session, document.id)):
        text += "; the reviewer also uploaded this same document separately"
    return text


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
        "self_review_reason": d.self_review_reason,
    }


def _item(
    session: Session, user: User, row: HumanDecision, document: Document, opening: Any, siblings: list[HumanDecision]
) -> dict[str, Any]:
    uploader = session.get(User, document.uploaded_by) if document.uploaded_by else None
    decided = opening.payload.get("decision") if opening else None
    return {
        "decision_id": str(row.id), "document_id": str(document.id), "filename": document.filename,
        "document_sha256": document.sha256, "document_type": document.document_type,
        "document_status": document.status, "received_at": document.created_at,
        "uploaded_by": {"name": uploader.name, "kind": uploader.kind} if uploader else None,
        "accept_blocked": _accept_blocked(user, document) if row.status == "pending" else None,
        "summary": summarise(decided) if decided else "Processing did not finish, so nothing was checked.",
        "reasons": row.reasons,
        **_outcome(row),
        "all_roles": [{"assigned_to": d.assigned_to, "status": d.status, "decision": d.decision} for d in siblings],
    }
