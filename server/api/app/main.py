"""Transcriptor API entrypoint."""

import asyncio
import hmac
import os
import re
import sys
from contextlib import asynccontextmanager, suppress

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app import reaper
from app.config import ServerConfig, load_config
from app.db import STAGE_KINDS, Base, engine, init_engine
from app.mcp_server import mcp_http_app, mcp_lifespan
from app.routes import presets, recordings, regenerate, search, settings, tags, vault
from app.routes import profiles as profiles_route

PUBLIC_PATHS = {"/health", "/docs", "/openapi.json"}
# <audio> elements cannot send Authorization, so the bearer middleware below
# additionally accepts ?token= — on this exact path shape only.
AUDIO_PATH_RE = re.compile(r"^/recordings/[0-9a-f-]{36}/audio$")


def _check_startup() -> None:
    config_path = os.environ.get("TRANSCRIPTER_CONFIG", "/etc/transcripter/config.yaml")
    if os.path.isdir(config_path):
        sys.exit(
            f"config path {config_path} is a directory — this usually means the "
            "compose bind-mount found no config.yaml on the host. "
            "Copy server/config.example.yaml to server/config.yaml first."
        )
    if not os.path.exists(config_path):
        sys.exit(
            f"config file {config_path} not found — "
            "copy server/config.example.yaml to server/config.yaml and restart."
        )


_check_startup()

cfg: ServerConfig = load_config()

@asynccontextmanager
async def _lifespan(_app: FastAPI):
    # MCP streamable-HTTP session manager: a mounted sub-app's own
    # lifespan never fires, so the host enters it here (the manager is
    # created at import time of app.mcp_server, see mcp_http_app).
    async with mcp_lifespan():
        # Abandoned-upload reaper: fails `uploading` rows idle past
        # cfg.upload_ttl_hours (sweeps once at startup, then periodically).
        task = asyncio.create_task(reaper.reaper_loop(cfg.upload_ttl_hours))
        try:
            yield
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task


app = FastAPI(title="Transcriptor API", lifespan=_lifespan)
# LAN clients: Tauri webview (tauri://localhost, http://localhost:5173 dev)
app.add_middleware(
    CORSMiddleware,
    allow_origin_regex=".*",  # single-user LAN; token is the auth boundary
    allow_methods="*",
    allow_headers="*",
)
app.state.config = cfg
app.state.on_finalize = lambda rec_id, duration: regenerate.trigger_pipeline_async(rec_id, duration)
init_engine(cfg.database.url)
Base.metadata.create_all(bind=engine())


def _migrate_stage_kind_enum() -> None:
    """create_all never alters an EXISTING Postgres enum: databases created
    before a new stage kind (e.g. `chunk`) need their stage_kind type
    extended explicitly. Idempotent; SQLite test databases skip it (their
    Enum is a CHECK constraint rebuilt with the schema)."""
    if engine().dialect.name != "postgresql":
        return
    from sqlalchemy import text

    with engine().begin() as conn:
        for kind in STAGE_KINDS:
            conn.execute(text(f"ALTER TYPE stage_kind ADD VALUE IF NOT EXISTS '{kind}'"))


def _migrate_tags_column() -> None:
    """Backfill `tags` for databases created before the knowledge-graph
    feature landed. create_all only sees the CURRENT schema, so pre-tags
    Postgres recordings tables get the column added at startup. Tagged
    recordings get a GIN index for substring-array queries (the ?q=
    path falls back to a cast + ilike today, but the index is cheap
    insurance and matches the contract documented in the wave-A plan).
    Idempotent: ADD COLUMN IF NOT EXISTS + CREATE INDEX IF NOT EXISTS.
    SQLite has no TEXT[]; create_all already builds the JSON variant."""
    if engine().dialect.name != "postgresql":
        return
    from sqlalchemy import text

    with engine().begin() as conn:
        conn.execute(
            text("ALTER TABLE recordings ADD COLUMN IF NOT EXISTS tags TEXT[] NOT NULL DEFAULT '{}'")
        )
        conn.execute(
            text("CREATE INDEX IF NOT EXISTS ix_recordings_tags ON recordings USING GIN (tags)")
        )


def _migrate_type_columns() -> None:
    """Phase 0 (type/freehand-tag split): add ``recordings.type`` and
    ``recordings.recorded_at`` for databases created before the feature.
    create_all only sees the CURRENT schema; existing Postgres tables keep
    their old shape, so the columns are added idempotently at startup
    (same pattern as _migrate_tags_column).

    The type backfill is ONE-OFF and guarded by ``WHERE type IS NULL``:
    existing recordings are typed by matching their current tags against
    the Phase-0 mapping (pathfinder → ttrpg, meeting/совещание → meeting);
    the guard makes re-runs no-ops so manual type edits are never
    overwritten. SQLite test databases get both columns from create_all.
    """
    if engine().dialect.name != "postgresql":
        return
    from sqlalchemy import text

    with engine().begin() as conn:
        conn.execute(text("ALTER TABLE recordings ADD COLUMN IF NOT EXISTS type TEXT"))
        conn.execute(
            text("ALTER TABLE recordings ADD COLUMN IF NOT EXISTS recorded_at TIMESTAMP")
        )
        conn.execute(
            text(
                "UPDATE recordings SET type = CASE "
                "WHEN tags @> ARRAY['pathfinder'] THEN 'ttrpg' "
                "WHEN tags @> ARRAY['meeting'] OR tags @> ARRAY['совещание'] THEN 'meeting' "
                "ELSE NULL END "
                "WHERE type IS NULL"
            )
        )


def _backfill_tag_defs() -> None:
    """Tag-registry superset invariant: every tag carried by any recording
    has a tag_defs row (auto-registration normally maintains this on
    create/PATCH; this catches recordings predating the registry — the
    v0.24.0 deploy had five tags with zero registry rows and the tag
    pages 404'd — plus restores from old backups and manual INSERTs).
    NOT one-off by design: ON CONFLICT DO NOTHING makes re-runs free, so
    the invariant is re-established on every startup. Runs on BOTH
    dialects (Postgres: SQL unnest; SQLite: ORM loop — the JSON-variant
    tags column has no unnest; the table always exists, create_all ran
    above)."""
    from sqlalchemy import text

    if engine().dialect.name == "postgresql":
        with engine().begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO tag_defs (name, vocabulary, context, created_at, updated_at) "
                    "SELECT DISTINCT t, '{}'::text[], '', now(), now() "
                    "FROM recordings, unnest(recordings.tags) AS t "
                    "WHERE t <> '' ON CONFLICT (name) DO NOTHING"
                )
            )
    else:
        from app.db import Recording, TagDef, get_session

        gen = get_session()
        try:
            session = next(gen)
            names = {
                tag
                for rec in session.query(Recording).all()
                for tag in (rec.tags or [])
                if tag
            }
            for name in names:
                if session.get(TagDef, name) is None:
                    session.add(TagDef(name=name))
            session.commit()
        finally:
            gen.close()


def _migrate_tag_defs_context() -> None:
    """Add ``tag_defs.context`` for databases created before the
    per-tag LLM context feature. create_all only sees the CURRENT
    schema; existing Postgres tables keep their old shape, so the
    column is added idempotently at startup (same pattern as
    _migrate_tags_column). SQLite test databases get the column from
    create_all."""
    if engine().dialect.name != "postgresql":
        return
    from sqlalchemy import text

    with engine().begin() as conn:
        conn.execute(
            text(
                "ALTER TABLE tag_defs ADD COLUMN IF NOT EXISTS context TEXT NOT NULL DEFAULT ''"
            )
        )

_migrate_stage_kind_enum()
_migrate_tags_column()
_migrate_type_columns()
_migrate_tag_defs_context()
_backfill_tag_defs()

app.include_router(recordings.router)
app.include_router(regenerate.router)
app.include_router(settings.router)
app.include_router(vault.router)
app.include_router(profiles_route.router)
app.include_router(tags.router)
app.include_router(search.router)
app.include_router(presets.router)

@app.middleware("http")
async def bearer_auth(request: Request, call_next):
    token = os.environ.get("TRANSCRIPTER_TOKEN", "")
    # This middleware is added after CORSMiddleware, so it wraps it: preflight
    # would be rejected here before CORS could answer. Preflight carries no
    # credentials by spec, so let OPTIONS through — the real request is authed.
    if token and request.method != "OPTIONS" and request.url.path not in PUBLIC_PATHS:
        auth = request.headers.get("authorization", "")
        ok = hmac.compare_digest(auth, f"Bearer {token}")
        # Query-token fallback for <audio src>: exact audio path only, still
        # constant-time compared. Every other route stays header-only — a
        # ?token= there (no valid header) is a 401 like before.
        if not ok and AUDIO_PATH_RE.match(request.url.path):
            ok = hmac.compare_digest(request.query_params.get("token", ""), token)
        if not ok:
            return JSONResponse({"detail": "unauthorized"}, status_code=401)
    return await call_next(request)


@app.get("/health")
async def health() -> dict[str, str]:
    # APP_VERSION is a docker build-arg (release tag, e.g. "v0.31.0") set
    # in the image ENV; local uvicorn runs without it report "dev".
    return {"status": "ok", "version": os.environ.get("APP_VERSION", "dev")}


# MCP notes-search sub-app: mounted at the very END, after every route
# (including /health above) — Starlette matches routes in order and this
# Mount catches everything left, so anything below it would be shadowed.
# The sub-app serves exactly one endpoint, /mcp (streamable HTTP,
# stateless + JSON). /mcp is not in PUBLIC_PATHS, so the bearer
# middleware already guards it: agents send the same TRANSCRIPTER_TOKEN
# header. Unknown paths now 404 from the sub-app instead of FastAPI.
app.mount("/", mcp_http_app)
