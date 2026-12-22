"""Append-only, hash-chained evidence store.

Tamper-evident, not tamper-proof: any partial edit, reorder, gap or deletion inside
the chain is detected. Someone with full control of the database could cut off the
tail or rewrite every entry; that is detectable only against a head hash saved
outside this database, which is why `inspect` and /upload return the head.
"""

import hashlib
import json
import re
import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.models.db import EvidenceEntry

HASH_VERSION = 1
GENESIS_EVENT = "genesis"
GENESIS_PREV_HASH = "0" * 64
GENESIS_PAYLOAD = {"chain": "ai-compliance-engine"}
_LOCK_KEY = 0x45564944  # "EVID"
_UNSTORABLE = re.compile("[\x00\ud800-\udfff]")  # PostgreSQL JSONB refuses these


class EvidenceError(RuntimeError):
    pass


def canonical(value: Any) -> Any:
    """Reduce to types that survive a JSONB round trip unchanged. Floats are refused."""
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, str):
        return _UNSTORABLE.sub("\ufffd", value)
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise EvidenceError("non-finite number in evidence")
        return format(value, "f")
    if isinstance(value, datetime):
        return _timestamp(value)
    if isinstance(value, (date, uuid.UUID)):
        return str(value)
    if isinstance(value, (list, tuple)):
        return [canonical(v) for v in value]
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            if not isinstance(k, str):
                raise EvidenceError("evidence keys must be strings")
            key = canonical(k)
            if key in out:
                raise EvidenceError("evidence keys collide after cleaning")
            out[key] = canonical(v)
        return out
    raise EvidenceError(f"cannot store {type(value).__name__} in evidence")


def _timestamp(value: datetime) -> str:
    if value.tzinfo is None:
        raise EvidenceError("evidence timestamps must be timezone-aware")
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def compute_hash(
    *, seq: int, event_type: str, document_id: uuid.UUID | None, payload: dict[str, Any],
    prev_hash: str, created_at: datetime, hash_version: int,
) -> str:
    body = json.dumps(
        {
            "seq": seq,
            "event_type": event_type,
            "document_id": str(document_id) if document_id else None,
            "payload": payload,
            "prev_hash": prev_hash,
            "created_at": _timestamp(created_at),
            "hash_version": hash_version,
        },
        sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False,
    )
    return hashlib.sha256(body.encode()).hexdigest()


@dataclass(frozen=True)
class ChainReport:
    valid: bool
    entries_checked: int
    genesis_hash: str | None
    head_seq: int | None
    head_hash: str | None
    first_bad_seq: int | None = None
    problem: str | None = None


_COLUMNS = (
    EvidenceEntry.seq, EvidenceEntry.event_type, EvidenceEntry.document_id, EvidenceEntry.payload,
    EvidenceEntry.prev_hash, EvidenceEntry.entry_hash, EvidenceEntry.hash_version, EvidenceEntry.created_at,
)


def row_hash_ok(row: Any) -> bool:
    try:
        return row.entry_hash == compute_hash(
            seq=row.seq, event_type=row.event_type, document_id=row.document_id, payload=row.payload,
            prev_hash=row.prev_hash, created_at=row.created_at, hash_version=row.hash_version,
        )
    except (ValueError, TypeError, EvidenceError):
        return False


class EvidenceStore:
    """Bound to the caller's session, so evidence commits or rolls back together with
    the state change it describes. Never call `append` and then do slow work before
    committing: the chain lock is held until the transaction ends."""

    def __init__(self, session: Session):
        self.session = session

    def _lock(self) -> None:
        # Its own statement, so the head SELECT that follows gets a fresh snapshot.
        self.session.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": _LOCK_KEY})

    def _head(self) -> Any:
        return self.session.execute(
            select(EvidenceEntry.seq, EvidenceEntry.entry_hash).order_by(EvidenceEntry.seq.desc()).limit(1)
        ).first()

    def init(self) -> None:
        """Write the genesis entry if the chain is empty."""
        self._lock()
        if self._head() is None:
            self._insert(0, GENESIS_EVENT, None, GENESIS_PAYLOAD, GENESIS_PREV_HASH)

    def append(self, event_type: str, payload: dict[str, Any], document_id: uuid.UUID | None = None) -> EvidenceEntry:
        self._lock()
        head = self._head()
        if head is None:
            # Never re-create genesis silently: an empty chain may mean a wiped one.
            raise EvidenceError("evidence chain is not initialised")
        return self._insert(head.seq + 1, event_type, document_id, payload, head.entry_hash)

    def _insert(
        self, seq: int, event_type: str, document_id: uuid.UUID | None, payload: dict[str, Any], prev_hash: str
    ) -> EvidenceEntry:
        fields = {
            "seq": seq,
            "event_type": event_type,
            "document_id": document_id,
            "payload": canonical(payload),
            "prev_hash": prev_hash,
            "created_at": datetime.now(UTC),
            "hash_version": HASH_VERSION,
        }
        entry = EvidenceEntry(**fields, entry_hash=compute_hash(**fields))
        self.session.add(entry)
        self.session.flush()
        return entry

    def entries_for(self, document_id: uuid.UUID) -> list[Any]:
        return list(
            self.session.execute(
                select(*_COLUMNS).where(EvidenceEntry.document_id == document_id).order_by(EvidenceEntry.seq)
            )
        )

    def verify_chain(self) -> bool:
        return self.inspect().valid

    def inspect(self) -> ChainReport:
        """Walk the whole chain in one statement. Plain columns, not ORM objects,
        so the session's identity map cannot mask a change made in the database."""
        rows = self.session.execute(
            select(*_COLUMNS).order_by(EvidenceEntry.seq).execution_options(yield_per=1000)
        )
        genesis = head_seq = head_hash = None
        count = 0

        def bad(seq: int, problem: str) -> ChainReport:
            rows.close()
            return ChainReport(False, count, genesis, head_seq, head_hash, seq, problem)

        for row in rows:
            count += 1
            if row.seq != count - 1:
                return bad(count - 1, "entry is missing")
            if row.prev_hash != (GENESIS_PREV_HASH if count == 1 else head_hash):
                return bad(row.seq, "previous hash does not match")
            if count == 1 and (row.event_type != GENESIS_EVENT or row.payload != GENESIS_PAYLOAD):
                return bad(row.seq, "genesis entry is not genuine")
            if not row_hash_ok(row):
                return bad(row.seq, "contents do not match the stored hash")
            genesis = genesis or row.entry_hash
            head_seq, head_hash = row.seq, row.entry_hash
        if count == 0:
            return bad(0, "genesis entry is missing")
        return ChainReport(True, count, genesis, head_seq, head_hash)
