import random

from app.supervisor.engine import DEFAULT_ROLE, decide


def rule(rule_id, condition, action="escalate", role="CCO", precedence=10, start="2026-01-01", end="2026-12-31"):
    return {
        "rule_id": rule_id, "version": 1, "condition": condition, "precedence": precedence,
        "action": {"type": action, "assign_to": None if action == "pass" else role},
        "effective_window": {"start": start, "end": end},
        "authority": {"approver_name": "Jo", "timestamp": "2025-12-01T00:00:00+00:00"},
    }


def run(rules, facts, gaps=()):
    return decide({"rules": rules, "facts": facts, "as_of": "2026-06-30", "gaps": list(gaps)})


def by_id(decision):
    return {r["rule_id"]: r for r in decision["rules"]}


def test_two_rules_on_the_same_field_resolve_by_precedence():
    d = run(
        [
            rule("WEAK", "nav_mismatch_bps > 20", "flag", "CCO", 20),
            rule("STRONG", "nav_mismatch_bps > 50", "escalate", "Fund Operations Manager", 5),
        ],
        {"nav_mismatch_bps": "62"},
    )
    rules = by_id(d)
    assert rules["STRONG"]["outcome"] == "governing"
    assert rules["WEAK"]["outcome"] == "outranked"
    assert rules["WEAK"]["outranked_by"] == ["STRONG"]
    # Losing on precedence does not delete the CCO's notice.
    assert d["assigned_to"] == ["CCO", "Fund Operations Manager"]
    assert d["escalation_categories"] == ["rule_breach"]


def test_a_governing_pass_rule_never_clears_an_escalation():
    d = run(
        [rule("PASS", "nav_mismatch_bps < 100", "pass", precedence=1), rule("ESC", "nav_mismatch_bps > 50")],
        {"nav_mismatch_bps": "62"},
    )
    assert by_id(d)["PASS"]["outcome"] == "governing"
    assert by_id(d)["ESC"]["outcome"] == "outranked"
    assert d["status"] == "escalated" and d["assigned_to"] == ["CCO"]


def test_equal_precedence_with_different_actions_goes_to_a_human():
    d = run(
        [rule("A", "nav_mismatch_bps > 50", "pass"), rule("B", "nav_mismatch_bps > 40", "pass")],
        {"nav_mismatch_bps": "62"},
    )
    assert d["status"] == "passed"  # same action: no conflict
    d = run(
        [rule("A", "nav_mismatch_bps > 50", "escalate"), rule("B", "nav_mismatch_bps > 40", "flag")],
        {"nav_mismatch_bps": "62"},
    )
    assert "rule_conflict" in d["escalation_categories"]
    assert d["assigned_to"] == sorted(["CCO", DEFAULT_ROLE])


def test_outranking_is_not_transitive():
    # A beats B on NAV. B shares a field with C, but A does not, so C stands.
    d = run(
        [
            rule("A", "nav_mismatch_bps > 1", "escalate", precedence=1),
            rule("B", "nav_mismatch_bps > 1 and max_position_change_pct > 1", "flag", precedence=2),
            rule("C", "max_position_change_pct > 1", "escalate", precedence=3),
        ],
        {"nav_mismatch_bps": "9", "max_position_change_pct": "9"},
    )
    assert {k: v["outcome"] for k, v in by_id(d).items()} == {"A": "governing", "B": "outranked", "C": "governing"}


def test_input_order_does_not_change_the_decision():
    rules = [
        rule("A", "nav_mismatch_bps > 1", "escalate", "X", 2), rule("B", "nav_mismatch_bps > 2", "flag", "Y", 2),
        rule("C", "nav_mismatch_bps > 3", "flag", "Z", 3), rule("D", "nav_mismatch_bps > 4", "pass", None, 1),
    ]
    expected = run(rules, {"nav_mismatch_bps": "9"})
    for seed in range(10):
        random.Random(seed).shuffle(rules)
        assert run(rules, {"nav_mismatch_bps": "9"}) == expected


def test_passes_only_when_everything_was_checked():
    rules = [rule("A", "nav_mismatch_bps > 50")]
    clean = run(rules, {"nav_mismatch_bps": "50"})
    assert clean["status"] == "passed" and clean["assigned_to"] == []
    # Rules that did not fire stay visible with the values they saw.
    assert by_id(clean)["A"]["outcome"] == "not_fired" and by_id(clean)["A"]["values"] == {"nav_mismatch_bps": "50"}

    for d in (
        run(rules, {}),
        run(rules, {"nav_mismatch_bps": "1"}, [{"item": "x", "reason": "y"}]),
        run([], {"nav_mismatch_bps": "1"}),
        run([rule("OLD", "nav_mismatch_bps > 50", end="2026-06-29")], {"nav_mismatch_bps": "1"}),
        run([rule("NEW", "nav_mismatch_bps > 50", start="2026-07-01")], {"nav_mismatch_bps": "1"}),
    ):
        assert d["status"] == "escalated"
        assert d["escalation_categories"] == ["could_not_verify"]


def test_effective_window_is_inclusive():
    d = run([rule("A", "nav_mismatch_bps > 50", start="2026-06-30", end="2026-06-30")], {"nav_mismatch_bps": "60"})
    assert by_id(d)["A"]["outcome"] == "governing"
