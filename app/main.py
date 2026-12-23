from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.api.routes import router
from app.evidence.store import EvidenceStore
from app.models.db import session_factory
from app.pipeline import recover_interrupted


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    with session_factory().begin() as session:
        EvidenceStore(session).init()
    recover_interrupted(session_factory())
    yield


app = FastAPI(title="AI Compliance Engine", version="1.0.0", lifespan=lifespan)
app.include_router(router)
