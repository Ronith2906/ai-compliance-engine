import uuid
from datetime import date, datetime
from functools import lru_cache
from typing import Any

from sqlalchemy import (
    BigInteger, CheckConstraint, Date, DateTime, ForeignKey, Integer, String, Text,
    UniqueConstraint, Uuid, create_engine, func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, relationship, sessionmaker

from app.config import database_url


class Base(DeclarativeBase):
    type_annotation_map = {dict[str, Any]: JSONB, list[Any]: JSONB, datetime: DateTime(timezone=True)}


def _pk() -> Mapped[uuid.UUID]:
    return mapped_column(Uuid, primary_key=True, default=uuid.uuid4)


def _created() -> Mapped[datetime]:
    return mapped_column(server_default=func.now())


class Playbook(Base):
    __tablename__ = "playbooks"

    id: Mapped[uuid.UUID] = _pk()
    name: Mapped[str] = mapped_column(String(200), unique=True)
    document_type: Mapped[str] = mapped_column(String(50), unique=True)
    created_at: Mapped[datetime] = _created()
    rules: Mapped[list["Rule"]] = relationship(back_populates="playbook")


class Rule(Base):
    """One approved version of a rule. Rows never change (enforced by a trigger);
    a change is a new version with its own authority."""

    __tablename__ = "rules"
    __table_args__ = (
        UniqueConstraint("rule_id", "version"),
        CheckConstraint("effective_end >= effective_start", name="ck_rules_window"),
        CheckConstraint("precedence >= 1", name="ck_rules_precedence"),
    )

    id: Mapped[uuid.UUID] = _pk()
    playbook_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("playbooks.id"), index=True)
    rule_id: Mapped[str] = mapped_column(String(100))
    version: Mapped[int] = mapped_column(Integer)
    condition: Mapped[str] = mapped_column(Text)
    action: Mapped[dict[str, Any]]
    precedence: Mapped[int] = mapped_column(Integer)
    effective_start: Mapped[date] = mapped_column(Date)
    effective_end: Mapped[date] = mapped_column(Date)
    approver_name: Mapped[str] = mapped_column(String(200))
    approved_at: Mapped[datetime]
    created_at: Mapped[datetime] = _created()
    playbook: Mapped[Playbook] = relationship(back_populates="rules")


class Document(Base):
    """Holds the full text, so retention and deletion rules can apply here
    and never need to touch the evidence chain."""

    __tablename__ = "documents"

    id: Mapped[uuid.UUID] = _pk()
    filename: Mapped[str] = mapped_column(String(255))
    sha256: Mapped[str] = mapped_column(String(64), index=True)
    size_bytes: Mapped[int] = mapped_column(Integer)
    # Null only for documents from before logins. Fixed at upload (enforced by a trigger).
    uploaded_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    text: Mapped[str | None] = mapped_column(Text)
    # Kept when `text` is blanked for a deletion request. Null when nothing was readable.
    text_sha256: Mapped[str | None] = mapped_column(String(64), index=True)
    source_values: Mapped[dict[str, Any]]
    document_type: Mapped[str | None] = mapped_column(String(50))
    playbook_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("playbooks.id"))
    # processing | passed | escalated | failed, and once every role has decided:
    # accepted | accepted_unverified | rejected
    status: Mapped[str] = mapped_column(String(20))
    created_at: Mapped[datetime] = _created()


class AgentRun(Base):
    __tablename__ = "agent_runs"

    id: Mapped[uuid.UUID] = _pk()
    document_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("documents.id"), index=True)
    agent: Mapped[str] = mapped_column(String(100))
    status: Mapped[str] = mapped_column(String(20))  # succeeded | failed
    model: Mapped[str | None] = mapped_column(String(100))
    prompt_version: Mapped[str | None] = mapped_column(String(50))
    output: Mapped[dict[str, Any]]
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = _created()


class User(Base):
    """A person, or a system that feeds documents in. Deactivated, never deleted."""

    __tablename__ = "users"
    __table_args__ = (
        CheckConstraint(
            "kind = 'person' OR (kind = 'system' AND roles = '[]'::jsonb AND permissions <@ '[\"upload\"]'::jsonb)",
            name="ck_users_kind",
        ),
    )

    id: Mapped[uuid.UUID] = _pk()
    name: Mapped[str] = mapped_column(String(200))
    kind: Mapped[str] = mapped_column(String(10))  # person | system
    roles: Mapped[list[Any]]  # what they may sign off for
    permissions: Mapped[list[Any]]  # upload | audit
    token_sha256: Mapped[str] = mapped_column(String(64), unique=True)
    token_expires_at: Mapped[datetime]
    active: Mapped[bool] = mapped_column(default=True)
    created_at: Mapped[datetime] = _created()


class HumanDecision(Base):
    """An item waiting for a person. It can go from pending to decided exactly once
    (enforced by a trigger), and then never changes."""

    __tablename__ = "human_decisions"

    id: Mapped[uuid.UUID] = _pk()
    document_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("documents.id"), index=True)
    assigned_to: Mapped[str] = mapped_column(String(200))
    status: Mapped[str] = mapped_column(String(20), default="pending")
    reasons: Mapped[list[Any]]
    reviewer_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    decided_by: Mapped[str | None] = mapped_column(String(200))
    decision: Mapped[str | None] = mapped_column(String(50))
    rationale: Mapped[str | None] = mapped_column(Text)
    manual_check: Mapped[str | None] = mapped_column(Text)
    self_review_reason: Mapped[str | None] = mapped_column(Text)
    decided_at: Mapped[datetime | None]
    created_at: Mapped[datetime] = _created()


class EvidenceEntry(Base):
    """Append-only (enforced by triggers). Write only through app.evidence.store."""

    __tablename__ = "evidence_entries"

    seq: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    event_type: Mapped[str] = mapped_column(String(100))
    # Deliberately no foreign key: a document may be deleted, its evidence may not.
    document_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, index=True)
    payload: Mapped[dict[str, Any]]
    prev_hash: Mapped[str] = mapped_column(String(64), unique=True)
    entry_hash: Mapped[str] = mapped_column(String(64), unique=True)
    hash_version: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[datetime]


@lru_cache
def get_engine() -> Engine:
    # READ COMMITTED matters: the evidence store must see the head committed
    # by whoever held its lock before us.
    return create_engine(database_url(), isolation_level="READ COMMITTED", pool_pre_ping=True)


def session_factory() -> sessionmaker[Session]:
    return sessionmaker(get_engine(), expire_on_commit=False)
