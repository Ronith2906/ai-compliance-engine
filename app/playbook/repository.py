from datetime import UTC, date
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.evidence.store import EvidenceStore
from app.models.db import Playbook, Rule
from app.playbook.schema import RuleSpec


def store_rule(session: Session, playbook: Playbook, spec: RuleSpec) -> Rule:
    """Add a rule, or the next version of it. The approval itself becomes evidence."""
    latest = session.scalar(select(func.max(Rule.version)).where(Rule.rule_id == spec.rule_id)) or 0
    rule = Rule(
        playbook_id=playbook.id,
        rule_id=spec.rule_id,
        version=latest + 1,
        condition=spec.condition,
        action=spec.action.model_dump(),
        precedence=spec.precedence,
        effective_start=spec.effective_window.start,
        effective_end=spec.effective_window.end,
        approver_name=spec.authority.approver_name,
        approved_at=spec.authority.timestamp,
    )
    session.add(rule)
    session.flush()
    EvidenceStore(session).append("rule_stored", {"playbook": playbook.name, "rule": snapshot(rule)})
    return rule


def applicable_rules(session: Session, playbook_id: Any, as_of: date) -> list[dict[str, Any]]:
    """Per rule_id, the newest version that has started. If that one has expired the
    supervisor reports it as not in effect; an older version never comes back to life."""
    rows = session.scalars(
        select(Rule).where(Rule.playbook_id == playbook_id).order_by(Rule.rule_id, Rule.version)
    )
    current: dict[str, Rule] = {}
    for rule in rows:
        if rule.effective_start <= as_of or rule.rule_id not in current:
            current[rule.rule_id] = rule
    return [snapshot(r) for r in current.values()]


def snapshot(rule: Rule) -> dict[str, Any]:
    return {
        "rule_id": rule.rule_id,
        "version": rule.version,
        "condition": rule.condition,
        "action": rule.action,
        "precedence": rule.precedence,
        "effective_window": {"start": str(rule.effective_start), "end": str(rule.effective_end)},
        "authority": {
            "approver_name": rule.approver_name,
            "timestamp": rule.approved_at.astimezone(UTC).isoformat(),
        },
    }
