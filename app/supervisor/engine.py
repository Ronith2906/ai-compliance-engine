"""Deterministic supervisor. No LLM, no clock, no database: same inputs, same decision.

How conflicts work:
- Rules that fired conflict when they read the same field and their action types differ.
- Lower precedence number wins. Tiers are settled strongest first, and only a rule that
  was not itself outranked can outrank others, so unrelated rules never affect each other.
- Winning decides the *governing* action. It never cancels an escalation: any fired
  escalate or flag still reaches its role. An exception belongs in the rule's own
  condition, where it carries an approver.
- A conflict within one tier cannot be settled by precedence, so it goes to a person.
- Anything that could not be checked goes to a person as well.
"""

from itertools import groupby
from typing import Any

from app.playbook.conditions import ConditionError, evaluate, fields_of, parse_condition

DEFAULT_ROLE = "Compliance Officer"


def decide(inputs: dict[str, Any]) -> dict[str, Any]:
    """Inputs are JSON-safe so they can be logged and replayed exactly:
    rules (snapshots), facts, as_of (YYYY-MM-DD), gaps ([{item, reason}])."""
    facts, as_of = inputs["facts"], inputs["as_of"]
    not_checked = [dict(g) for g in inputs["gaps"]]
    results = []

    for rule in sorted(inputs["rules"], key=lambda r: (r["precedence"], r["rule_id"])):
        fields = sorted(fields_of(parse_condition(rule["condition"])))
        result = {
            "rule_id": rule["rule_id"],
            "version": rule["version"],
            "condition": rule["condition"],
            "action": rule["action"],
            "precedence": rule["precedence"],
            "approver": rule["authority"]["approver_name"],
            "fields": fields,
            "values": {f: facts.get(f) for f in fields},
            "outcome": "not_fired",
            "outranked_by": [],
            "tied_with": [],
        }
        window = rule["effective_window"]
        if not window["start"] <= as_of <= window["end"]:  # ISO dates sort as dates
            result["outcome"] = "not_in_effect"
        else:
            try:
                if evaluate(rule["condition"], facts):
                    result["outcome"] = "governing"
            except ConditionError as exc:
                result["outcome"] = "not_evaluable"
                not_checked.append({"item": f"rule {rule['rule_id']}", "reason": str(exc)})
        results.append(result)

    if all(r["outcome"] == "not_in_effect" for r in results):
        not_checked.append({"item": "rules", "reason": "no approved rule applied to this document"})

    fired = [r for r in results if r["outcome"] == "governing"]
    survivors: list[dict[str, Any]] = []
    for _, group in groupby(fired, key=lambda r: r["precedence"]):
        tier = []
        for rule in group:
            winners = [s["rule_id"] for s in survivors if _conflict(rule, s)]
            if winners:
                rule["outcome"], rule["outranked_by"] = "outranked", winners
            else:
                tier.append(rule)
        for rule in tier:
            rule["tied_with"] = [o["rule_id"] for o in tier if o is not rule and _conflict(rule, o)]
        survivors += tier
    ties = any(r["tied_with"] for r in fired)

    # Status comes from everything that fired, never from the governing action alone.
    reasons: dict[str, list[dict[str, str]]] = {}
    for rule in fired:
        if rule["action"]["type"] != "pass":
            reasons.setdefault(rule["action"]["assign_to"], []).append(
                {"category": "rule_breach", "item": rule["rule_id"], "reason": rule["condition"]}
            )
    for rule in fired:
        if rule["tied_with"]:
            reasons.setdefault(DEFAULT_ROLE, []).append(
                {
                    "category": "rule_conflict",
                    "item": rule["rule_id"],
                    "reason": f"same precedence as {', '.join(rule['tied_with'])} but a different action",
                }
            )
    for gap in not_checked:
        reasons.setdefault(DEFAULT_ROLE, []).append({"category": "could_not_verify", **gap})

    breach = any(r["action"]["type"] != "pass" for r in fired)
    categories = [
        name
        for name, present in (
            ("rule_breach", breach), ("rule_conflict", ties), ("could_not_verify", bool(not_checked)),
        )
        if present
    ]
    return {
        "status": "escalated" if reasons else "passed",
        "escalation_categories": categories,
        "assigned_to": sorted(reasons),
        "reasons_by_role": reasons,
        "rules": results,
        "not_checked": not_checked,
    }


def _conflict(a: dict[str, Any], b: dict[str, Any]) -> bool:
    return a["action"]["type"] != b["action"]["type"] and bool(set(a["fields"]) & set(b["fields"]))
