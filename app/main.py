import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from starlette.responses import JSONResponse

from app.api.routes import router
from app.auth import AuthMiddleware, Refused
from app.evidence.store import EvidenceStore
from app.models.db import session_factory
from app.pipeline import recover_interrupted

# Uvicorn leaves other loggers silent, and who opened what has to be answerable.
logging.getLogger("app").setLevel(logging.INFO)
if not logging.getLogger().handlers and not logging.getLogger("app").handlers:
    _handler = logging.StreamHandler()
    _handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
    logging.getLogger("app").addHandler(_handler)


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    with session_factory().begin() as session:
        EvidenceStore(session).init()
    recover_interrupted(session_factory())
    yield


app = FastAPI(title="AI Compliance Engine", version="1.0.0", lifespan=lifespan)
app.include_router(router)
app.add_middleware(AuthMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.exception_handler(Refused)
def refused(_: Request, exc: Refused) -> JSONResponse:
    return exc.response()
