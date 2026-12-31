import os

ENGINE_VERSION = "1.2.0"
# Who reads documents: the only step that uses AI. The model ID the API reports back is
# what gets logged per run.
_DEFAULT_MODELS = {"anthropic": "claude-sonnet-5-6", "openai": "gpt-6.2-sol"}
INTAKE_PROVIDER = os.environ.get("INTAKE_PROVIDER", "").strip().lower() or "anthropic"
if INTAKE_PROVIDER not in _DEFAULT_MODELS:
    raise RuntimeError(f"INTAKE_PROVIDER must be one of: {', '.join(_DEFAULT_MODELS)}")
INTAKE_MODEL = os.environ.get("INTAKE_MODEL", "").strip() or _DEFAULT_MODELS[INTAKE_PROVIDER]
MAX_UPLOAD_BYTES = int(os.environ.get("MAX_UPLOAD_BYTES", str(25 * 1024 * 1024)))

# For firms where one person has to do both. Each use needs a reason and is logged as not independent.
ALLOW_SELF_REVIEW = os.environ.get("ALLOW_SELF_REVIEW", "false").strip().lower() == "true"


def database_url() -> str:
    url = os.environ.get("DATABASE_URL")
    if not url:
        raise RuntimeError("DATABASE_URL is not set")
    for prefix in ("postgresql://", "postgres://"):
        if url.startswith(prefix):
            url = "postgresql+psycopg://" + url[len(prefix):]
    if not url.startswith("postgresql+psycopg://"):
        raise RuntimeError("DATABASE_URL must point to PostgreSQL")
    return url
