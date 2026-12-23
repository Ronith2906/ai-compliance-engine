"""Who is calling, and what they may do.

Every request needs a personal token, checked before any of the request body is read, so
a stranger cannot fill the disk. New routes are closed by default. Work that writes
evidence checks the token again inside its own transaction, because it may have been
revoked while a large file was still arriving.
"""

import hashlib
import logging
import uuid
from datetime import UTC, datetime
from typing import Any

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.config import MAX_UPLOAD_BYTES
from app.evidence.store import canonical
from app.models.db import Document, HumanDecision, User, session_factory

log = logging.getLogger(__name__)

UPLOAD, AUDIT = "upload", "audit"
PERMISSIONS = (UPLOAD, AUDIT)
_OPEN_PATHS = {"/docs", "/docs/oauth2-redirect", "/redoc", "/openapi.json"}  # no data in them
_UPLOAD_BODY = MAX_UPLOAD_BYTES + 1024 * 1024  # room for the form around the file
_OTHER_BODY = 256 * 1024


class Refused(Exception):
    def __init__(self, status: int, detail: Any):
        super().__init__(detail)
        self.status, self.detail = status, detail

    def response(self) -> JSONResponse:
        headers = {"WWW-Authenticate": "Bearer"} if self.status == 401 else None
        return JSONResponse({"detail": canonical(self.detail)}, self.status, headers)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def authenticate(session: Session, token_sha256: str, *, lock: bool = False) -> User:
    query = select(User).where(User.token_sha256 == token_sha256, User.active)
    # Locked while writing, so access cannot be taken away between this check and the commit.
    user = session.scalar(query.with_for_update(read=True) if lock else query)
    if user is None:
        raise Refused(401, "unknown or deactivated token")
    if user.token_expires_at <= datetime.now(UTC):
        raise Refused(401, "token expired; ask for a new one (python -m app.users rotate)")
    return user


def require(user: User, permission: str) -> None:
    if permission not in user.permissions:
        raise Refused(403, f"this needs the {permission!r} permission")


def may_view(session: Session, user: User, document_id: uuid.UUID) -> bool:
    if AUDIT in user.permissions:
        return True
    if session.scalar(select(Document.uploaded_by).where(Document.id == document_id)) == user.id:
        return True
    return session.scalar(
        select(HumanDecision.id)
        .where(HumanDecision.document_id == document_id, HumanDecision.assigned_to.in_(user.roles)).limit(1)
    ) is not None


def _is_upload(scope: Scope) -> bool:
    return scope["path"].rstrip("/").endswith("/upload")


def _check(scope: Scope) -> User:
    scheme, _, token = Headers(scope=scope).get("authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise Refused(401, "send your token as a Bearer token")
    with session_factory()() as session:
        return authenticate(session, hash_token(token.strip()))


class AuthMiddleware:
    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "websocket":
            return await send({"type": "websocket.close", "code": 1008})
        if scope["type"] != "http" or scope["path"] in _OPEN_PATHS:
            return await self.app(scope, receive, send)

        limit = _UPLOAD_BODY if _is_upload(scope) else _OTHER_BODY
        user = None
        try:
            user = await run_in_threadpool(_check, scope)
            if _is_upload(scope):
                require(user, UPLOAD)
            declared = Headers(scope=scope).get("content-length", "")
            if declared.isdigit() and int(declared) > limit:
                raise Refused(413, f"request is larger than {limit} bytes")
        except Refused as exc:
            log.warning(
                "refused %s %r: %s %s (user %s)", scope["method"], scope["path"], exc.status, exc.detail,
                user.id if user else "unknown",
            )
            return await exc.response()(scope, receive, send)
        scope.setdefault("state", {})["user"] = user
        received = 0

        async def capped_receive() -> Message:
            nonlocal received
            message = await receive()
            received += len(message.get("body", b""))
            if received > limit:
                raise HTTPException(413, f"request is larger than {limit} bytes")
            return message

        async def logged_send(message: Message) -> None:
            if message["type"] == "http.response.start":
                log.info("user %s %s %r: %s", user.id, scope["method"], scope["path"], message["status"])
            await send(message)

        await self.app(scope, capped_receive, logged_send)
