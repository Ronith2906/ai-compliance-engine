import os

ENGINE_VERSION = "1.1.0"
# Alias-free model ID; the ID the API reports back is what gets logged per run.
INTAKE_MODEL = os.environ.get("INTAKE_MODEL", "claude-sonnet-5-6")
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
