import json
import uuid
from dataclasses import asdict
from datetime import UTC, datetime
from decimal import Decimal
from typing import Annotated, Any

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy.orm import Session, sessionmaker

from app.agents.intake import run_intake
from app.config import MAX_UPLOAD_BYTES
from app.evidence.store import EvidenceStore, canonical
from app.models.db import session_factory
from app.pipeline import Intake, PipelineFailed, process, replay

router = APIRouter()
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
        return SourceValues.model_validate(data).model_dump(exclude_none=True)
    except ValidationError as exc:
        detail = [{"field": ".".join(map(str, e["loc"])), "problem": e["msg"]} for e in exc.errors()]
        raise HTTPException(422, {"source_values": detail}) from None
    except (ValueError, RecursionError) as exc:
        raise HTTPException(422, {"source_values": f"invalid JSON: {exc}"}) from None


@router.post("/upload")
def upload(
    sessions: Sessions,
    intake: Annotated[Intake, Depends(get_intake)],
    file: Annotated[UploadFile, File()],
    source_values: Annotated[str, Form()] = "{}",
) -> dict[str, Any]:
    values = parse_source_values(source_values)
    data = file.file.read(MAX_UPLOAD_BYTES + 1)
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(413, f"file is larger than {MAX_UPLOAD_BYTES} bytes")
    if b"%PDF-" not in data[:1024]:
        raise HTTPException(415, "file is not a PDF")
    filename = canonical(file.filename or "unnamed.pdf")[-255:]
    try:
        return process(sessions, filename, data, values, intake)
    except PipelineFailed as exc:
        raise HTTPException(
            500, {"message": "processing failed; sent to a human", "document_id": str(exc.document_id)}
        ) from exc


@router.get("/replay/{document_id}")
def replay_document(document_id: uuid.UUID, sessions: Sessions) -> dict[str, Any]:
    with sessions() as session:
        result = replay(session, document_id)
    if result is None:
        raise HTTPException(404, "no evidence for this document")
    return result


@router.get("/verify-chain")
def verify_chain(sessions: Sessions) -> dict[str, Any]:
    with sessions() as session:
        report = EvidenceStore(session).inspect()
    return asdict(report) | {
        "verified_at": datetime.now(UTC).isoformat(),
        "note": "Save head_seq and head_hash outside this database: a removed tail or a full rewrite "
        "is detectable only against a previously saved head.",
    }
