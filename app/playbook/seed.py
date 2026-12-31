"""Seed testable rules for each playbook. Safe to run repeatedly: python -m app.playbook.seed"""

from sqlalchemy import select

from app.evidence.store import EvidenceStore
from app.models.db import Playbook, Rule, session_factory
from app.playbook.repository import store_rule
from app.playbook.schema import RuleSpec

# Not a person on purpose: replace with your own approved rule versions before real use.
_COMMON = {
    "effective_window": {"start": "2026-01-01", "end": "2099-12-31"},
    "authority": {"approver_name": "SEED DATA - NOT APPROVED", "timestamp": "2026-01-01T00:00:00Z"},
}

SEED = [
    ("NAV statement checks", "nav_statement", {
        "rule_id": "NAV-MISMATCH-50BPS",
        "condition": "nav_mismatch_bps > 50",
        "action": {"type": "escalate", "assign_to": "Fund Operations Manager"},
        "precedence": 10,
    }),
    ("Position report checks", "position_report", {
        "rule_id": "POSITION-CHANGE-5PCT",
        "condition": "max_position_change_pct > 5",
        "action": {"type": "flag", "assign_to": "CCO"},
        "precedence": 20,
    }),
    ("Form ADV checks", "form_adv", {
        "rule_id": "ADV-DISCIPLINARY-EVENT",
        "condition": "disciplinary_event_disclosed == True",
        "action": {"type": "escalate", "assign_to": "Human Reviewer"},
        "precedence": 1,
    }),
    ("Subrogation claim checks", "subrogation_claim", {
        "rule_id": "SUBRO-UNSUPPORTED-SIGNAL",
        "condition": "desk_decision == 'release' and unsupported_signal_count > 0",
        "action": {"type": "escalate", "assign_to": "Recovery Examiner"},
        "precedence": 5,
    }),
    ("Subrogation claim checks", "subrogation_claim", {
        "rule_id": "SUBRO-ADVERSE-PARTY-NOT-CITED",
        "condition": "desk_decision == 'release' and adverse_party_cited == False",
        "action": {"type": "escalate", "assign_to": "Recovery Examiner"},
        "precedence": 5,
    }),
    ("Subrogation claim checks", "subrogation_claim", {
        "rule_id": "SUBRO-PAYMENT-NOT-CITED",
        "condition": "desk_decision == 'release' and payment_proof_cited == False",
        "action": {"type": "escalate", "assign_to": "Recovery Examiner"},
        "precedence": 5,
    }),
    ("Subrogation claim checks", "subrogation_claim", {
        "rule_id": "SUBRO-DEADLINE-30D",
        "condition": "desk_decision == 'release' and days_to_deadline < 30",
        "action": {"type": "escalate", "assign_to": "Claims Manager"},
        "precedence": 10,
    }),
    ("Subrogation claim checks", "subrogation_claim", {
        "rule_id": "SUBRO-HIGH-VALUE",
        "condition": "desk_decision == 'release' and net_recovery >= 10000",
        "action": {"type": "flag", "assign_to": "Claims Manager"},
        "precedence": 20,
    }),
]


def seed() -> int:
    added = 0
    with session_factory().begin() as session:
        EvidenceStore(session).init()
        for name, document_type, rule in SEED:
            playbook = session.scalar(select(Playbook).where(Playbook.document_type == document_type))
            if playbook is None:
                playbook = Playbook(name=name, document_type=document_type)
                session.add(playbook)
                session.flush()
            if session.scalar(select(Rule.id).where(Rule.rule_id == rule["rule_id"]).limit(1)) is None:
                store_rule(session, playbook, RuleSpec.model_validate(rule | _COMMON))
                added += 1
    return added


if __name__ == "__main__":
    print(f"Added {seed()} rule(s).")
