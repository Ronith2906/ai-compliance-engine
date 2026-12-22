"""Tests run against real PostgreSQL, in a separate <name>_test database that is
dropped and rebuilt with Alembic. The configured database is never touched."""

import io
import os

import psycopg
import pytest
from psycopg import sql
from sqlalchemy.engine import make_url

from app.config import database_url

_admin = make_url(database_url())
_test = _admin.set(database=f"{_admin.database}_test")
os.environ["DATABASE_URL"] = _test.render_as_string(hide_password=False)


def _recreate(drop_only: bool = False) -> None:
    dsn = _admin.set(drivername="postgresql").render_as_string(hide_password=False)
    with psycopg.connect(dsn, autocommit=True) as conn:
        name = sql.Identifier(_test.database)
        conn.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(name))
        if not drop_only:
            conn.execute(sql.SQL("CREATE DATABASE {}").format(name))


@pytest.fixture
def sessions():
    from alembic import command
    from alembic.config import Config

    from app.evidence.store import EvidenceStore
    from app.models.db import get_engine, session_factory

    get_engine.cache_clear()
    _recreate()
    command.upgrade(Config("alembic.ini"), "head")
    factory = session_factory()
    with factory.begin() as s:
        EvidenceStore(s).init()
    yield factory
    get_engine().dispose()
    get_engine.cache_clear()
    _recreate(drop_only=True)


@pytest.fixture
def make_pdf():
    from reportlab.pdfgen import canvas

    def build(*lines: str) -> bytes:
        buffer = io.BytesIO()
        page = canvas.Canvas(buffer)
        for i, line in enumerate(lines):
            page.drawString(50, 780 - 20 * i, line)
        page.showPage()
        page.save()
        return buffer.getvalue()

    return build
