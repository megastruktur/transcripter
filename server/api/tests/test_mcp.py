"""MCP surface: POST /mcp (streamable HTTP, stateless + JSON).

Contract:
- /mcp is bearer-guarded like every non-public route (401 without the
  token; API routes still win over the mounted sub-app);
- tools/list exposes search_notes, list_tags, list_types, get_note;
- search_notes: global cross-tag KNN over the per-tag index files (same
  primitives + meta guards as GET /search), tag-scoped mode with the
  route's 404/503 semantics surfaced as tool errors, per-hit catalog
  enrichment (type/tags/recorded_at) and exact ``type`` post-filter;
- list_tags: registry union with recording counts + per-tag context;
- list_types: distinct recordings.type counts joined with the profiles
  registry (null type = built-in default pipeline; registered pipelines
  with zero recordings still list);
- get_note: catalog row + exported vault note + transcript artifact;
  unknown id → tool error naming the recording.

The MCP module (MCPServer + its single-use streamable-HTTP session
manager) reloads WITH the host app here: each test's lifespan consumes
its own manager, mirroring the one-lifespan-per-process production run.
"""

from __future__ import annotations

import importlib
import json
import sqlite3
import struct
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
import yaml
from fastapi.testclient import TestClient

# Deterministic fake query vector — dimension must match the index files
# these tests build (8). Never touches a real model.
_DIM = 8
_QVEC = [0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8]
_META = {"backend": "local", "model": "onnx:bge-m3-int8", "dimensions": str(_DIM)}

_HEADERS = {
    "content-type": "application/json",
    "accept": "application/json, text/event-stream",
}

_PROFILE_YAML = {
    "id": "ttrpg-session-log",
    "version": "1.0.0",
    "display_name": "TTRPG session log",
    "description": "RPG session artifact",
    "type": "ttrpg",
    "summarize": {"prompt": "Summarize: {transcript}", "output_artifact": "session-log.md"},
}


@pytest.fixture()
def client(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.setenv("TRANSCRIPTER_TOKEN", "sekrit")
    from app import temporal_client

    monkeypatch.setattr(temporal_client, "start_pipeline", AsyncMock(return_value="wf-test"))
    monkeypatch.setattr(temporal_client, "regenerate_stage", AsyncMock(return_value="wf-regen"))
    monkeypatch.setattr(temporal_client, "start_export", AsyncMock(return_value="wf-export"))

    from app import mcp_server

    mcp_server = importlib.reload(mcp_server)  # fresh MCPServer + session manager per test
    from app import main

    main = importlib.reload(main)
    with TestClient(main.app) as c:  # context manager → lifespan runs the MCP manager
        c.headers.update({"authorization": "Bearer sekrit", **_HEADERS})
        yield c, mcp_server


def _build_index(
    transcripts: Path,
    slug: str,
    *,
    rows: list[tuple[str, str, float, float, str, str, list[float]]],
    meta: dict[str, str] | None = None,
) -> Path:
    """Write a REAL vec0 index the way worker.semantic_index does (same
    schema + meta) so the tool's read path is exercised for real."""
    import sqlite_vec

    idx = transcripts / "indexes"
    idx.mkdir(parents=True, exist_ok=True)
    path = idx / f"{slug}.sqlite"
    db = sqlite3.connect(path)
    db.enable_load_extension(True)
    sqlite_vec.load(db)
    db.enable_load_extension(False)
    db.execute(f"CREATE VIRTUAL TABLE segments USING vec0(embedding float[{_DIM}])")
    db.execute(
        "CREATE TABLE segments_meta (recording_id TEXT NOT NULL, "
        "session_title TEXT NOT NULL DEFAULT '', ts_start REAL NOT NULL, "
        "ts_end REAL NOT NULL, speaker TEXT NOT NULL DEFAULT '', "
        "text TEXT NOT NULL, indexed_at TEXT NOT NULL)"
    )
    db.execute("CREATE TABLE index_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    for rid, title, ts0, ts1, speaker, text, vec in rows:
        cur = db.execute(
            "INSERT INTO segments_meta (recording_id, session_title, ts_start, "
            "ts_end, speaker, text, indexed_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (rid, title, ts0, ts1, speaker, text, "2026-08-29T00:00:00"),
        )
        blob = struct.pack(f"{len(vec)}f", *vec)
        db.execute(
            "INSERT INTO segments (rowid, embedding) VALUES (?, ?)",
            (cur.lastrowid, blob),
        )
    db.executemany(
        "INSERT INTO index_meta (key, value) VALUES (?, ?)",
        (meta or _META).items(),
    )
    db.commit()
    db.close()
    return path


def _mk_recording(
    rid: str,
    title: str,
    tags: list[str],
    *,
    type: str | None = None,
    recorded_at: datetime | None = None,
) -> None:
    from app.db import Recording, RecordingState, get_session

    gen = get_session()
    try:
        session = next(gen)
        session.add(
            Recording(
                id=rid,
                title=title,
                tags=tags,
                state=RecordingState.done,
                type=type,
                recorded_at=recorded_at,
            )
        )
        session.commit()
    finally:
        gen.close()


def rpc(client: TestClient, method: str, params: dict | None = None, *, id_: int = 1) -> dict:
    payload: dict = {"jsonrpc": "2.0", "id": id_, "method": method}
    if params is not None:
        payload["params"] = params
    resp = client.post("/mcp", content=json.dumps(payload), headers=_HEADERS)
    assert resp.status_code == 200, resp.text
    return resp.json()


def call_tool(client: TestClient, name: str, arguments: dict) -> dict:
    """Dict-returning tools come back as a JSON text block (the SDK
    builds structuredContent only for typed output schemas)."""
    result = rpc(client, "tools/call", {"name": name, "arguments": arguments})["result"]
    assert result.get("isError") is False, result
    text = "".join(
        block.get("text", "") for block in result.get("content", []) if block.get("type") == "text"
    )
    return json.loads(text)


def tool_error(client: TestClient, name: str, arguments: dict) -> str:
    result = rpc(client, "tools/call", {"name": name, "arguments": arguments})["result"]
    assert result.get("isError") is True, result
    return " ".join(block.get("text", "") for block in result.get("content", []))


def _patch_search_env(
    client: TestClient, mcp_server, monkeypatch: pytest.MonkeyPatch, transcripts: Path
) -> None:
    monkeypatch.setattr(mcp_server.CFG.vault, "path", transcripts)
    monkeypatch.setattr(mcp_server, "embed_query", lambda q, cfg: list(_QVEC))
    monkeypatch.setattr(mcp_server, "expected_index_meta", lambda cfg: dict(_META))


# ---------- transport ----------


def test_mcp_requires_bearer(client) -> None:
    c, _ = client
    c.headers.pop("authorization")
    resp = c.post(
        "/mcp",
        content=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}),
        headers=_HEADERS,
    )
    assert resp.status_code == 401


def test_api_routes_win_over_mcp_mount(client) -> None:
    c, _ = client
    assert c.get("/health").status_code == 200


def test_tools_listed(client) -> None:
    c, _ = client
    result = rpc(c, "tools/list", {})["result"]
    names = {t["name"] for t in result["tools"]}
    assert names == {"search_notes", "list_tags", "list_types", "get_note"}


# ---------- search_notes ----------


@pytest.fixture()
def search_env(client, monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """Two indexed tags (`quest` near, `goblin-far` far) with catalog
    rows carrying distinct type/tags; `rid-c` has NO catalog row (hits
    must keep null enrichment)."""
    c, mcp_server = client
    transcripts = tmp_path / "transcripts"
    _patch_search_env(c, mcp_server, monkeypatch, transcripts)

    _mk_recording(
        "rid-a-0000",
        "Boss fight",
        ["pathfinder"],
        type="ttrpg",
        recorded_at=datetime(2026, 12, 1, 10, 0, tzinfo=UTC),
    )
    _mk_recording("rid-b-0000", "Camp watch", ["meeting"], type="meeting")
    _build_index(
        transcripts,
        "quest",
        rows=[("rid-a-0000", "Boss fight", 65.0, 71.0, "spk_1", "Галахад бросает вызов", list(_QVEC))],
    )
    _build_index(
        transcripts,
        "goblin-far",
        rows=[("rid-b-0000", "Camp watch", 10.0, 20.0, "spk_0", "filler talk", [-0.8, -0.7, -0.6, -0.5, -0.4, -0.3, -0.2, -0.1])],
    )
    _build_index(
        transcripts,
        "rid-c-00",
        rows=[("rid-c-0000", "Orphan segment", 1.0, 2.0, "spk_0", "stale catalog row", list(_QVEC))],
    )
    return {"client": c, "transcripts": transcripts}


def test_search_enriches_hits_with_catalog(search_env) -> None:
    c = search_env["client"]
    out = call_tool(c, "search_notes", {"query": "галахад", "k": 10})
    assert out["query"] == "галахад"
    assert out["tag"] is None
    hits = out["hits"]
    assert len(hits) == 3
    # nearest first: exact-vector matches (distance ~0) over the far one;
    # ties keep the stable per-slug iteration order (rid-a before rid-c)
    assert [h["recording_id"] for h in hits] == ["rid-a-0000", "rid-c-0000", "rid-b-0000"]
    top = hits[0]
    assert top["tag"] == "quest"
    assert top["session_title"] == "Boss fight"
    assert top["snippet"] == "Галахад бросает вызов"
    assert top["type"] == "ttrpg"
    assert top["tags"] == ["pathfinder"]
    assert top["recorded_at"] == "2026-12-01T10:00:00"
    assert hits[1]["type"] is None
    assert hits[1]["tags"] == []
    # vanished catalog row → null enrichment, never a crash
    assert hits[2]["type"] == "meeting"
    assert hits[2]["tags"] == ["meeting"]


def test_search_tag_scoped(search_env) -> None:
    c = search_env["client"]
    out = call_tool(c, "search_notes", {"query": "галахад", "tag": "Quest"})
    assert out["tag"] == "quest"
    assert [h["recording_id"] for h in out["hits"]] == ["rid-a-0000"]


def test_search_type_filter(search_env) -> None:
    c = search_env["client"]
    out = call_tool(c, "search_notes", {"query": "anything", "type": "ttrpg", "k": 10})
    assert [h["recording_id"] for h in out["hits"]] == ["rid-a-0000"]
    assert out["type"] == "ttrpg"


# ---------- type filter must exhaust the index (review REJECT #1) ----------


@pytest.mark.parametrize("k", [1, 10, 50])
def test_search_type_filter_exhausts_tagged_index(
    client, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, k: int
) -> None:
    """Many NEAR wrong-type segments must not hide a lone far target of
    the requested pipeline: allowed segments are selected BEFORE
    ranking, so the result cannot depend on the distractor count."""
    c, mcp_server = client
    transcripts = tmp_path / "transcripts"
    _patch_search_env(c, mcp_server, monkeypatch, transcripts)
    _mk_recording("near-meeting", "Meeting", ["shared"], type="meeting")
    _mk_recording("target-ttrpg", "Session", ["shared"], type="ttrpg")
    rows = [
        ("near-meeting", "Meeting", float(i), float(i + 1), "spk_0", "near wrong pipeline", list(_QVEC))
        for i in range(k * 4)
    ]
    rows.append(
        ("target-ttrpg", "Session", 0.0, 1.0, "spk_0", "only requested pipeline", [-v for v in _QVEC])
    )
    _build_index(transcripts, "shared", rows=rows)

    out = call_tool(c, "search_notes", {"query": "session", "k": k, "tag": "shared", "type": "ttrpg"})
    assert [h["recording_id"] for h in out["hits"]] == ["target-ttrpg"]
    assert out["hits"][0]["type"] == "ttrpg"


# ---------- the vec0 KNN window must NOT bound filtered search (review REJECT #2) ----------


@pytest.mark.parametrize("tag", ["shared", None])
def test_search_type_filter_beyond_vec0_knn_window(
    client, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, tag: str | None
) -> None:
    """4096 nearer wrong-pipeline segments (== the vec0 LIMIT/k cap on a
    single KNN) + 1 farther target: a wider-window KNN returns [] here.
    Filtered search ranks ONLY allowed segments, so the target survives
    — in both tag-scoped and global mode (review boundary probe)."""
    c, mcp_server = client
    transcripts = tmp_path / "transcripts"
    _patch_search_env(c, mcp_server, monkeypatch, transcripts)
    _mk_recording("near-meeting", "Meeting", ["shared"], type="meeting")
    _mk_recording("target-ttrpg", "Session", ["shared"], type="ttrpg")
    rows = [
        ("near-meeting", "Meeting", float(i), float(i + 1), "spk_0", "wrong pipeline", list(_QVEC))
        for i in range(4096)
    ]
    rows.append(
        ("target-ttrpg", "Session", 0.0, 1.0, "spk_0", "requested pipeline", [-v for v in _QVEC])
    )
    _build_index(transcripts, "shared", rows=rows)

    args: dict = {"query": "session", "k": 1, "type": "ttrpg"}
    if tag is not None:
        args["tag"] = tag
    out = call_tool(c, "search_notes", args)
    assert [h["recording_id"] for h in out["hits"]] == ["target-ttrpg"]


def test_search_type_filter_merges_allowed_chunks(
    client, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An allowed set LARGER than one vec0 chunk (>4096 rowids) spans
    two exact scans — merged best-first, it must still yield the true
    global top-k over the requested pipeline."""
    c, mcp_server = client
    transcripts = tmp_path / "transcripts"
    _patch_search_env(c, mcp_server, monkeypatch, transcripts)
    _mk_recording("near-meeting", "Meeting", ["shared"], type="meeting")
    _mk_recording("many-ttrpg", "Sessions", ["shared"], type="ttrpg")
    rows = [
        ("many-ttrpg", "Sessions", float(i), float(i + 1), "spk_0", "allowed pipeline", list(_QVEC))
        for i in range(4200)
    ]
    rows += [
        ("near-meeting", "Meeting", float(i), float(i + 1), "spk_0", "wrong pipeline", [-v for v in _QVEC])
        for i in range(10)
    ]
    _build_index(transcripts, "shared", rows=rows)

    out = call_tool(c, "search_notes", {"query": "sessions", "k": 5, "type": "ttrpg"})
    hits = out["hits"]
    assert len(hits) == 5
    assert {h["recording_id"] for h in hits} == {"many-ttrpg"}
    distances = [h["distance"] for h in hits]
    assert distances == sorted(distances)
    assert all(d < 1e-6 for d in distances)  # nearest allowed segments first


def test_search_type_filter_exhausts_global_index(
    client, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Same exhaustion rule for the global cross-tag path."""
    c, mcp_server = client
    transcripts = tmp_path / "transcripts"
    _patch_search_env(c, mcp_server, monkeypatch, transcripts)
    _mk_recording("near-meeting", "Meeting", ["meeting"], type="meeting")
    _mk_recording("target-ttrpg", "Session", ["pathfinder"], type="ttrpg")
    rows = [
        ("near-meeting", "Meeting", float(i), float(i + 1), "spk_0", "near wrong pipeline", list(_QVEC))
        for i in range(40)
    ]
    target = ("target-ttrpg", "Session", 0.0, 1.0, "spk_0", "only requested pipeline", [-v for v in _QVEC])
    _build_index(transcripts, "meeting", rows=rows)
    _build_index(transcripts, "pathfinder", rows=[target])

    out = call_tool(c, "search_notes", {"query": "session", "k": 10, "type": "ttrpg"})
    assert [h["recording_id"] for h in out["hits"]] == ["target-ttrpg"]


def test_search_unknown_tag_errors(search_env) -> None:
    c = search_env["client"]
    message = tool_error(c, "search_notes", {"query": "x", "tag": "nope"})
    assert "no recordings for tag nope" in message


def test_search_empty_query_errors(search_env) -> None:
    c = search_env["client"]
    message = tool_error(c, "search_notes", {"query": "   "})
    assert "query is empty" in message


# ---------- list_tags ----------


def test_list_tags_includes_context_and_registry(client) -> None:
    c, _ = client
    from app.db import TagDef, get_session

    _mk_recording("rid-t1-0000", "One", ["pathfinder"])
    _mk_recording("rid-t2-0000", "Two", ["pathfinder", "meeting"])
    gen = get_session()
    try:
        session = next(gen)
        session.add(
            TagDef(
                name="pathfinder",
                vocabulary=["Галахад"],
                context="RPG party sessions",
            )
        )
        session.add(TagDef(name="wishlist", vocabulary=[], context=""))
        session.commit()
    finally:
        gen.close()

    out = call_tool(c, "list_tags", {})
    by_tag = {item["tag"]: item for item in out["items"]}
    assert by_tag["pathfinder"]["count"] == 2
    assert by_tag["pathfinder"]["registered"] is True
    assert by_tag["pathfinder"]["vocabulary_count"] == 1
    assert by_tag["pathfinder"]["context"] == "RPG party sessions"
    # registry-only tag (zero recordings) still lists
    assert by_tag["wishlist"]["count"] == 0
    assert by_tag["wishlist"]["registered"] is True
    # unregistered tag from recordings lists with empty context
    assert by_tag["meeting"]["registered"] is False
    assert by_tag["meeting"]["context"] == ""


# ---------- list_types ----------


def test_list_types_joins_profiles(client, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    c, mcp_server = client
    profiles_dir = tmp_path / "profiles"
    profiles_dir.mkdir()
    (profiles_dir / "ttrpg.yaml").write_text(yaml.safe_dump(_PROFILE_YAML), encoding="utf-8")
    monkeypatch.setattr(mcp_server.CFG.profiles, "path", profiles_dir)

    _mk_recording("rid-y1-0000", "Typed", ["x"], type="ttrpg")
    _mk_recording("rid-y2-0000", "Untyped", ["y"])

    out = call_tool(c, "list_types", {})
    by_type = {item["type"]: item for item in out["items"]}
    assert by_type["ttrpg"]["recordings"] == 1
    assert by_type["ttrpg"]["profile_id"] == "ttrpg-session-log"
    assert by_type["ttrpg"]["display_name"] == "TTRPG session log"
    assert by_type["ttrpg"]["has_enrich"] is False
    # null type = built-in default pipeline
    assert by_type[None]["recordings"] == 1
    assert by_type[None]["profile_id"] is None
    # registered pipeline with zero recordings still lists
    assert "meeting" not in by_type


# ---------- get_note ----------


def test_get_note_returns_catalog_and_vault_texts(
    client, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    c, mcp_server = client
    transcripts = tmp_path / "transcripts"
    monkeypatch.setattr(mcp_server.CFG.vault, "path", transcripts)
    rid = "a1b2c3d4-0000-0000-0000-000000000001"
    _mk_recording(
        rid,
        "Boss fight",
        ["pathfinder"],
        type="ttrpg",
        recorded_at=datetime(2026, 12, 1, 10, 0, tzinfo=UTC),
    )
    folder = transcripts / "2026" / "12" / f"2026-12-01_10-00 Boss fight {rid[:8]}"
    (folder / ".transcripter" / "meta").mkdir(parents=True)
    (folder / "session-log.md").write_text("# Session\n\nГалахад побеждает.", encoding="utf-8")
    (folder / ".transcripter" / "meta" / "transcript.md").write_text(
        "[00:01] spk_0: Привет", encoding="utf-8"
    )

    out = call_tool(c, "get_note", {"recording_id": rid})
    assert out["recording_id"] == rid
    assert out["title"] == "Boss fight"
    assert out["tags"] == ["pathfinder"]
    assert out["type"] == "ttrpg"
    assert out["recorded_at"] == "2026-12-01T10:00:00"
    assert out["state"] == "done"
    assert out["vault_folder"] == f"2026-12-01_10-00 Boss fight {rid[:8]}"
    assert "Галахад побеждает." in out["note"]
    assert "spk_0: Привет" in out["transcript"]


def test_get_note_unknown_id_errors(client) -> None:
    c, _ = client
    message = tool_error(c, "get_note", {"recording_id": "nope"})
    assert "no recording nope" in message
