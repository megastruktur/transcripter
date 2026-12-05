"""MCP server: agent-facing search over the notes vault.

Mounted into the main FastAPI app by app.main — ``app.mount("/", …)``
AFTER every API route is registered (Starlette matches in order, so the
API wins; the sub-app serves exactly one endpoint, ``/mcp``). The bearer
middleware already covers ``/mcp`` (it is not in PUBLIC_PATHS): agents
authenticate with the same TRANSCRIPTER_TOKEN, header-only.

Transport: streamable HTTP, ``stateless_http`` + ``json_response`` —
each POST is standalone (no Mcp-Session-Id to lose behind a proxy) and
answers with a single JSON body. The server never initiates sampling or
elicitation, so no back channel is given up.

Tools (read-only, the SAME primitives the HTTP routes use — no HTTP
hop): ``search_notes`` walks the worker-built per-tag sqlite-vec index
files exactly like GET /search and GET /tags/{tag}/search, then
enriches every hit from the catalog with the recording's ``type`` (the
slug that routed its parse pipeline) and ``tags`` (the record groups) —
the two things the plain route hits omit. ``list_tags`` and
``list_types`` mirror GET /tags and GET /profiles; ``get_note`` returns
one recording's catalog row plus the exported vault note and transcript.

Errors the AGENT should act on (unknown tag/recording, missing index,
dead embed backend) raise ToolError — the SDK delivers that message as
the tool result. Unexpected crashes stay server-side (generic message),
matching the SDK's error contract.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from sqlalchemy import func, select

from app.config import ServerConfig, load_config
from app.db import Recording, get_session
from app.embeddings import embed_query, expected_index_meta
from app.routes.profiles import _list_profiles
from app.routes.tags import _normalize_tag, _tag_exists, _validate_tag
from app.semantic_index import (
    index_path,
    index_status,
    iter_indexes,
    knn_search_path,
    knn_search_rowids,
    read_index_meta,
    segment_rowids_for,
)
from app.vault import scan_recording_folders, vault_meta_artifact

_LOG = logging.getLogger("transcripter.api.mcp")

# The tool module owns its config: it is imported by app.main at startup,
# after the env/config path is fixed; the routes read app.state.config,
# but MCP tools receive no Request object.
CFG: ServerConfig = load_config()

# One exported note/transcript caps at this many chars — an agent wants
# the note, not the whole vault in one tool result.
_MAX_TEXT_CHARS = 80_000

mcp = MCPServer(
    "transcripter-notes",
    instructions=(
        "Search and read the user's Transcriptor Maximus notes: self-hosted "
        "call/meeting/session recordings, transcribed, diarized and "
        "summarized. Recordings are grouped by free-form tags; each has a "
        "type that selected its parse pipeline (profile). Start with "
        "search_notes, then get_note for the full text of a hit; list_tags "
        "and list_types show the available groups and pipelines."
    ),
)

# Mounted into app.main. session_manager exists only after this call —
# the host lifespan (mcp_lifespan) runs it, because a mounted sub-app's
# own lifespan never fires.
#
# transport_security off: the SDK auto-enables DNS-rebinding protection
# for its localhost default host and would 421 every real LAN/tailscale
# Host header. That protection guards browser-adjacent services without
# auth; this endpoint is token-gated by the same bearer middleware as
# every other route (the API's CORS is already allow-all) — the token is
# the boundary, and MCP clients are not browsers.
mcp_http_app = mcp.streamable_http_app(
    stateless_http=True,
    json_response=True,
    transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
)


@asynccontextmanager
async def mcp_lifespan() -> AsyncIterator[None]:
    """Enter the streamable-HTTP session manager for the host app."""
    async with mcp.session_manager.run():
        yield


def _read_capped(path: Path) -> str | None:
    """File text capped at _MAX_TEXT_CHARS; None when unreadable."""
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    if len(text) > _MAX_TEXT_CHARS:
        return text[:_MAX_TEXT_CHARS] + "\n\n[… truncated …]"
    return text


def _catalog_meta(recording_ids: set[str]) -> dict[str, dict]:
    """recording_id → {type, tags, recorded_at} from the catalog (one
    query; hits whose row vanished keep null fields)."""
    if not recording_ids:
        return {}
    gen = get_session()
    try:
        session = next(gen)
        rows = session.execute(
            select(Recording.id, Recording.type, Recording.tags, Recording.recorded_at).where(
                Recording.id.in_(recording_ids)
            )
        ).all()
        return {
            row.id: {
                "type": row.type,
                "tags": list(row.tags or []),
                "recorded_at": row.recorded_at.isoformat() if row.recorded_at else None,
            }
            for row in rows
        }
    finally:
        gen.close()


def _recording_ids_of_type(rtype: str) -> set[str]:
    """Catalog ids of every recording routed to this pipeline. ``type``
    is a property of the RECORDING, so filtered search must resolve the
    allowed recordings BEFORE ranking (see search_notes)."""
    gen = get_session()
    try:
        session = next(gen)
        return set(session.scalars(select(Recording.id).where(Recording.type == rtype)).all())
    finally:
        gen.close()


@mcp.tool()
def search_notes(query: str, k: int = 10, tag: str | None = None, type: str | None = None) -> dict:
    """Semantic search over the notes (transcript segments, best-first).

    Args:
        query: natural-language query (what to find in the recordings).
        k: max hits to return, 1..50.
        tag: restrict to one tag (a group of recordings); omit to search
            across every tag at once.
        type: restrict to recordings of this type — the pipeline slug
            that routed their parsing (e.g. ttrpg, meeting); omit for all.

    Returns {"query", "tag", "type", "k", "hits"}; every hit carries the
    source tag, recording_id, session_title, speaker, ts_start/ts_end,
    snippet, distance, plus the recording's type, tags and recorded_at
    from the catalog. Feed recording_id into get_note for the full text.
    With a ``type`` (or tag+type) filter the allowed segments are
    selected BEFORE ranking — ``type`` is a recording property, so the
    result never depends on how many nearer segments a wrong pipeline
    has (a lone far target behind thousands of distractors is still
    found, exactly).
    """
    q = (query or "").strip()
    if not q:
        raise ToolError("query is empty")
    k = max(1, min(int(k), 50))
    if type is not None:
        type = type.strip() or None

    try:
        query_vec = embed_query(q, CFG)
    except Exception:  # noqa: BLE001 — backend down = unavailable, not a crash
        _LOG.warning("mcp search: embedding backend failed", exc_info=True)
        query_vec = None
    if query_vec is None:
        raise ToolError("embedding backend unavailable")

    expected = expected_index_meta(CFG)
    if tag is not None:
        norm = _normalize_tag(tag)
        _validate_tag(norm)
        status = index_status(CFG.vault.path, norm)
        if status is None or status["segments"] == 0:
            if not _tag_exists(norm):
                raise ToolError(f"no recordings for tag {norm}")
            raise ToolError(
                f"no semantic index for tag {norm} — index it first (new recordings "
                "index automatically; run `docker compose exec worker python -m "
                "worker.backfill_index` for old ones)"
            )
        if any(status["meta"].get(key) != value for key, value in expected.items()):
            raise ToolError(
                f"index for tag {norm} was built with a different embedding "
                f"backend/model ({status['meta']}); re-index with `docker compose "
                "exec worker python -m worker.backfill_index`"
            )
        indexes: list[tuple[str, Path]] = [(norm, index_path(CFG.vault.path, norm))]
    else:
        indexes = iter_indexes(CFG.vault.path)
        if not indexes:
            raise ToolError(
                "no semantic indexes at all — index recordings first (new recordings "
                "index automatically; run `docker compose exec worker python -m "
                "worker.backfill_index` for old ones)"
            )

    # One KNN per index (k ≤ 50 ≤ the vec0 LIMIT cap), or — when a type
    # filter is active — an exact scan over the allowed segments only.
    # Corrupt/meta-mismatched files skip THAT index with a warning, one
    # bad file never kills the search.
    def _collect(collect_one) -> list[dict]:
        hits: list[dict] = []
        for slug, path in indexes:
            meta = read_index_meta(path)
            if any(meta.get(key) != value for key, value in expected.items()):
                _LOG.warning(
                    "mcp search: skipping tag index %s — meta %s != expected %s",
                    slug,
                    meta,
                    expected,
                )
                continue
            try:
                for h in collect_one(path):
                    h["tag"] = slug
                    hits.append(h)
            except Exception:  # noqa: BLE001 — one corrupt file ≠ a dead search
                _LOG.warning("mcp search: skipping unreadable index %s", path, exc_info=True)
                continue
        hits.sort(key=lambda h: h["distance"])
        return hits

    if type is None:
        hits = _collect(lambda path: knn_search_path(path, query_vec, k=k))
    else:
        allowed_ids = _recording_ids_of_type(type)
        hits = _collect(
            lambda path: knn_search_rowids(path, query_vec, segment_rowids_for(path, allowed_ids))
        )

    meta_by_id = _catalog_meta({h["recording_id"] for h in hits})
    out: list[dict] = []
    for h in hits:
        if len(out) >= k:
            break
        extra = meta_by_id.get(
            h["recording_id"], {"type": None, "tags": [], "recorded_at": None}
        )
        out.append(
            {
                "tag": h["tag"],
                "recording_id": h["recording_id"],
                "session_title": h["session_title"],
                "ts_start": h["ts_start"],
                "ts_end": h["ts_end"],
                "speaker": h["speaker"],
                "snippet": h["text"],
                "distance": h["distance"],
                "type": extra["type"],
                "tags": extra["tags"],
                "recorded_at": extra["recorded_at"],
            }
        )
    return {"query": q, "tag": _normalize_tag(tag) if tag is not None else None, "type": type, "k": k, "hits": out}


@mcp.tool()
def list_tags() -> dict:
    """List the tags (groups of recordings) with recording counts.

    Each item: tag, recordings count, registered (in the tag registry),
    vocabulary_count (registered entity vocabulary size) and context
    (the registry's per-tag description of what this group is for).
    Tags with zero recordings but a registry entry still list.
    """
    from app.routes.tags import tag_groups

    gen = get_session()
    try:
        session = next(gen)
        items = tag_groups(session)
    finally:
        gen.close()
    return {"items": items}


@mcp.tool()
def list_types() -> dict:
    """List the pipelines (recording types) with recording counts.

    A recording's type selected its parse pipeline (profile yaml):
    prompt, artifact naming, enrichment. Items join the distinct
    recordings.type counts with the profiles registry (profile_id,
    display_name, description, has_enrich). type null = the built-in
    default pipeline (recordings with no type). Registered profiles
    with zero recordings still list.
    """
    gen = get_session()
    try:
        session = next(gen)
        rows = session.execute(
            select(Recording.type, func.count()).group_by(Recording.type)
        ).all()
    finally:
        gen.close()
    counts = {row[0]: row[1] for row in rows}
    profiles = {p["type"]: p for p in _list_profiles(CFG.profiles.path)}
    items: list[dict] = []
    for rtype in sorted(counts, key=lambda t: (t is None, t or "")):
        p = profiles.pop(rtype, None) if rtype is not None else None
        items.append(
            {
                "type": rtype,
                "recordings": counts[rtype],
                "profile_id": p["id"] if p else None,
                "display_name": p["display_name"] if p else None,
                "description": p["description"] if p else None,
                "has_enrich": p["has_enrich"] if p else None,
            }
        )
    for rtype, p in sorted(profiles.items()):
        items.append(
            {
                "type": rtype,
                "recordings": 0,
                "profile_id": p["id"],
                "display_name": p["display_name"],
                "description": p["description"],
                "has_enrich": p["has_enrich"],
            }
        )
    return {"items": items}


@mcp.tool()
def get_note(recording_id: str) -> dict:
    """Full note for one recording (use a recording_id from search_notes).

    Returns the catalog row (title, tags, type, recorded_at,
    duration_sec, state) plus the exported vault note (``note``) and the
    transcript artifact (``transcript``), best-effort from the vault —
    null when that artifact was never generated. Long texts are capped.
    """
    gen = get_session()
    try:
        session = next(gen)
        rec = session.get(Recording, recording_id)
    finally:
        gen.close()
    if rec is None:
        raise ToolError(f"no recording {recording_id}")

    note_parts: list[str] = []
    folders = scan_recording_folders(CFG, rec.id)
    for folder in folders:
        for md in sorted(folder.glob("*.md")):
            body = _read_capped(md)
            if body:
                note_parts.append(f"# {md.name}\n\n{body}")
    transcript_path = vault_meta_artifact(CFG, rec.id, "transcript.md")

    return {
        "recording_id": rec.id,
        "title": rec.title,
        "tags": list(rec.tags or []),
        "type": rec.type,
        "recorded_at": rec.recorded_at.isoformat() if rec.recorded_at else None,
        "duration_sec": rec.duration_sec,
        "state": rec.state.value,
        "vault_folder": folders[0].name if folders else None,
        "note": "\n\n".join(note_parts) or None,
        "transcript": _read_capped(transcript_path) if transcript_path else None,
    }
