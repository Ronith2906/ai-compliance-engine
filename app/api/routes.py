import json
import uuid
from dataclasses import asdict
from datetime import UTC, datetime
from decimal import Decimal
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.security import HTTPBearer
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy.orm import Session, sessionmaker

from app import claims, decisions
from app.agents.claim_intake import SIGNALS, run_claim_intake
from app.agents.intake import run_intake
from app.agents.workers import position_key
from app.auth import AUDIT, Refused, may_view, require
from app.config import MAX_UPLOAD_BYTES
from app.evidence.store import EvidenceStore, canonical
from app.models.db import User, session_factory
from app.pipeline import Intake, PipelineFailed, process, replay

# AuthMiddleware does the checking. This only tells /docs that a token is needed.
router = APIRouter(dependencies=[Depends(HTTPBearer())])
Number = Annotated[Decimal, Field(allow_inf_nan=False, max_digits=30, decimal_places=10)]


class SourceValues(BaseModel):
    """Trusted-side numbers to compare against, in the same units the document prints."""

    model_config = ConfigDict(extra="forbid")
    nav: Number | None = None
    prior_positions: dict[str, Number] = {}


def get_sessions() -> sessionmaker[Session]:
    return session_factory()


def get_intake() -> Intake:
    return run_intake


Sessions = Annotated[sessionmaker[Session], Depends(get_sessions)]


def get_user(request: Request) -> User:
    return request.state.user


CurrentUser = Annotated[User, Depends(get_user)]


def parse_source_values(raw: str) -> dict[str, Any]:
    def no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        out = dict(pairs)
        if len(out) != len(pairs):
            raise ValueError("duplicate key")
        return out

    def no_constants(name: str) -> None:
        raise ValueError(f"{name} is not a number")

    try:
        # Decimal, so a value is never rounded through a binary float before it is logged.
        data = json.loads(raw, parse_float=Decimal, parse_constant=no_constants, object_pairs_hook=no_duplicates)
        values = SourceValues.model_validate(data).model_dump(exclude_none=True)
        if len({position_key(n) for n in values["prior_positions"]}) != len(values["prior_positions"]):
            raise ValueError("the same position is listed twice (capitals and spacing are ignored)")
        return values
    except ValidationError as exc:
        detail = [{"field": ".".join(map(str, e["loc"])), "problem": e["msg"]} for e in exc.errors()]
        raise HTTPException(422, {"source_values": detail}) from None
    except (ValueError, RecursionError) as exc:
        raise HTTPException(422, {"source_values": f"invalid JSON: {exc}"}) from None


@router.post("/upload")
def upload(
    sessions: Sessions,
    user: CurrentUser,
    intake: Annotated[Intake, Depends(get_intake)],
    file: Annotated[UploadFile, File()],
    source_values: Annotated[str, Form()] = "{}",
    # For automated feeds: the person behind this file, as the feed states it.
    submitted_by: Annotated[str | None, Form(max_length=200)] = None,
) -> dict[str, Any]:
    values = parse_source_values(source_values)
    data = file.file.read(MAX_UPLOAD_BYTES + 1)
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(413, f"file is larger than {MAX_UPLOAD_BYTES} bytes")
    if b"%PDF-" not in data[:1024]:
        raise HTTPException(415, "file is not a PDF")
    filename = canonical(file.filename or "unnamed.pdf")[-255:]
    try:
        return process(sessions, filename, data, values, intake, user.token_sha256, submitted_by)
    except PipelineFailed as exc:
        raise HTTPException(
            500, {"message": "processing did not finish; see /replay for what was recorded", "document_id": str(exc.document_id)}
        ) from exc


class DeskProposal(BaseModel):
    """What the Recovery Desk scored. Logged as caller-supplied; the AI checks the signals."""

    model_config = ConfigDict(extra="forbid")
    decision: Literal["release", "hold", "close"]
    liability_score: Number
    collectability: Number
    net_recovery: Number
    days_to_deadline: Annotated[int, Field(ge=-100_000, le=100_000)] | None
    adverse_party_named: bool
    proof_of_payment: bool
    signals: dict[Literal[SIGNALS], bool]  # type: ignore[valid-type]


class ClaimRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    claim_id: Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,99}$")]
    notes: Annotated[str, Field(min_length=1, max_length=50_000)]
    desk: DeskProposal


def get_claim_intake() -> claims.ClaimIntake:
    return run_claim_intake


@router.post("/claims/assess")
async def assess_claim(
    request: Request,
    sessions: Sessions,
    user: CurrentUser,
    intake: Annotated[claims.ClaimIntake, Depends(get_claim_intake)],
) -> dict[str, Any]:
    raw = await request.body()
    try:
        # Decimal, so no score is rounded through a binary float before it is logged.
        body = ClaimRequest.model_validate(json.loads(raw, parse_float=Decimal))
    except ValidationError as exc:
        detail = [{"field": ".".join(map(str, e["loc"])), "problem": e["msg"]} for e in exc.errors()]
        raise HTTPException(422, detail) from None
    except (ValueError, RecursionError) as exc:
        raise HTTPException(422, f"invalid JSON: {exc}") from None
    try:
        return await run_in_threadpool(claims.assess, sessions, body.model_dump(), intake, user.token_sha256)
    except PipelineFailed as exc:
        raise HTTPException(
            500, {"message": "assessment did not finish; see /replay for what was recorded", "document_id": str(exc.document_id)}
        ) from exc


@router.get("/claims/{claim_id}/latest")
def latest_claim(claim_id: str, sessions: Sessions, user: CurrentUser) -> dict[str, Any]:
    with sessions() as session:
        document_id = claims.latest_claim_document(session, claim_id)
        if document_id is None or not may_view(session, user, document_id):
            raise Refused(404, "no assessment for this claim")
    return {"claim_id": claim_id, "document_id": str(document_id)}


@router.get("/replay/{document_id}")
def replay_document(document_id: uuid.UUID, sessions: Sessions, user: CurrentUser) -> dict[str, Any]:
    with sessions() as session:
        # The same answer for "missing" and "not yours", so nobody can probe for documents.
        if not may_view(session, user, document_id):
            raise Refused(404, "no evidence for this document")
    with sessions() as session:
        session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
        result = replay(session, document_id)
    if result is None:
        raise HTTPException(404, "no evidence for this document")
    return result


@router.get("/verify-chain")
def verify_chain(sessions: Sessions, user: CurrentUser) -> dict[str, Any]:
    if not user.roles:  # people who sign off may always check their own log
        require(user, AUDIT)
    with sessions() as session:
        report = EvidenceStore(session).inspect()
    return asdict(report) | {
        "verified_at": datetime.now(UTC).isoformat(),
        "note": "Save head_seq and head_hash outside this database: a removed tail or a full rewrite "
        "is detectable only against a previously saved head.",
    }


class DecisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decision: Literal["accepted", "rejected"]
    rationale: Annotated[str, Field(max_length=5000)]
    # The reviewer states which file they looked at; the service does not keep the PDF.
    document_sha256: str
    # What was checked by hand, and against what. Required to accept anything unverified.
    manual_check: Annotated[str, Field(max_length=5000)] | None = None
    # Why the uploader is accepting their own document, where the firm allows that at all.
    self_review_reason: Annotated[str, Field(max_length=5000)] | None = None


@router.get("/decisions")
def list_decisions(
    sessions: Sessions,
    user: CurrentUser,
    status: Literal["pending", "decided"] = "pending",
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> dict[str, Any]:
    with sessions() as session:
        return decisions.queue(session, user, status, limit)


@router.get("/decisions/{decision_id}")
def get_decision(decision_id: uuid.UUID, sessions: Sessions, user: CurrentUser) -> dict[str, Any]:
    with sessions() as session:
        return decisions.detail(session, user, decision_id)


@router.post("/decisions/{decision_id}")
def decide(decision_id: uuid.UUID, body: DecisionRequest, sessions: Sessions, user: CurrentUser) -> dict[str, Any]:
    with sessions.begin() as session:
        return decisions.decide(session, user.token_sha256, decision_id, **body.model_dump())
