"""Unified Transactional Storage & Hybrid Memory DB (SQLite-WAL + FTS5 + Vector Recall).

Replaces dozens of scattered flat JSON/JSONL files with ONE crash-safe, multi-tenant relational store
designed for zero-ops single-VPS deployment (SQLite-WAL) and clean horizontal migration to Postgres + pgvector:

  * sessions & messages  durable stateless conversation history across restarts and worker nodes
  * memories + FTS5      hybrid recall combining BM25 full-text search (FTS5) + cosine vector similarity
                         fused with Reciprocal Rank Fusion (RRF)
  * workflows            durable multi-tenant state for goals, schedules, event triggers, and batches
  * audit_log            queryable structured ledger for spend accounting, gate verdicts, and forensics

Security: database file is chmod 0o600 on creation (POSIX), all queries are strictly parameterized and
scoped by `tenant_id` so one user can never read or mutate another tenant's rows.
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import math
import os
import queue
import re
import secrets
import sqlite3
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterator

from ..redact import redact_secrets
from .embeddings import semantic_hash_embed
from .fast_json import dumps as _fast_dumps, loads as _fast_loads

_TOKEN_RE = re.compile(r"[a-z0-9]{2,}")
VECTOR_DIM = 128

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS sessions (
    session_id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    model TEXT NOT NULL DEFAULT '',
    context_tokens INTEGER NOT NULL DEFAULT 0,
    cost_usd REAL NOT NULL DEFAULT 0.0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sessions_tenant ON sessions(tenant_id, updated_at DESC);

CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL REFERENCES sessions(session_id) ON DELETE CASCADE,
    tenant_id TEXT NOT NULL,
    role TEXT NOT NULL,
    content_json TEXT NOT NULL,
    tokens INTEGER NOT NULL DEFAULT 0,
    active INTEGER NOT NULL DEFAULT 1,
    compacted INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_messages_session ON messages(session_id, id ASC);

CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
    message_id UNINDEXED,
    session_id UNINDEXED,
    tenant_id UNINDEXED,
    role UNINDEXED,
    text,
    tokenize='porter unicode61'
);

CREATE TABLE IF NOT EXISTS memories (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'fact',
    text TEXT NOT NULL,
    embedding_json TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'active',
    confidence REAL NOT NULL DEFAULT 1.0,
    valid_from TEXT NOT NULL DEFAULT '',
    valid_until TEXT NOT NULL DEFAULT '',
    source_ref TEXT NOT NULL DEFAULT '',
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_memories_tenant ON memories(tenant_id, updated_at DESC);

CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(
    id UNINDEXED,
    tenant_id UNINDEXED,
    text,
    tokenize='porter unicode61'
);

CREATE TABLE IF NOT EXISTS workflows (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    title TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',
    next_wake_at TEXT NOT NULL DEFAULT '',
    repeat TEXT NOT NULL DEFAULT 'once',
    match_kind TEXT NOT NULL DEFAULT '',
    match_pattern TEXT NOT NULL DEFAULT '',
    max_usd REAL NOT NULL DEFAULT 0.0,
    spent_usd REAL NOT NULL DEFAULT 0.0,
    payload_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_workflows_wake ON workflows(status, next_wake_at);
CREATE INDEX IF NOT EXISTS idx_workflows_tenant ON workflows(tenant_id, status, updated_at DESC);

CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tenant_id TEXT NOT NULL,
    ts REAL NOT NULL,
    kind TEXT NOT NULL,
    tool TEXT NOT NULL DEFAULT '',
    verdict TEXT NOT NULL DEFAULT '',
    cost_usd REAL NOT NULL DEFAULT 0.0,
    meta_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_audit_tenant_ts ON audit_log(tenant_id, ts DESC);

CREATE TABLE IF NOT EXISTS kv_state (
    tenant_id TEXT NOT NULL,
    namespace TEXT NOT NULL,
    key TEXT NOT NULL,
    value_json TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (tenant_id, namespace, key)
);

CREATE TABLE IF NOT EXISTS events (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    source TEXT NOT NULL,
    event_type TEXT NOT NULL,
    dedup_key TEXT NOT NULL DEFAULT '',
    payload_json TEXT NOT NULL DEFAULT '{}',
    priority INTEGER NOT NULL DEFAULT 5,
    status TEXT NOT NULL DEFAULT 'pending',
    created_at TEXT NOT NULL,
    processed_at TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_events_tenant_status ON events(tenant_id, status, priority DESC, created_at ASC);
CREATE UNIQUE INDEX IF NOT EXISTS idx_events_dedup ON events(tenant_id, dedup_key) WHERE dedup_key != '';
"""


def hash_embed(text: str, dim: int = VECTOR_DIM) -> list[float]:
    """Deterministic lightweight semantic hashing vector (words + character trigrams) with L2 normalization.

    Works 100% offline with zero external dependencies and can be swapped for any external dense
    embedding function (`embedder` param on UnifiedDB) without changing the schema or RRF recall code.
    """
    vec = [0.0] * dim
    tokens = _TOKEN_RE.findall((text or "").lower())
    if not tokens:
        return vec
    features: list[str] = []
    for tok in tokens:
        features.append(f"w:{tok}")
        if len(tok) >= 4:
            for i in range(len(tok) - 2):
                features.append(f"g:{tok[i:i+3]}")
    for feat in features:
        h = hashlib.blake2b(feat.encode("utf-8"), digest_size=8).digest()
        idx = int.from_bytes(h[:4], "little") % dim
        sign = 1.0 if (h[4] & 1) == 0 else -1.0
        vec[idx] += sign
    norm = math.sqrt(sum(v * v for v in vec))
    return [round(v / norm, 5) for v in vec] if norm > 0 else vec


def cosine_sim(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    return sum(x * y for x, y in zip(a, b))


class UnifiedDB:
    """Thread-safe SQLite-WAL multi-tenant store for sessions, hybrid memory, workflows, and audit logs."""

    def __init__(
        self,
        path: Path | str,
        *,
        now: Callable[[], datetime] = datetime.now,
        embedder: Callable[[str], list[float]] | None = None,
    ):
        self._path = Path(path)
        self._now = now
        self._embed = embedder or semantic_hash_embed
        self._lock = threading.RLock()
        self._ro_lock = threading.Lock()
        self._ro_pool: queue.LifoQueue[sqlite3.Connection] = queue.LifoQueue(maxsize=32)
        self._ro_all: list[sqlite3.Connection] = []
        self._mem_cache: dict[str, list[tuple[dict[str, Any], list[float]]]] = {}
        self._write_count = 0
        self._is_memory = str(path) == ":memory:"
        if not self._is_memory:
            self._path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self._path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._conn.execute("PRAGMA busy_timeout=5000")
            self._conn.execute("PRAGMA temp_store=MEMORY")
            self._conn.execute("PRAGMA cache_size=-16384")
            if not self._is_memory:
                try:
                    self._conn.execute("PRAGMA mmap_size=268435456")
                except sqlite3.Error:
                    pass
            self._conn.executescript(SCHEMA_SQL)
            cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(messages)").fetchall()}
            if "active" not in cols:
                self._conn.execute("ALTER TABLE messages ADD COLUMN active INTEGER NOT NULL DEFAULT 1")
            if "compacted" not in cols:
                self._conn.execute("ALTER TABLE messages ADD COLUMN compacted INTEGER NOT NULL DEFAULT 0")
            mem_cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(memories)").fetchall()}
            for col_name, col_def in (
                ("status", "TEXT NOT NULL DEFAULT 'active'"),
                ("confidence", "REAL NOT NULL DEFAULT 1.0"),
                ("valid_from", "TEXT NOT NULL DEFAULT ''"),
                ("valid_until", "TEXT NOT NULL DEFAULT ''"),
                ("source_ref", "TEXT NOT NULL DEFAULT ''"),
                ("metadata_json", "TEXT NOT NULL DEFAULT '{}'"),
            ):
                if col_name not in mem_cols:
                    self._conn.execute(f"ALTER TABLE memories ADD COLUMN {col_name} {col_def}")
            self._conn.execute("CREATE INDEX IF NOT EXISTS idx_memories_tenant_status ON memories(tenant_id, status, kind, updated_at DESC)")
            self._conn.commit()
        self._chmod_sidecars()

    def _chmod_sidecars(self) -> None:
        if self._is_memory or os.name == "nt":
            return
        for suffix in ("", "-wal", "-shm"):
            p = self._path if not suffix else self._path.with_name(self._path.name + suffix)
            if p.exists():
                try:
                    os.chmod(p, 0o600)
                except OSError:
                    pass

    def _write_tx(self, fn: Callable[[], Any], *, patience_s: float = 10.0) -> Any:
        deadline = time.monotonic() + max(0.5, float(patience_s))
        attempt = 0
        while True:
            try:
                with self._lock:
                    if not self._conn.in_transaction:
                        self._conn.execute("BEGIN IMMEDIATE")
                    try:
                        res = fn()
                        self._conn.commit()
                    except BaseException:
                        try:
                            if self._conn.in_transaction:
                                self._conn.rollback()
                        except sqlite3.Error:
                            pass
                        raise
                    self._write_count += 1
                    if not self._is_memory and self._write_count % 50 == 0:
                        try:
                            self._conn.execute("PRAGMA wal_checkpoint(PASSIVE)")
                        except sqlite3.Error:
                            pass
                        self._chmod_sidecars()
                    return res
            except sqlite3.OperationalError as exc:
                low = str(exc).lower()
                if ("locked" in low or "busy" in low) and time.monotonic() < deadline:
                    attempt += 1
                    time.sleep(secrets.SystemRandom().uniform(0.015, min(0.25, 0.03 * attempt)))
                    continue
                raise

    @staticmethod
    def _plain_text(content: Any) -> str:
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            parts: list[str] = []
            for b in content:
                if not isinstance(b, dict):
                    continue
                btype = b.get("type")
                if btype == "text":
                    parts.append(str(b.get("text") or ""))
                elif btype == "tool_result":
                    c = b.get("content")
                    parts.append(c if isinstance(c, str) else UnifiedDB._plain_text(c))
            return "\n".join(p for p in parts if p)
        return str(content or "")

    def _index_message_fts(self, msg_id: int, tenant_id: str, session_id: str, role: str, content: Any) -> None:
        plain = " ".join(self._plain_text(content).split())
        if not plain or msg_id <= 0:
            return
        try:
            self._conn.execute(
                "INSERT INTO messages_fts(message_id, session_id, tenant_id, role, text) VALUES (?, ?, ?, ?, ?)",
                (str(msg_id), session_id, str(tenant_id), role, plain[:12_000]),
            )
        except sqlite3.OperationalError:
            pass

    def _stamp(self) -> str:
        return self._now().replace(microsecond=0).isoformat()

    @contextmanager
    def _read_conn(self) -> Iterator[sqlite3.Connection]:
        if self._is_memory or not self._path.exists():
            with self._lock:
                yield self._conn
            return
        conn: sqlite3.Connection | None = None
        from_pool = False
        try:
            conn = self._ro_pool.get_nowait()
            from_pool = True
        except queue.Empty:
            with self._ro_lock:
                if len(self._ro_all) < 32:
                    try:
                        conn = sqlite3.connect(
                            self._path.resolve().as_uri() + "?mode=ro",
                            uri=True,
                            check_same_thread=False,
                        )
                        conn.row_factory = sqlite3.Row
                        conn.execute("PRAGMA busy_timeout=3000")
                        conn.execute("PRAGMA temp_store=MEMORY")
                        conn.execute("PRAGMA cache_size=-8192")
                        try:
                            conn.execute("PRAGMA mmap_size=268435456")
                        except sqlite3.Error:
                            pass
                        self._ro_all.append(conn)
                        from_pool = True
                    except sqlite3.Error:
                        conn = None
        if conn is not None and from_pool:
            try:
                yield conn
            finally:
                try:
                    self._ro_pool.put_nowait(conn)
                except queue.Full:
                    pass
            return
        with self._lock:
            yield self._conn

    def close(self) -> None:
        with self._ro_lock:
            while not self._ro_pool.empty():
                try:
                    self._ro_pool.get_nowait()
                except queue.Empty:
                    break
            for rc in self._ro_all:
                try:
                    rc.close()
                except sqlite3.Error:
                    pass
            self._ro_all.clear()
        with self._lock:
            self._mem_cache.clear()
            self._conn.close()

    # --- Sessions & Messages (Stateless Agent Runtime) --------------------------------------------

    def create_session(self, tenant_id: str, model: str = "", session_id: str = "") -> str:
        sid = session_id or ("sess_" + secrets.token_hex(8))
        ts = self._stamp()
        with self._lock:
            self._conn.execute(
                "INSERT OR IGNORE INTO sessions(session_id, tenant_id, model, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
                (sid, str(tenant_id), model, ts, ts),
            )
            self._conn.commit()
        return sid

    def get_session(self, tenant_id: str, session_id: str) -> dict[str, Any] | None:
        with self._read_conn() as conn:
            row = conn.execute(
                "SELECT * FROM sessions WHERE session_id = ? AND tenant_id = ?",
                (session_id, str(tenant_id)),
            ).fetchone()
            return dict(row) if row else None

    def update_session(self, tenant_id: str, session_id: str, *, context_tokens: int | None = None, cost_delta: float = 0.0) -> None:
        with self._lock:
            cur = self._conn.execute(
                "SELECT context_tokens, cost_usd FROM sessions WHERE session_id = ? AND tenant_id = ?",
                (session_id, str(tenant_id)),
            ).fetchone()
            if cur is None:
                return
            tok = int(cur["context_tokens"]) if context_tokens is None else int(context_tokens)
            cost = round(float(cur["cost_usd"]) + float(cost_delta), 6)
            self._conn.execute(
                "UPDATE sessions SET context_tokens = ?, cost_usd = ?, updated_at = ? WHERE session_id = ? AND tenant_id = ?",
                (tok, cost, self._stamp(), session_id, str(tenant_id)),
            )
            self._conn.commit()

    def append_message(self, tenant_id: str, session_id: str, role: str, content: Any, tokens: int = 0) -> int:
        self.create_session(tenant_id, session_id=session_id)
        ts = self._stamp()
        payload = _fast_dumps(content)

        def _do() -> int:
            cur = self._conn.execute(
                "INSERT INTO messages(session_id, tenant_id, role, content_json, tokens, active, compacted, created_at) "
                "VALUES (?, ?, ?, ?, ?, 1, 0, ?)",
                (session_id, str(tenant_id), role, payload, int(tokens), ts),
            )
            msg_id = int(cur.lastrowid or 0)
            self._index_message_fts(msg_id, str(tenant_id), session_id, role, content)
            self._conn.execute(
                "UPDATE sessions SET updated_at = ? WHERE session_id = ? AND tenant_id = ?",
                (ts, session_id, str(tenant_id)),
            )
            return msg_id

        return int(self._write_tx(_do))

    def load_messages(self, tenant_id: str, session_id: str, limit: int = 80) -> list[dict[str, Any]]:
        with self._read_conn() as conn:
            rows = conn.execute(
                "SELECT role, content_json FROM ("
                "  SELECT id, role, content_json FROM messages "
                "  WHERE session_id = ? AND tenant_id = ? AND active = 1 ORDER BY id DESC LIMIT ?"
                ") ORDER BY id ASC",
                (session_id, str(tenant_id), int(limit)),
            ).fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                try:
                    content = _fast_loads(r["content_json"])
                except ValueError:
                    content = str(r["content_json"])
                out.append({"role": r["role"], "content": content})
            return out

    def replace_messages(self, tenant_id: str, session_id: str, messages: list[dict[str, Any]]) -> None:
        """Put these active messages in place of currently active ones for the session, in one transaction."""
        self.create_session(tenant_id, session_id=session_id)
        ts = self._stamp()

        def _do() -> None:
            old_ids = [
                str(r["id"])
                for r in self._conn.execute(
                    "SELECT id FROM messages WHERE session_id = ? AND tenant_id = ? AND active = 1",
                    (session_id, str(tenant_id)),
                ).fetchall()
            ]
            self._conn.execute(
                "DELETE FROM messages WHERE session_id = ? AND tenant_id = ? AND active = 1",
                (session_id, str(tenant_id)),
            )
            if old_ids:
                try:
                    self._conn.executemany("DELETE FROM messages_fts WHERE message_id = ?", [(i,) for i in old_ids])
                except sqlite3.OperationalError:
                    pass
            for m in messages:
                cur = self._conn.execute(
                    "INSERT INTO messages(session_id, tenant_id, role, content_json, tokens, active, compacted, created_at) "
                    "VALUES (?, ?, ?, ?, 0, 1, 0, ?)",
                    (session_id, str(tenant_id), str(m.get("role")), json.dumps(m.get("content"), ensure_ascii=False), ts),
                )
                self._index_message_fts(int(cur.lastrowid or 0), str(tenant_id), session_id, str(m.get("role")), m.get("content"))

        self._write_tx(_do)

    def archive_and_compact(self, tenant_id: str, session_id: str, new_messages: list[dict[str, Any]]) -> int:
        """Archive currently active session rows (`active=0, compacted=1`) and store compacted rows."""
        self.create_session(tenant_id, session_id=session_id)
        ts = self._stamp()

        def _do() -> int:
            cur = self._conn.execute(
                "UPDATE messages SET active = 0, compacted = 1 "
                "WHERE session_id = ? AND tenant_id = ? AND active = 1",
                (session_id, str(tenant_id)),
            )
            archived = int(cur.rowcount or 0)
            for m in new_messages:
                ins = self._conn.execute(
                    "INSERT INTO messages(session_id, tenant_id, role, content_json, tokens, active, compacted, created_at) "
                    "VALUES (?, ?, ?, ?, 0, 1, 0, ?)",
                    (session_id, str(tenant_id), str(m.get("role")), json.dumps(m.get("content"), ensure_ascii=False), ts),
                )
                self._index_message_fts(int(ins.lastrowid or 0), str(tenant_id), session_id, str(m.get("role")), m.get("content"))
            return archived

        return int(self._write_tx(_do))

    def search_sessions(
        self,
        tenant_id: str,
        query: str,
        *,
        limit: int = 10,
        session_id: str = "",
        include_archived: bool = True,
    ) -> list[dict[str, Any]]:
        """Full-text FTS5 recall over active and compaction-archived conversation transcripts."""
        tokens = _TOKEN_RE.findall(str(query or "").lower())
        if not tokens:
            return []
        match_expr = " OR ".join(f'"{t}"' for t in tokens[:10])
        tid = str(tenant_id)
        lim = max(1, min(30, int(limit or 10)))
        clauses = ["f.tenant_id = ?", "messages_fts MATCH ?"]
        params: list[Any] = [tid, match_expr]
        if session_id:
            clauses.append("f.session_id = ?")
            params.append(session_id)
        if not include_archived:
            clauses.append("COALESCE(m.active, 1) = 1")
        params.append(lim)
        sql = (
            "SELECT f.message_id, f.session_id, f.role, COALESCE(m.compacted, 0) AS compacted, "
            "COALESCE(m.created_at, '') AS created_at, "
            "snippet(messages_fts, 4, '[', ']', '...', 24) AS snippet "
            "FROM messages_fts f LEFT JOIN messages m ON CAST(f.message_id AS INTEGER) = m.id "
            f"WHERE {' AND '.join(clauses)} "
            "ORDER BY bm25(messages_fts) LIMIT ?"
        )
        with self._read_conn() as conn:
            try:
                rows = conn.execute(sql, params).fetchall()
            except sqlite3.OperationalError:
                return []
        return [
            {
                "message_id": r["message_id"],
                "session_id": r["session_id"],
                "role": r["role"],
                "compacted": bool(r["compacted"]),
                "created_at": r["created_at"],
                "snippet": redact_secrets(str(r["snippet"] or ""))[:600],
            }
            for r in rows
        ]

    def compact_session(self, tenant_id: str, session_id: str, keep_last: int = 12, summary: str = "") -> int:
        """Trim older messages while preserving recent context and an optional compaction summary."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT id FROM messages WHERE session_id = ? AND tenant_id = ? ORDER BY id DESC",
                (session_id, str(tenant_id)),
            ).fetchall()
            if len(rows) <= keep_last:
                return 0
            drop_ids = [r["id"] for r in rows[keep_last:]]
            self._conn.executemany("DELETE FROM messages WHERE id = ?", [(i,) for i in drop_ids])
            if summary:
                # Insert compaction summary as earliest context marker
                self._conn.execute(
                    "INSERT INTO messages(session_id, tenant_id, role, content_json, tokens, created_at) VALUES (?, ?, 'user', ?, 0, ?)",
                    (session_id, str(tenant_id), json.dumps(f"[Earlier conversation summary]\n{summary}", ensure_ascii=False), self._stamp()),
                )
            self._conn.commit()
            return len(drop_ids)

    # --- Hybrid Semantic + FTS5 Memory (RRF) ------------------------------------------------------

    def save_memory(
        self,
        tenant_id: str,
        text: str,
        *,
        kind: str = "fact",
        memory_id: str = "",
        status: str = "active",
        confidence: float = 1.0,
        valid_from: str = "",
        valid_until: str = "",
        source_ref: str = "",
        metadata: dict[str, Any] | None = None,
    ) -> str:
        clean = " ".join(str(text or "").split())
        if not clean:
            raise ValueError("Memory text cannot be empty.")
        mid = memory_id or ("mem_" + secrets.token_hex(4))
        ts = self._stamp()
        vec = self._embed(clean)
        st = (status or "active").strip().lower() or "active"
        conf = max(0.0, min(1.0, float(confidence)))
        vf = str(valid_from or ts)
        vu = str(valid_until or "")
        sref = str(source_ref or "")[:120]
        mjson = json.dumps(metadata or {}, ensure_ascii=False, default=str)

        def _tx() -> None:
            self._conn.execute(
                "INSERT INTO memories(id, tenant_id, kind, text, embedding_json, status, confidence, valid_from, valid_until, source_ref, metadata_json, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET text=excluded.text, kind=excluded.kind, embedding_json=excluded.embedding_json, "
                "status=excluded.status, confidence=excluded.confidence, valid_from=excluded.valid_from, "
                "valid_until=excluded.valid_until, source_ref=excluded.source_ref, metadata_json=excluded.metadata_json, "
                "updated_at=excluded.updated_at",
                (mid, str(tenant_id), kind, clean, json.dumps(vec), st, conf, vf, vu, sref, mjson, ts, ts),
            )
            self._conn.execute("DELETE FROM memories_fts WHERE id = ? AND tenant_id = ?", (mid, str(tenant_id)))
            self._conn.execute("INSERT INTO memories_fts(id, tenant_id, text) VALUES (?, ?, ?)", (mid, str(tenant_id), clean))
            self._mem_cache.pop(str(tenant_id), None)

        self._write_tx(_tx)
        return mid

    def supersede_memory(
        self,
        tenant_id: str,
        old_id: str,
        *,
        new_text: str = "",
        kind: str = "fact",
        confidence: float = 1.0,
        source_ref: str = "",
        metadata: dict[str, Any] | None = None,
    ) -> str:
        """Mark an outdated memory node as superseded and optionally insert its replacement atomically."""
        ts = self._stamp()
        tid = str(tenant_id)
        clean = " ".join(str(new_text or "").split())
        new_id = ("mem_" + secrets.token_hex(4)) if clean else ""
        vec = self._embed(clean) if clean else []
        mjson = json.dumps(metadata or {}, ensure_ascii=False, default=str)

        def _tx() -> None:
            self._conn.execute(
                "UPDATE memories SET status = 'superseded', valid_until = ?, updated_at = ? WHERE id = ? AND tenant_id = ?",
                (ts, ts, str(old_id), tid),
            )
            if clean and new_id:
                self._conn.execute(
                    "INSERT INTO memories(id, tenant_id, kind, text, embedding_json, status, confidence, valid_from, valid_until, source_ref, metadata_json, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, 'active', ?, ?, '', ?, ?, ?, ?)",
                    (new_id, tid, kind, clean, json.dumps(vec), max(0.0, min(1.0, float(confidence))), ts, str(source_ref or "")[:120], mjson, ts, ts),
                )
                self._conn.execute("DELETE FROM memories_fts WHERE id = ? AND tenant_id = ?", (new_id, tid))
                self._conn.execute("INSERT INTO memories_fts(id, tenant_id, text) VALUES (?, ?, ?)", (new_id, tid, clean))
            self._mem_cache.pop(tid, None)

        self._write_tx(_tx)
        return new_id

    def delete_memory(self, tenant_id: str, memory_id: str) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM memories WHERE id = ? AND tenant_id = ?", (memory_id, str(tenant_id)))
            self._conn.execute("DELETE FROM memories_fts WHERE id = ? AND tenant_id = ?", (memory_id, str(tenant_id)))
            self._conn.commit()
            self._mem_cache.pop(str(tenant_id), None)
            return cur.rowcount > 0

    def search_memory(self, tenant_id: str, query: str, *, limit: int = 8) -> list[dict[str, Any]]:
        """Hybrid search fusing FTS5 BM25 lexical rank and cached vector cosine similarity via RRF."""
        return self.search_memory_filtered(tenant_id, query, status="", limit=limit)

    def search_memory_filtered(
        self,
        tenant_id: str,
        query: str,
        *,
        kinds: tuple[str, ...] | list[str] | None = None,
        status: str = "active",
        since: str = "",
        limit: int = 8,
    ) -> list[dict[str, Any]]:
        """Filtered hybrid memory recall fusing FTS5 BM25 + vector cosine similarity + metadata filters via RRF."""
        q = " ".join(str(query or "").split())
        if not q:
            return []
        tid = str(tenant_id)
        fts_tokens = _TOKEN_RE.findall(q.lower())
        fts_ranks: dict[str, int] = {}
        allowed_kinds = {str(k).strip().lower() for k in (kinds or ()) if str(k).strip()}
        want_status = str(status or "").strip().lower()
        want_since = str(since or "").strip()

        with self._read_conn() as conn:
            if fts_tokens:
                match_expr = " OR ".join(f'"{t}"' for t in fts_tokens[:12])
                try:
                    fts_rows = conn.execute(
                        "SELECT id FROM memories_fts WHERE tenant_id = ? AND memories_fts MATCH ? ORDER BY bm25(memories_fts) LIMIT 60",
                        (tid, match_expr),
                    ).fetchall()
                    fts_ranks = {r["id"]: idx + 1 for idx, r in enumerate(fts_rows)}
                except sqlite3.OperationalError:
                    fts_ranks = {}

            with self._lock:
                cached = self._mem_cache.get(tid)
            if cached is None:
                rows = conn.execute(
                    "SELECT id, kind, text, embedding_json, COALESCE(status, 'active') AS status, "
                    "COALESCE(confidence, 1.0) AS confidence, COALESCE(valid_from, '') AS valid_from, "
                    "COALESCE(valid_until, '') AS valid_until, COALESCE(source_ref, '') AS source_ref, "
                    "COALESCE(metadata_json, '{}') AS metadata_json, updated_at "
                    "FROM memories WHERE tenant_id = ?",
                    (tid,),
                ).fetchall()
                decoded: list[tuple[dict[str, Any], list[float]]] = []
                for r in rows:
                    try:
                        meta = json.loads(r["metadata_json"] or "{}")
                    except ValueError:
                        meta = {}
                    item = {
                        "id": r["id"],
                        "kind": r["kind"],
                        "text": r["text"],
                        "status": str(r["status"] or "active").lower(),
                        "confidence": float(r["confidence"] if r["confidence"] is not None else 1.0),
                        "valid_from": r["valid_from"],
                        "valid_until": r["valid_until"],
                        "source_ref": r["source_ref"],
                        "metadata": meta,
                        "updated_at": r["updated_at"],
                    }
                    try:
                        emb = json.loads(r["embedding_json"])
                    except ValueError:
                        emb = []
                    decoded.append((item, emb))
                with self._lock:
                    if len(self._mem_cache) >= 256:
                        self._mem_cache.clear()
                    self._mem_cache[tid] = decoded
                cached = decoded

        def _matches(item: dict[str, Any]) -> bool:
            if want_status and item.get("status", "active") != want_status:
                return False
            if allowed_kinds and str(item.get("kind") or "").lower() not in allowed_kinds:
                return False
            if want_since and str(item.get("updated_at") or "") < want_since:
                return False
            return True

        qvec = self._embed(q)
        scored_vec: list[tuple[float, dict[str, Any]]] = []
        by_id: dict[str, dict[str, Any]] = {}
        for item, emb in cached:
            if not _matches(item):
                continue
            by_id[item["id"]] = item
            sim = cosine_sim(qvec, emb)
            if sim > 0.05:
                scored_vec.append((sim, item))
        scored_vec.sort(key=lambda pair: pair[0], reverse=True)
        vec_ranks = {item["id"]: idx + 1 for idx, (_, item) in enumerate(scored_vec[:40])}

        rrf: dict[str, float] = {}
        for mid in (set(fts_ranks) & set(by_id)) | set(vec_ranks):
            score = 0.0
            if mid in fts_ranks:
                score += 1.0 / (60.0 + fts_ranks[mid])
            if mid in vec_ranks:
                score += 1.0 / (60.0 + vec_ranks[mid])
            rrf[mid] = score

        ranked = sorted(rrf.items(), key=lambda kv: kv[1], reverse=True)[:limit]
        return [{**by_id[mid], "score": round(sc, 5)} for mid, sc in ranked if mid in by_id]

    # --- Durable Multi-Tenant Workflows -----------------------------------------------------------

    def upsert_workflow(
        self,
        tenant_id: str,
        *,
        kind: str,
        title: str,
        workflow_id: str = "",
        status: str = "active",
        next_wake_at: str = "",
        repeat: str = "once",
        match_kind: str = "",
        match_pattern: str = "",
        max_usd: float = 0.0,
        spent_usd: float = 0.0,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        wid = workflow_id or ("wf_" + secrets.token_hex(4))
        ts = self._stamp()
        pjson = json.dumps(payload or {}, ensure_ascii=False)
        with self._lock:
            self._conn.execute(
                "INSERT INTO workflows(id, tenant_id, kind, title, status, next_wake_at, repeat, match_kind, match_pattern, max_usd, spent_usd, payload_json, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET title=excluded.title, status=excluded.status, next_wake_at=excluded.next_wake_at, "
                "repeat=excluded.repeat, match_kind=excluded.match_kind, match_pattern=excluded.match_pattern, "
                "max_usd=excluded.max_usd, spent_usd=excluded.spent_usd, payload_json=excluded.payload_json, updated_at=excluded.updated_at",
                (wid, str(tenant_id), kind, title[:200], status, next_wake_at, repeat, match_kind, match_pattern.lower(),
                 float(max_usd), float(spent_usd), pjson, ts, ts),
            )
            self._conn.commit()
        return self.get_workflow(tenant_id, wid) or {}

    def get_workflow(self, tenant_id: str, workflow_id: str) -> dict[str, Any] | None:
        with self._read_conn() as conn:
            row = conn.execute(
                "SELECT * FROM workflows WHERE id = ? AND tenant_id = ?",
                (workflow_id, str(tenant_id)),
            ).fetchone()
            return self._row_to_wf(row) if row else None

    def list_workflows(self, tenant_id: str, *, include_closed: bool = False) -> list[dict[str, Any]]:
        with self._read_conn() as conn:
            if include_closed:
                rows = conn.execute(
                    "SELECT * FROM workflows WHERE tenant_id = ? ORDER BY updated_at DESC",
                    (str(tenant_id),),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM workflows WHERE tenant_id = ? AND status NOT IN ('completed', 'cancelled') ORDER BY updated_at DESC",
                    (str(tenant_id),),
                ).fetchall()
            return [self._row_to_wf(r) for r in rows]

    def due_workflows(self, now_iso: str) -> list[dict[str, Any]]:
        with self._read_conn() as conn:
            rows = conn.execute(
                "SELECT * FROM workflows WHERE status IN ('waiting', 'scheduled') AND next_wake_at != '' AND next_wake_at <= ? ORDER BY next_wake_at ASC",
                (now_iso,),
            ).fetchall()
            return [self._row_to_wf(r) for r in rows]

    def matching_event_workflows(self, tenant_id: str, event_kind: str) -> list[dict[str, Any]]:
        with self._read_conn() as conn:
            rows = conn.execute(
                "SELECT * FROM workflows WHERE tenant_id = ? AND status IN ('waiting', 'watching') AND (match_kind = ? OR match_kind = 'any')",
                (str(tenant_id), event_kind),
            ).fetchall()
            return [self._row_to_wf(r) for r in rows]

    @staticmethod
    def _row_to_wf(row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        try:
            d["payload"] = json.loads(d.pop("payload_json") or "{}")
        except ValueError:
            d["payload"] = {}
        return d

    # --- Structured Audit & Spend Ledger ----------------------------------------------------------

    def audit(self, tenant_id: str, kind: str, *, tool: str = "", verdict: str = "", cost_usd: float = 0.0, meta: dict[str, Any] | None = None) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO audit_log(tenant_id, ts, kind, tool, verdict, cost_usd, meta_json) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (str(tenant_id), time.time(), kind, tool, verdict, float(cost_usd), json.dumps(meta or {}, ensure_ascii=False)),
            )
            self._conn.commit()

    def spent_since(self, tenant_id: str, since_ts: float) -> float:
        with self._read_conn() as conn:
            row = conn.execute(
                "SELECT COALESCE(SUM(cost_usd), 0.0) AS total FROM audit_log WHERE tenant_id = ? AND ts >= ?",
                (str(tenant_id), float(since_ts)),
            ).fetchone()
            return round(float(row["total"] or 0.0), 6) if row else 0.0

    # --- Generic Namespaced JSON Key-Value Store ------------------------------------------------

    def kv_get(self, tenant_id: str, namespace: str, key: str, default: Any = None) -> Any:
        with self._read_conn() as conn:
            row = conn.execute(
                "SELECT value_json FROM kv_state WHERE tenant_id = ? AND namespace = ? AND key = ?",
                (str(tenant_id), str(namespace), str(key)),
            ).fetchone()
        if row is None:
            return default
        try:
            return _fast_loads(row["value_json"])
        except (TypeError, ValueError):
            return default

    def kv_set(self, tenant_id: str, namespace: str, key: str, value: Any) -> None:
        raw = _fast_dumps(value, default=str)
        stamp = self._stamp()

        def _tx() -> None:
            self._conn.execute(
                "INSERT INTO kv_state(tenant_id, namespace, key, value_json, updated_at) VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(tenant_id, namespace, key) DO UPDATE SET value_json=excluded.value_json, updated_at=excluded.updated_at",
                (str(tenant_id), str(namespace), str(key), raw, stamp),
            )

        self._write_tx(_tx)

    def kv_delete(self, tenant_id: str, namespace: str, key: str) -> bool:
        def _tx() -> bool:
            cur = self._conn.execute(
                "DELETE FROM kv_state WHERE tenant_id = ? AND namespace = ? AND key = ?",
                (str(tenant_id), str(namespace), str(key)),
            )
            return int(cur.rowcount or 0) > 0

        return bool(self._write_tx(_tx))

    def kv_list(self, tenant_id: str, namespace: str) -> dict[str, Any]:
        with self._read_conn() as conn:
            rows = conn.execute(
                "SELECT key, value_json FROM kv_state WHERE tenant_id = ? AND namespace = ? ORDER BY key ASC",
                (str(tenant_id), str(namespace)),
            ).fetchall()
        out: dict[str, Any] = {}
        for row in rows:
            try:
                out[str(row["key"])] = json.loads(row["value_json"])
            except (TypeError, ValueError):
                continue
        return out

    # --- Event Bus Persistence (Push Webhooks, Proactive Signals, Consolidation) -----------------

    def publish_event(
        self,
        tenant_id: str,
        source: str,
        event_type: str,
        payload: dict[str, Any] | None = None,
        *,
        dedup_key: str = "",
        priority: int = 5,
    ) -> dict[str, Any] | None:
        eid = "evt_" + secrets.token_hex(5)
        ts = self._stamp()
        tid = str(tenant_id)
        dkey = str(dedup_key or "")[:160]
        prio = max(1, min(10, int(priority)))
        pjson = json.dumps(payload or {}, ensure_ascii=False, default=str)

        def _tx() -> bool:
            cur = self._conn.execute(
                "INSERT OR IGNORE INTO events(id, tenant_id, source, event_type, dedup_key, payload_json, priority, status, created_at, processed_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?, '')",
                (eid, tid, str(source)[:40], str(event_type)[:60], dkey, pjson, prio, ts),
            )
            return int(cur.rowcount or 0) > 0

        if not self._write_tx(_tx):
            return None
        return {
            "id": eid,
            "tenant_id": tid,
            "source": str(source)[:40],
            "event_type": str(event_type)[:60],
            "dedup_key": dkey,
            "payload": payload or {},
            "priority": prio,
            "status": "pending",
            "created_at": ts,
        }

    def poll_events(self, tenant_id: str, *, status: str = "pending", limit: int = 20) -> list[dict[str, Any]]:
        with self._read_conn() as conn:
            rows = conn.execute(
                "SELECT * FROM events WHERE tenant_id = ? AND status = ? ORDER BY priority DESC, created_at ASC LIMIT ?",
                (str(tenant_id), str(status), max(1, min(100, int(limit or 20)))),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            try:
                d["payload"] = json.loads(d.pop("payload_json") or "{}")
            except ValueError:
                d["payload"] = {}
            out.append(d)
        return out

    def ack_event(self, tenant_id: str, event_id: str, *, status: str = "done") -> bool:
        ts = self._stamp()

        def _tx() -> bool:
            cur = self._conn.execute(
                "UPDATE events SET status = ?, processed_at = ? WHERE id = ? AND tenant_id = ?",
                (str(status), ts, str(event_id), str(tenant_id)),
            )
            return int(cur.rowcount or 0) > 0

        return bool(self._write_tx(_tx))
