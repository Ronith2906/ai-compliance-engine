"""Finds other uploads of the same document that were checked against different numbers.

The uploader supplies those numbers, so without this they could be changed until the
document passes. It catches changed numbers, not false ones.

No lock is needed: every upload commits its hashes and numbers before it compares, so of
two uploads at the same moment at least one sees the other.
"""

import uuid
from decimal import Decimal
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.agents.workers import position_key
from app.models.db import Document, HumanDecision
from app.supervisor.engine import VALUES_CHANGED


def other_uploads(session: Session, document_id: uuid.UUID) -> list[Any]:
    """Same file, or same readable text (so editing PDF metadata is not a way around)."""
    sha256, text_sha256 = session.execute(
        select(Document.sha256, Document.text_sha256).where(Document.id == document_id)
    ).one()
    same = Document.sha256 == sha256
    if text_sha256:  # null when nothing was readable: scans must not match each other
        same = or_(same, Document.text_sha256 == text_sha256)
    return list(
        session.execute(
            select(Document.id, Document.status, Document.source_values, Document.uploaded_by, Document.created_at)
            .where(same, Document.id != document_id).order_by(Document.created_at, Document.id)
        )
    )


def compare_source_values(session: Session, document_id: uuid.UUID) -> dict[str, Any]:
    """For the supervisor: what differs, and which roles saw a breach on another upload."""
    now = _values(session.scalar(select(Document.source_values).where(Document.id == document_id)))
    others = [(d, _values(d.source_values)) for d in other_uploads(session, document_id)]
    decisions = list(
        session.scalars(select(HumanDecision).where(HumanDecision.document_id.in_([d.id for d, _ in others])))
    )
    result: dict[str, Any] = {"changes": [], "also_notify": [], "numbers_confirmed_on": None}

    # Once people have confirmed these exact numbers, resending them is not a change.
    confirmed = {d.document_id for d in decisions if _has(d, VALUES_CHANGED)}
    for d, values in others:
        if d.id in confirmed and d.status in ("accepted", "accepted_unverified") and _plain(values) == _plain(now):
            return result | {"numbers_confirmed_on": str(d.id)}

    # A value only given now is not a change: that is the normal fix for a missing number.
    for key in sorted({k for _, values in others for k in values}):
        mine = now.get(key)
        different = [
            {"document_id": str(d.id), "status": d.status, "value": _show(values[key])}
            for d, values in others
            if key in values and (mine is None or values[key][1] != mine[1])
        ]
        if different:
            label = (mine or next(values[key] for _, values in others if key in values))[0]
            result["changes"].append({"item": label, "now": _show(mine) if mine else None, "others": different})
    if result["changes"]:
        result["also_notify"] = sorted({d.assigned_to for d in decisions if _has(d, "rule_breach")})
    return result


def _has(decision: HumanDecision, category: str) -> bool:
    return any(r["category"] == category for r in decision.reasons)


def _values(source: dict[str, Any]) -> dict[str, tuple[str, frozenset[Decimal]]]:
    """Label and number per value. Older rows may hold one position under two spellings."""
    out: dict[str, tuple[str, frozenset[Decimal]]] = {}
    if source.get("nav") is not None:
        out["nav"] = ("nav", frozenset({Decimal(source["nav"])}))
    for name, value in (source.get("prior_positions") or {}).items():
        key = f"position {position_key(name)}"
        out[key] = (f"position {name}", out.get(key, ("", frozenset()))[1] | {Decimal(value)})
    return out


def _plain(values: dict[str, tuple[str, frozenset[Decimal]]]) -> dict[str, frozenset[Decimal]]:
    return {k: v[1] for k, v in values.items()}


def _show(value: tuple[str, frozenset[Decimal]]) -> str:
    return " or ".join(format(v, "f") for v in sorted(value[1]))
