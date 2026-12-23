"""Manage who may sign off.

    python -m app.reviewers add "Jo Smith" --role CCO --role "Compliance Officer"
    python -m app.reviewers list
    python -m app.reviewers deactivate REVIEWER_ID
"""

import argparse
import secrets
import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.decisions import hash_token
from app.evidence.store import EvidenceStore, canonical
from app.models.db import Reviewer, Rule, session_factory
from app.supervisor.engine import DEFAULT_ROLE

_ACTOR = "command line, identity not verified"


def known_roles(session: Session) -> set[str]:
    assigned = (action.get("assign_to") for action in session.scalars(select(Rule.action)))
    return {DEFAULT_ROLE} | {role for role in assigned if role}


def add_reviewer(session: Session, name: str, roles: list[str]) -> tuple[Reviewer, str]:
    """Returns the reviewer and their token. Only its hash is kept."""
    name, roles = canonical(name).strip(), sorted(set(roles))
    if not name or not roles:
        raise ValueError("a reviewer needs a name and at least one role")
    unknown = sorted(set(roles) - known_roles(session))
    if unknown:  # a typo would leave items nobody can decide
        raise ValueError(f"unknown role(s) {unknown}; known: {sorted(known_roles(session))}")
    token = secrets.token_urlsafe(32)
    reviewer = Reviewer(name=name, roles=roles, token_sha256=hash_token(token), active=True)
    session.add(reviewer)
    session.flush()
    EvidenceStore(session).append(
        "reviewer_added", {"reviewer_id": reviewer.id, "name": name, "roles": roles, "actor": _ACTOR}
    )
    return reviewer, token


def deactivate_reviewer(session: Session, reviewer_id: uuid.UUID) -> bool:
    reviewer = session.get(Reviewer, reviewer_id, with_for_update=True)
    if reviewer is None or not reviewer.active:
        return False
    reviewer.active = False
    session.flush()
    EvidenceStore(session).append(
        "reviewer_deactivated", {"reviewer_id": reviewer.id, "name": reviewer.name, "actor": _ACTOR}
    )
    return True


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m app.reviewers")
    commands = parser.add_subparsers(dest="command", required=True)
    add = commands.add_parser("add")
    add.add_argument("name")
    add.add_argument("--role", action="append", required=True, dest="roles")
    commands.add_parser("list")
    commands.add_parser("deactivate").add_argument("reviewer_id", type=uuid.UUID)
    args = parser.parse_args()

    with session_factory().begin() as session:
        EvidenceStore(session).init()
        if args.command == "add":
            try:
                reviewer, token = add_reviewer(session, args.name, args.roles)
            except ValueError as exc:
                parser.error(str(exc))
            message = f"Added {reviewer.name} ({reviewer.id}).\nToken, shown only once: {token}"
        elif args.command == "deactivate":
            message = "Deactivated." if deactivate_reviewer(session, args.reviewer_id) else "No active reviewer has that ID."
        else:
            rows = session.scalars(select(Reviewer).order_by(Reviewer.name))
            message = "\n".join(
                f"{r.id}  {'active  ' if r.active else 'inactive'}  {r.name}  ({', '.join(r.roles)})" for r in rows
            )
    print(message or "No reviewers yet.")  # after the commit, so a shown token always works


if __name__ == "__main__":
    main()
