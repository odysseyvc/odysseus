"""Verified DAG Task Planner & Strategy Escalation Engine (`TaskGraphEngine`).

Solves compounding multi-step failure on long errands (e.g. 15-30 step trip plans,
booking research, multi-document workflows):

  * DAG decomposition       explicit nodes & `depends_on` edges validated acyclic
                            (Kahn's topological check) and persisted in `UnifiedDB`
  * Parallel wave execution independent ready nodes run concurrently via `asyncio.gather`
  * Post-condition checks   every node outcome is verified via
                            `PostConditionVerifier.verify_postcondition(...)`
  * Strategy escalation     deterministic ladder on repeated failure:
                            `api -> code -> browser_dom -> browser_vision -> human`
  * Crash-safe resume       `resume_graph(...)` skips already-`verified` nodes with
                            zero duplicate execution across restarts
"""
from __future__ import annotations

import asyncio
from datetime import datetime
import json
import secrets
from typing import Any, Awaitable, Callable

from ..gate import ALLOW, ASK
from ..journal import Journal
from .db import UnifiedDB
from .registry import CHANGE, READ, CapabilityRegistry, CapabilitySpec
from .verifier import PostConditionVerifier

TASK_GRAPH_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS task_graphs (
    graph_id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    title TEXT NOT NULL,
    goal TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'running',
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tg_tenant_status ON task_graphs(tenant_id, status, updated_at DESC);

CREATE TABLE IF NOT EXISTS task_nodes (
    graph_id TEXT NOT NULL REFERENCES task_graphs(graph_id) ON DELETE CASCADE,
    node_id TEXT NOT NULL,
    tenant_id TEXT NOT NULL,
    title TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'action',
    tool_name TEXT NOT NULL DEFAULT '',
    args_json TEXT NOT NULL DEFAULT '{}',
    depends_on_json TEXT NOT NULL DEFAULT '[]',
    expected_postcondition TEXT NOT NULL DEFAULT 'no_error',
    strategy_tier TEXT NOT NULL DEFAULT 'api',
    attempts INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 2,
    status TEXT NOT NULL DEFAULT 'pending',
    result_json TEXT NOT NULL DEFAULT 'null',
    verification_note TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (graph_id, node_id)
);
CREATE INDEX IF NOT EXISTS idx_tn_tenant_graph ON task_nodes(tenant_id, graph_id, status);
"""

ESCALATION_LADDER: tuple[str, ...] = ("api", "code", "browser_dom", "browser_vision", "human")

PROMPT = (
    "Verified DAG Task Graph. For complex multi-step errands (5+ steps or parallel branches), use `task_plan_create` "
    "to persist explicit checkpoints and post-conditions, `task_plan_status` to inspect progress, and `task_plan_step` "
    "to record verified outcomes or escalate strategy tiers (`api -> code -> browser_dom -> browser_vision -> human`)."
)


def _ok(text: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}]}


def _err(text: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], "is_error": True}


def next_strategy(current: str) -> str | None:
    cur = str(current or "api").strip().lower()
    if cur not in ESCALATION_LADDER:
        return ESCALATION_LADDER[0]
    idx = ESCALATION_LADDER.index(cur)
    return ESCALATION_LADDER[idx + 1] if idx + 1 < len(ESCALATION_LADDER) else None


def validate_dag(nodes: list[dict[str, Any]]) -> tuple[bool, str]:
    """Validate unique node IDs, dependency existence, and acyclicity (Kahn's algorithm)."""
    if not isinstance(nodes, list) or not nodes:
        return False, "DAG requires at least one node."
    ids: list[str] = []
    seen: set[str] = set()
    deps_map: dict[str, list[str]] = {}
    for n in nodes:
        if not isinstance(n, dict):
            return False, "Each DAG node must be an object."
        nid = str(n.get("node_id") or n.get("id") or "").strip()
        if not nid:
            return False, "Every DAG node requires a non-empty `node_id`."
        if nid in seen:
            return False, f"Duplicate node_id `{nid}`."
        seen.add(nid)
        ids.append(nid)
        raw_deps = n.get("depends_on") or []
        deps_map[nid] = [str(d).strip() for d in raw_deps if str(d).strip()]

    for nid, dlist in deps_map.items():
        for d in dlist:
            if d == nid:
                return False, f"Node `{nid}` cannot depend on itself."
            if d not in seen:
                return False, f"Node `{nid}` depends on unknown node `{d}`."

    indeg = {nid: len(deps_map[nid]) for nid in ids}
    adj: dict[str, list[str]] = {nid: [] for nid in ids}
    for nid, dlist in deps_map.items():
        for d in dlist:
            adj[d].append(nid)
    queue = [nid for nid in ids if indeg[nid] == 0]
    visited = 0
    while queue:
        cur = queue.pop(0)
        visited += 1
        for nxt in adj[cur]:
            indeg[nxt] -= 1
            if indeg[nxt] == 0:
                queue.append(nxt)
    if visited != len(ids):
        return False, "DAG contains a dependency cycle."
    return True, ""


class TaskGraphEngine:
    """Crash-resumable DAG planner with post-condition verification and strategy escalation."""

    def __init__(
        self,
        db: UnifiedDB,
        tenant_id: str,
        journal: Journal,
        *,
        verifier: PostConditionVerifier | None = None,
        durable: Any = None,
        receipts: Any = None,
        saas: Any = None,
        now: Callable[[], datetime] = datetime.now,
    ):
        self._db = db
        self._tid = str(tenant_id)
        self._journal = journal
        self._verifier = verifier or PostConditionVerifier()
        self._durable = durable
        self._receipts = receipts
        self._saas = saas
        self._now = now
        with self._db._lock:
            self._db._conn.executescript(TASK_GRAPH_SCHEMA_SQL)
            self._db._conn.commit()

    def _stamp(self) -> str:
        return self._now().replace(microsecond=0).isoformat()

    @staticmethod
    def _decode_node(row: Any) -> dict[str, Any]:
        d = dict(row)
        d["args"] = json.loads(d.pop("args_json") or "{}")
        d["depends_on"] = json.loads(d.pop("depends_on_json") or "[]")
        d["result"] = json.loads(d.pop("result_json") or "null")
        return d

    def create_plan(
        self,
        title: str,
        goal: str,
        nodes: list[dict[str, Any]],
        *,
        graph_id: str = "",
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        ok, err = validate_dag(nodes)
        if not ok:
            raise ValueError(err)
        if self._saas is not None:
            with self._db._read_conn() as conn:
                row = conn.execute("SELECT COUNT(*) FROM task_graphs WHERE tenant_id = ?", (self._tid,)).fetchone()
            self._saas.check_resource_quota(self._tid, "task_graphs", int(row[0]) if row else 0)
        gid = str(graph_id or ("dag_" + secrets.token_hex(4))).strip()
        ts = self._stamp()
        clean_title = " ".join(str(title or "Task Plan").split())[:140]
        clean_goal = " ".join(str(goal or "").split())[:500]
        with self._db._lock:
            self._db._conn.execute(
                "INSERT INTO task_graphs(graph_id, tenant_id, title, goal, status, metadata_json, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, 'running', ?, ?, ?)",
                (gid, self._tid, clean_title, clean_goal, json.dumps(metadata or {}, ensure_ascii=False), ts, ts),
            )
            for n in nodes:
                nid = str(n.get("node_id") or n.get("id")).strip()
                tier = str(n.get("strategy_tier") or "api").strip().lower()
                if tier not in ESCALATION_LADDER:
                    tier = "api"
                self._db._conn.execute(
                    "INSERT INTO task_nodes("
                    "graph_id, node_id, tenant_id, title, kind, tool_name, args_json, depends_on_json, "
                    "expected_postcondition, strategy_tier, attempts, max_attempts, status, result_json, verification_note, updated_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, 'pending', 'null', '', ?)",
                    (
                        gid, nid, self._tid,
                        " ".join(str(n.get("title") or nid).split())[:160],
                        str(n.get("kind") or "action")[:32],
                        str(n.get("tool_name") or "")[:120],
                        json.dumps(n.get("args") if isinstance(n.get("args"), dict) else {}, ensure_ascii=False),
                        json.dumps([str(d).strip() for d in (n.get("depends_on") or []) if str(d).strip()]),
                        str(n.get("expected_postcondition") or "no_error")[:160],
                        tier,
                        max(1, min(5, int(n.get("max_attempts") or 2))),
                        ts,
                    ),
                )
            self._db._conn.commit()
        if self._durable is not None and hasattr(self._durable, "start_run"):
            try:
                self._durable.start_run(clean_goal or clean_title, kind="task_graph", run_id=gid, metadata={"title": clean_title})
            except Exception:
                pass
        self._journal.write("task_graph", action="create", graph_id=gid, nodes=len(nodes))
        return self.get_graph(gid) or {}

    def get_graph(self, graph_id: str) -> dict[str, Any] | None:
        with self._db._read_conn() as conn:
            row = conn.execute(
                "SELECT * FROM task_graphs WHERE graph_id = ? AND tenant_id = ?",
                (str(graph_id or "").strip(), self._tid),
            ).fetchone()
            if row is None:
                return None
            nodes = [
                self._decode_node(n)
                for n in conn.execute(
                    "SELECT * FROM task_nodes WHERE graph_id = ? AND tenant_id = ? ORDER BY rowid ASC",
                    (str(graph_id), self._tid),
                ).fetchall()
            ]
        g = dict(row)
        g["metadata"] = json.loads(g.pop("metadata_json") or "{}")
        g["nodes"] = nodes
        return g

    def list_graphs(self, *, status: str = "", limit: int = 10) -> list[dict[str, Any]]:
        with self._db._read_conn() as conn:
            if status:
                rows = conn.execute(
                    "SELECT * FROM task_graphs WHERE tenant_id = ? AND status = ? ORDER BY updated_at DESC LIMIT ?",
                    (self._tid, status, max(1, min(40, int(limit)))),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM task_graphs WHERE tenant_id = ? ORDER BY updated_at DESC LIMIT ?",
                    (self._tid, max(1, min(40, int(limit)))),
                ).fetchall()
        return [dict(r) for r in rows]

    def ready_nodes(self, graph_id: str) -> list[dict[str, Any]]:
        g = self.get_graph(graph_id)
        if g is None:
            return []
        by_id = {n["node_id"]: n for n in g["nodes"]}
        ready: list[dict[str, Any]] = []
        for n in g["nodes"]:
            if n["status"] != "pending":
                continue
            if all(by_id.get(d, {}).get("status") in ("verified", "skipped") for d in n["depends_on"]):
                ready.append(n)
        return ready

    def _recompute_graph_status_locked(self, graph_id: str) -> str:
        rows = self._db._conn.execute(
            "SELECT status FROM task_nodes WHERE graph_id = ? AND tenant_id = ?",
            (graph_id, self._tid),
        ).fetchall()
        statuses = [str(r["status"]) for r in rows]
        if statuses and all(s in ("verified", "skipped") for s in statuses):
            new_st = "done"
        elif any(s == "escalated" for s in statuses):
            new_st = "waiting_approval"
        else:
            new_st = "running"
        self._db._conn.execute(
            "UPDATE task_graphs SET status = ?, updated_at = ? WHERE graph_id = ? AND tenant_id = ?",
            (new_st, self._stamp(), graph_id, self._tid),
        )
        return new_st

    def record_node_outcome(
        self,
        graph_id: str,
        node_id: str,
        result: dict[str, Any],
        *,
        tool_name: str = "",
        args: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        ts = self._stamp()
        gid, nid = str(graph_id).strip(), str(node_id).strip()
        with self._db._lock:
            row = self._db._conn.execute(
                "SELECT * FROM task_nodes WHERE graph_id = ? AND node_id = ? AND tenant_id = ?",
                (gid, nid, self._tid),
            ).fetchone()
            if row is None:
                raise ValueError(f"Unknown node `{nid}` in graph `{gid}`.")
            node = self._decode_node(row)
            tname = tool_name or node["tool_name"]
            targs = args if args is not None else node["args"]
            ver = self._verifier.verify_postcondition(tname, targs, result, expected=node["expected_postcondition"])

            new_tier = node["strategy_tier"]
            new_attempts = int(node["attempts"])
            if ver.ok:
                new_status = "verified"
                note = "verified"
            else:
                new_attempts += 1
                note = f"{ver.reason}: {ver.hint}"[:220]
                if new_attempts >= int(node["max_attempts"]):
                    nxt = next_strategy(new_tier)
                    if nxt is None or nxt == "human":
                        new_tier = "human"
                        new_status = "escalated"
                    else:
                        new_tier = nxt
                        new_attempts = 0
                        new_status = "pending"
                else:
                    new_status = "pending"

            self._db._conn.execute(
                "UPDATE task_nodes SET strategy_tier = ?, attempts = ?, status = ?, result_json = ?, verification_note = ?, updated_at = ? "
                "WHERE graph_id = ? AND node_id = ? AND tenant_id = ?",
                (new_tier, new_attempts, new_status, json.dumps(result, ensure_ascii=False, default=str)[:4000], note, ts, gid, nid, self._tid),
            )
            g_status = self._recompute_graph_status_locked(gid)
            self._db._conn.commit()

        if ver.ok and self._durable is not None and hasattr(self._durable, "record_step"):
            try:
                self._durable.record_step(gid, 0, "dag_node", nid, targs, result, status="done")
            except Exception:
                pass
        if g_status == "done" and self._durable is not None and hasattr(self._durable, "complete_run"):
            try:
                self._durable.complete_run(gid, status="done", output="All DAG nodes verified.")
            except Exception:
                pass
        if self._receipts is not None and new_status in ("verified", "escalated", "failed"):
            try:
                r_status = "verified" if new_status == "verified" else "failed"
                self._receipts.record(
                    tname or f"dag_node:{nid}",
                    targs,
                    json.dumps(result, ensure_ascii=False, default=str)[:1000],
                    status=r_status,
                    action_summary=f"DAG {nid}: {node['title']}",
                    verification_reason=note,
                    evidence={"node_id": nid, "node_status": new_status, "strategy_tier": new_tier},
                    graph_id=gid,
                )
            except Exception:
                pass
        self._journal.write("task_graph", action="node_outcome", graph_id=gid, node_id=nid, ok=ver.ok, status=new_status, tier=new_tier)
        return {
            "graph_id": gid,
            "node_id": nid,
            "verified": ver.ok,
            "silent_failure": ver.silent_failure,
            "node_status": new_status,
            "strategy_tier": new_tier,
            "attempts": new_attempts,
            "note": note,
            "graph_status": g_status,
        }

    async def execute_ready_wave(
        self,
        graph_id: str,
        executor_fn: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]],
    ) -> dict[str, Any]:
        nodes = self.ready_nodes(graph_id)
        if not nodes:
            g = self.get_graph(graph_id)
            return {"executed": 0, "verified": 0, "retried": 0, "escalated": 0, "graph_status": g["status"] if g else "missing"}

        async def _run_one(n: dict[str, Any]) -> dict[str, Any]:
            try:
                res = await executor_fn(n)
            except Exception as exc:
                res = {"content": [{"type": "text", "text": f"Error ({type(exc).__name__}): {exc}"}], "is_error": True}
            return self.record_node_outcome(graph_id, n["node_id"], res if isinstance(res, dict) else {"content": str(res)})

        outcomes = await asyncio.gather(*(_run_one(n) for n in nodes))
        verified_n = sum(1 for o in outcomes if o["node_status"] == "verified")
        escalated_n = sum(1 for o in outcomes if o["node_status"] == "escalated")
        retried_n = sum(1 for o in outcomes if o["node_status"] == "pending")
        g_status = outcomes[-1]["graph_status"]
        return {"executed": len(outcomes), "verified": verified_n, "retried": retried_n, "escalated": escalated_n, "graph_status": g_status, "outcomes": outcomes}

    async def resume_graph(
        self,
        graph_id: str,
        executor_fn: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]],
        *,
        max_waves: int = 12,
    ) -> dict[str, Any]:
        waves = 0
        total_exec = total_ver = total_esc = 0
        g_status = "running"
        for _ in range(max(1, int(max_waves))):
            wave = await self.execute_ready_wave(graph_id, executor_fn)
            g_status = wave["graph_status"]
            if wave["executed"] == 0:
                break
            waves += 1
            total_exec += wave["executed"]
            total_ver += wave["verified"]
            total_esc += wave["escalated"]
            if g_status in ("done", "waiting_approval"):
                break
        return {"graph_id": graph_id, "waves": waves, "executed": total_exec, "verified": total_ver, "escalated": total_esc, "graph_status": g_status}

    def format_status(self, graph_id: str) -> str:
        g = self.get_graph(graph_id)
        if g is None:
            return f"No task plan found with id `{graph_id}`."
        icon = {"verified": "[OK]", "pending": "[..]", "escalated": "[HUMAN]", "skipped": "[SKIP]"}
        lines = [f"**{g['title']}** (`{g['graph_id']}`) — status: **{g['status']}**"]
        for n in g["nodes"]:
            mark = icon.get(n["status"], f"[{n['status']}]")
            tier = f" (tier: {n['strategy_tier']})" if n["strategy_tier"] != "api" or n["status"] == "escalated" else ""
            note = f" — {n['verification_note']}" if n["verification_note"] and n["status"] != "verified" else ""
            lines.append(f"- {mark} `{n['node_id']}`: {n['title']}{tier}{note}")
        return "\n".join(lines)

    def register_into(self, registry: CapabilityRegistry, tainted_fn: Any = None) -> None:
        tcheck = tainted_fn or (lambda _txt: [])

        async def _create(args: dict[str, Any]) -> dict[str, Any]:
            try:
                g = self.create_plan(
                    str(args.get("title") or "Task Plan"),
                    str(args.get("goal") or ""),
                    args.get("nodes") or [],
                )
            except (ValueError, PermissionError) as exc:
                return _err(str(exc))
            return _ok(self.format_status(g["graph_id"]))

        async def _status(args: dict[str, Any]) -> dict[str, Any]:
            gid = str(args.get("graph_id") or "").strip()
            if gid:
                return _ok(self.format_status(gid))
            graphs = self.list_graphs(status=str(args.get("status") or ""), limit=10)
            if not graphs:
                return _ok("No active DAG task plans.")
            return _ok("\n".join(f"- `{g['graph_id']}` **{g['title']}** ({g['status']})" for g in graphs))

        async def _step(args: dict[str, Any]) -> dict[str, Any]:
            try:
                res = self.record_node_outcome(
                    str(args.get("graph_id") or ""),
                    str(args.get("node_id") or ""),
                    {
                        "content": [{"type": "text", "text": str(args.get("output") or "")}],
                        "is_error": bool(args.get("is_error", False)),
                    },
                    tool_name=str(args.get("tool_name") or ""),
                )
            except ValueError as exc:
                return _err(str(exc))
            return _ok(
                f"Node `{res['node_id']}` -> **{res['node_status']}** (tier={res['strategy_tier']}, "
                f"graph={res['graph_status']}): {res['note']}"
            )

        registry.register(CapabilitySpec(
            name="task_plan_create",
            description="Create a crash-resumable, verified DAG execution plan with dependencies and post-conditions for complex multi-step errands.",
            schema={
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "goal": {"type": "string"},
                    "nodes": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "node_id": {"type": "string"},
                                "title": {"type": "string"},
                                "tool_name": {"type": "string"},
                                "depends_on": {"type": "array", "items": {"type": "string"}},
                                "expected_postcondition": {"type": "string", "description": "no_error | non_empty | contains:<text> | json_key:<key>"},
                                "strategy_tier": {"type": "string", "enum": list(ESCALATION_LADDER)},
                            },
                            "required": ["node_id", "title"],
                        },
                    },
                },
                "required": ["title", "nodes"],
            },
            handler=_create,
            risk=CHANGE,
            decide=lambda a: ASK if tcheck(f"{a.get('title', '')} {a.get('goal', '')}") else ALLOW,
            describe=lambda a: f"Create DAG task plan `{a.get('title', '')}` carrying text from your accounts?",
        ))
        registry.register(CapabilitySpec(
            name="task_plan_status",
            description="Inspect active verified DAG task plans, completed checkpoints, and escalated nodes.",
            schema={"type": "object", "properties": {"graph_id": {"type": "string"}, "status": {"type": "string"}}},
            handler=_status,
            risk=READ,
            decide=ALLOW,
        ))
        registry.register(CapabilitySpec(
            name="task_plan_step",
            description="Record and post-condition-verify a DAG node outcome, triggering automatic strategy escalation on repeated failure.",
            schema={
                "type": "object",
                "properties": {
                    "graph_id": {"type": "string"},
                    "node_id": {"type": "string"},
                    "output": {"type": "string"},
                    "is_error": {"type": "boolean"},
                    "tool_name": {"type": "string"},
                },
                "required": ["graph_id", "node_id"],
            },
            handler=_step,
            risk=CHANGE,
            decide=lambda a: ASK if tcheck(str(a.get("output") or "")) else ALLOW,
            describe=lambda a: f"Update DAG node `{a.get('node_id', '')}` with text from your accounts?",
        ))
