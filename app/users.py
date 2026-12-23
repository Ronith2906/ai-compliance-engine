"""Manage who may use the service. Every change needs --by and --reason, which are
recorded in the evidence chain as stated, not verified.

    python -m app.users add "Jo Smith" --role CCO --can audit --by "Al Lee" --reason "New CCO"
    python -m app.users add "NAV feed" --system --can upload --by "Al Lee" --reason "Nightly feed"
    python -m app.users grant  USER_ID --can upload --by ... --reason ...
    python -m app.users revoke USER_ID --role CCO   --by ... --reason ...
    python -m app.users rotate USER_ID              --by ... --reason ...
    python -m app.users deactivate USER_ID          --by ... --reason ...
    python -m app.users list
    python -m app.users history
"""

import argparse
import secrets
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.auth import PERMISSIONS, UPLOAD, hash_token
from app.evidence.store import EvidenceStore, canonical
from app.models.db import EvidenceEntry, HumanDecision, Rule, User, session_factory
from app.supervisor.engine import DEFAULT_ROLE

MAX_DAYS = 365
DEFAULT_DAYS = {"person": 90, "system": 365}
_EVENTS = (
    "user_added", "user_access_changed", "user_token_rotated", "user_deactivated",
    "reviewer_added", "reviewer_deactivated",  # written by earlier versions
)


def known_roles(session: Session) -> set[str]:
    assigned = (action.get("assign_to") for action in session.scalars(select(Rule.action)))
    return {DEFAULT_ROLE} | {role for role in assigned if role}


def add_user(
    session: Session, name: str, *, by: str, reason: str, roles: list[str] = [], permissions: list[str] = [],
    kind: str = "person", days: int | None = None,
) -> tuple[User, str]:
    """Returns the user and their token. Only its hash is kept."""
    name = canonical(name).strip()
    if not name or not (roles or permissions):
        raise ValueError("a user needs a name and at least one --role or --can")
    _check_access(session, kind, roles, permissions)
    token, expires = _new_token(kind, days)
    user = User(
        name=name, kind=kind, roles=sorted(set(roles)), permissions=sorted(set(permissions)),
        token_sha256=hash_token(token), token_expires_at=expires, active=True,
    )
    session.add(user)
    _record(session, "user_added", user, by, reason)
    return user, token


def change_access(
    session: Session, user_id: uuid.UUID, *, by: str, reason: str, roles: list[str] = [],
    permissions: list[str] = [], remove: bool = False,
) -> User:
    user = _locked(session, user_id)
    if not (roles or permissions):
        raise ValueError("say what to change with --role or --can")
    if remove:
        missing = (set(roles) - set(user.roles)) | (set(permissions) - set(user.permissions))
        if missing:
            raise ValueError(f"{user.name} does not have {sorted(missing)}")
        user.roles = sorted(set(user.roles) - set(roles))
        user.permissions = sorted(set(user.permissions) - set(permissions))
    else:
        _check_access(session, user.kind, roles, permissions)
        user.roles = sorted({*user.roles, *roles})
        user.permissions = sorted({*user.permissions, *permissions})
    _record(session, "user_access_changed", user, by, reason)
    return user


def rotate_token(
    session: Session, user_id: uuid.UUID, *, by: str, reason: str, days: int | None = None
) -> tuple[User, str]:
    """The old token stops working at once."""
    user = _locked(session, user_id)
    token, user.token_expires_at = _new_token(user.kind, days)
    user.token_sha256 = hash_token(token)
    _record(session, "user_token_rotated", user, by, reason)
    return user, token


def deactivate_user(session: Session, user_id: uuid.UUID, *, by: str, reason: str) -> User:
    user = _locked(session, user_id)
    user.active = False
    _record(session, "user_deactivated", user, by, reason)
    return user


def roles_nobody_can_accept_for(session: Session, roles: set[str], except_user: uuid.UUID | None = None) -> list[str]:
    held: set[str] = set()
    for user in session.scalars(select(User).where(User.active, User.token_expires_at > datetime.now(UTC))):
        if user.id != except_user:
            held |= set(user.roles)
    return sorted(roles - held)


def _check_access(session: Session, kind: str, roles: list[str], permissions: list[str]) -> None:
    unknown = sorted(set(roles) - known_roles(session))
    if unknown:  # a typo would leave items nobody can decide
        raise ValueError(f"unknown role(s) {unknown}; known: {sorted(known_roles(session))}")
    if set(permissions) - set(PERMISSIONS):
        raise ValueError(f"permissions are {', '.join(PERMISSIONS)}")
    if kind == "system" and (roles or set(permissions) - {UPLOAD}):
        raise ValueError("a system can only upload; sign-off and audit belong to people")


def _new_token(kind: str, days: int | None) -> tuple[str, datetime]:
    days = DEFAULT_DAYS[kind] if days is None else days
    if not 1 <= days <= MAX_DAYS:
        raise ValueError(f"--days must be between 1 and {MAX_DAYS}")
    return secrets.token_urlsafe(32), datetime.now(UTC) + timedelta(days=days)


def _locked(session: Session, user_id: uuid.UUID) -> User:
    user = session.get(User, user_id, with_for_update=True, populate_existing=True)
    if user is None or not user.active:
        raise ValueError("no active user has that ID")
    return user


def _record(session: Session, event: str, user: User, by: str, reason: str) -> None:
    by, reason = canonical(by).strip(), canonical(reason).strip()
    if not by or not reason:
        raise ValueError("--by and --reason must not be blank")
    session.flush()
    EvidenceStore(session).append(
        event,
        {
            "user_id": user.id, "name": user.name, "kind": user.kind, "roles": user.roles,
            "permissions": user.permissions, "token_expires_at": user.token_expires_at, "active": user.active,
            "changed_by_stated_not_verified": by, "reason": reason,
        },
    )


def _uncovered(session: Session) -> list[str]:
    lines = []
    for role in roles_nobody_can_accept_for(session, known_roles(session)):
        waiting = session.scalar(
            select(func.count()).select_from(HumanDecision)
            .where(HumanDecision.assigned_to == role, HumanDecision.status == "pending")
        )
        lines.append(f"WARNING: nobody can sign off for {role} ({waiting} item(s) waiting)")
    return lines


def _access(source: dict[str, Any]) -> str:
    return ", ".join([*source.get("roles", []), *(f"can {p}" for p in source.get("permissions", []))]) or "no access"


def _list(session: Session) -> list[str]:
    now, lines = datetime.now(UTC), []
    for u in session.scalars(select(User).order_by(User.name)):
        state = "inactive" if not u.active else "EXPIRED" if u.token_expires_at <= now else "active"
        access = _access({"roles": u.roles, "permissions": u.permissions})
        lines.append(f"{u.id}  {state:8}  token until {u.token_expires_at:%Y-%m-%d}  {u.name} [{u.kind}]  ({access})")
    return lines or ["No users yet."]


def _history(session: Session) -> list[str]:
    """Read from the evidence chain, so it shows what was logged, not the current table."""
    lines = []
    for e in session.scalars(select(EvidenceEntry).where(EvidenceEntry.event_type.in_(_EVENTS)).order_by(EvidenceEntry.seq)):
        p = e.payload
        by = p.get("changed_by_stated_not_verified", "not recorded")
        lines.append(
            f"{e.created_at.astimezone(UTC):%Y-%m-%d %H:%M} UTC  {e.event_type}  {p['name']} "
            f"({_access(p)})  by {by}: {p.get('reason', 'not recorded')}"
        )
    return lines or ["No access changes recorded."]


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m app.users")
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("add", "grant", "revoke", "rotate", "deactivate"):
        command = commands.add_parser(name)
        if name == "add":
            command.add_argument("name")
            command.add_argument("--system", action="store_true", help="an automated feed, not a person")
        else:
            command.add_argument("user_id", type=uuid.UUID)
        if name in ("add", "grant", "revoke"):
            command.add_argument("--role", action="append", default=[], dest="roles")
            command.add_argument("--can", action="append", default=[], dest="permissions", choices=PERMISSIONS)
        if name in ("add", "rotate"):
            command.add_argument("--days", type=int)
        command.add_argument("--by", required=True)
        command.add_argument("--reason", required=True)
    commands.add_parser("list")
    commands.add_parser("history")
    args = parser.parse_args()

    try:
        with session_factory().begin() as session:
            EvidenceStore(session).init()
            lines = _run(session, args)
    except ValueError as exc:
        parser.error(str(exc))
    print("\n".join(lines))  # after the commit, so a shown token always works


def _run(session: Session, args: argparse.Namespace) -> list[str]:
    if args.command == "history":
        return _history(session)
    if args.command == "list":
        return _list(session) + _uncovered(session)
    who = {"by": args.by, "reason": args.reason}
    token = None
    if args.command == "add":
        user, token = add_user(
            session, args.name, roles=args.roles, permissions=args.permissions,
            kind="system" if args.system else "person", days=args.days, **who,
        )
    elif args.command == "rotate":
        user, token = rotate_token(session, args.user_id, days=args.days, **who)
    elif args.command == "deactivate":
        user = deactivate_user(session, args.user_id, **who)
    else:
        user = change_access(
            session, args.user_id, roles=args.roles, permissions=args.permissions,
            remove=args.command == "revoke", **who,
        )
    lines = [f"Done: {args.command} {user.name} ({user.id})."]
    if token:
        lines += [f"Works until {user.token_expires_at:%Y-%m-%d}. Token, shown only once: {token}"]
    return lines + _uncovered(session)


if __name__ == "__main__":
    main()
