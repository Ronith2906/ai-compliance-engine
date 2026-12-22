from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.evidence.store import EvidenceError, EvidenceStore


def fill(sessions, n=20):
    for i in range(n):
        with sessions.begin() as s:
            EvidenceStore(s).append("test", {"i": i, "amount": Decimal("1E+2"), "text": "é\x00\ud800", "n": [None, True]})


def report(sessions):
    with sessions() as s:
        return EvidenceStore(s).inspect()


def tamper(sessions, statement):
    """What a database owner could do: switch the guard off, then change rows."""
    with sessions.begin() as s:
        s.execute(text("ALTER TABLE evidence_entries DISABLE TRIGGER USER"))
        s.execute(text(statement))
        s.execute(text("ALTER TABLE evidence_entries ENABLE TRIGGER USER"))


def test_chain_is_intact_after_twenty_entries(sessions):
    fill(sessions)
    with sessions() as s:
        assert EvidenceStore(s).verify_chain() is True
    r = report(sessions)
    assert (r.entries_checked, r.head_seq) == (21, 20)  # genesis plus twenty


@pytest.mark.parametrize("statement,bad_seq", [
    ("UPDATE evidence_entries SET payload = jsonb_set(payload, '{i}', '999') WHERE seq = 10", 10),
    ("UPDATE evidence_entries SET event_type = 'other' WHERE seq = 7", 7),
    ("UPDATE evidence_entries SET created_at = created_at + interval '1 microsecond' WHERE seq = 20", 20),
    ("UPDATE evidence_entries SET entry_hash = repeat('a', 64) WHERE seq = 5", 5),
    ("DELETE FROM evidence_entries WHERE seq = 12", 12),
    ("DELETE FROM evidence_entries WHERE seq = 0", 0),
    ("DELETE FROM evidence_entries", 0),
])
def test_tampering_is_detected_and_located(sessions, statement, bad_seq):
    fill(sessions)
    tamper(sessions, statement)
    r = report(sessions)
    assert r.valid is False and r.first_bad_seq == bad_seq


def test_removed_tail_is_only_visible_against_a_saved_head(sessions):
    fill(sessions)
    saved = report(sessions)
    tamper(sessions, "DELETE FROM evidence_entries WHERE seq > 15")
    now = report(sessions)
    assert now.valid is True  # the documented limit of any self-contained chain
    assert (now.head_seq, now.head_hash) != (saved.head_seq, saved.head_hash)


@pytest.mark.parametrize("statement", [
    "UPDATE evidence_entries SET event_type = 'x'", "DELETE FROM evidence_entries", "TRUNCATE evidence_entries",
])
def test_database_refuses_changes(sessions, statement):
    with pytest.raises(DBAPIError, match="append-only"), sessions.begin() as s:
        s.execute(text(statement))


def test_concurrent_appends_keep_one_chain(sessions):
    def add(i):
        with sessions.begin() as s:
            EvidenceStore(s).append("parallel", {"i": i})

    with ThreadPoolExecutor(10) as pool:
        list(pool.map(add, range(50)))
    r = report(sessions)
    assert r.valid and r.entries_checked == 51


def test_rolled_back_append_leaves_no_trace(sessions):
    with pytest.raises(ZeroDivisionError), sessions.begin() as s:
        EvidenceStore(s).append("doomed", {})
        1 / 0
    fill(sessions, 1)
    assert report(sessions).valid and report(sessions).entries_checked == 2


def test_floats_and_a_wiped_chain_are_refused(sessions):
    with sessions() as s, pytest.raises(EvidenceError):
        EvidenceStore(s).append("x", {"v": 0.1})
    tamper(sessions, "DELETE FROM evidence_entries")
    with sessions() as s, pytest.raises(EvidenceError, match="not initialised"):
        EvidenceStore(s).append("x", {})
