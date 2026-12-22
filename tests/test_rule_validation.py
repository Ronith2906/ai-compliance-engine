import copy
from decimal import Decimal

import pytest
from pydantic import ValidationError

from app.playbook.conditions import ConditionError, evaluate, parse_condition
from app.playbook.schema import RuleSpec

VALID = {
    "rule_id": "NAV-1",
    "condition": "nav_mismatch_bps > 50",
    "action": {"type": "escalate", "assign_to": "Fund Operations Manager"},
    "precedence": 1,
    "effective_window": {"start": "2026-01-01", "end": "2026-12-31"},
    "authority": {"approver_name": "Jo Smith", "timestamp": "2025-12-15T09:00:00Z"},
}


def rule(**changes):
    return copy.deepcopy(VALID) | changes


def test_valid_rule_has_exactly_the_six_fields():
    assert set(RuleSpec.model_validate(VALID).model_dump()) == {
        "rule_id", "condition", "action", "precedence", "effective_window", "authority",
    }


@pytest.mark.parametrize("missing", list(VALID))
def test_each_field_is_required(missing):
    with pytest.raises(ValidationError):
        RuleSpec.model_validate({k: v for k, v in VALID.items() if k != missing})


def test_a_seventh_field_is_rejected():
    with pytest.raises(ValidationError):
        RuleSpec.model_validate(rule(notes="x"))


@pytest.mark.parametrize("condition", [
    "unusual activity", "nav_mismatch_bps is suspicious", "needs review", "Review == True",
    "suspiciously_high > 5", "nav_mismatch_bps > 50 and document_type == 'under review'",
])
def test_vague_conditions_are_rejected_and_the_word_is_named(condition):
    with pytest.raises(ValidationError, match="vague word"):
        RuleSpec.model_validate(rule(condition=condition))


@pytest.mark.parametrize("condition", [
    "", "NAV is too far off", "nav_mismatch_bps", "nav_mismatch_bps + 1", "True", "1 < 2",
    "nav_mismatch_bps > 50 or True", "nav_mismatch_bps == nav_mismatch_bps", "nav_mismatch_bps = 50",
    "unknown_thing > 5", "nav_mismatch_bps > 'fifty'", "nav_mismatch_bps > True", "document_type == 'form_adv'",
    "__import__('os').system('id') == 0", "nav_mismatch_bps.real > 1", "(lambda: True)()",
    "nav_mismatch_bps > 9**9**9", "nav_mismatch_bps > 1e3", "[x for x in (1,)] == 1", "open('x') == 1",
    "not " * 60 + "nav_mismatch_bps > 1", "abs() > nav_mismatch_bps",
])
def test_conditions_that_are_not_machine_evaluable_are_rejected(condition):
    with pytest.raises(ValidationError):
        RuleSpec.model_validate(rule(condition=condition))


@pytest.mark.parametrize("changes", [
    {"precedence": 0}, {"precedence": "1"}, {"precedence": True},
    {"effective_window": {"start": "2026-02-01", "end": "2026-01-01"}},
    {"effective_window": {"start": "2026-02-01"}},
    {"authority": {"approver_name": " ", "timestamp": "2025-12-15T09:00:00Z"}},
    {"authority": {"approver_name": "Jo", "timestamp": "2025-12-15T09:00:00"}},
    {"authority": {"approver_name": "Jo", "timestamp": "2026-06-01T00:00:00Z"}},  # approved after it took effect
    {"action": {"type": "escalate"}}, {"action": {"type": "pass", "assign_to": "CCO"}},
])
def test_bad_field_values_are_rejected(changes):
    with pytest.raises(ValidationError):
        RuleSpec.model_validate(rule(**changes))


def test_evaluation_is_exact_at_the_boundary():
    assert evaluate("nav_mismatch_bps > 50", {"nav_mismatch_bps": "50"}) is False
    assert evaluate("nav_mismatch_bps > 50", {"nav_mismatch_bps": "50.0000000000000001"}) is True
    assert evaluate("nav_mismatch_bps * 0.1 == 0.3", {"nav_mismatch_bps": Decimal(3)}) is True


def test_a_missing_value_is_unknown_not_false():
    with pytest.raises(ConditionError, match="nav_mismatch_bps"):
        evaluate("nav_mismatch_bps > 50", {})
    with pytest.raises(ConditionError):
        evaluate("not (nav_mismatch_bps > 50)", {})

    carve_out = "nav_mismatch_bps > 50 and not (max_position_change_pct > 5)"
    # The missing value cannot change the answer, in either operand order.
    assert evaluate(carve_out, {"nav_mismatch_bps": "10"}) is False
    assert evaluate("max_position_change_pct > 5 and nav_mismatch_bps > 50", {"nav_mismatch_bps": "10"}) is False
    # Here it could, so the answer is unknown.
    with pytest.raises(ConditionError, match="max_position_change_pct"):
        evaluate(carve_out, {"nav_mismatch_bps": "60"})


def test_bad_facts_and_arithmetic_raise():
    for facts in ({"nav_mismatch_bps": "NaN"}, {"nav_mismatch_bps": True}, {"nav_mismatch_bps": "x"}):
        with pytest.raises(ConditionError):
            evaluate("nav_mismatch_bps > 50", facts)
    with pytest.raises(ConditionError, match="arithmetic"):
        evaluate("1 / nav_mismatch_bps > 50", {"nav_mismatch_bps": 0})


def test_seed_rules_are_valid():
    from app.playbook.seed import _COMMON, SEED

    for _, _, spec in SEED:
        parse_condition(RuleSpec.model_validate(spec | _COMMON).condition)
