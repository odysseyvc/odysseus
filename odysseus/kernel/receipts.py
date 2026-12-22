"""Verifiable Proof-of-Execution Receipts (`ExecutionReceiptLedger`).

Provides a tamper-evident, HMAC-signed, hash-chained audit ledger for every
state-changing or gated tool execution, DAG task-graph node completion, and
Action Bundle step:

  * Hash chaining        every receipt links `prev_hash` -> `receipt_hash`
                         (`"GENESIS"` for `seq == 1`), computed over canonical JSON
  * HMAC attestation     each `(receipt_id, receipt_hash)` pair is signed with a
                         per-instance 256-bit key (`<data_dir>/.receipts.key`, `0o600`)
  * Secret redaction     `redact_secrets(...)` scrubs summaries, verification
                         reasons, and evidence BEFORE hashing or persisting
  * Chain verification   `verify_receipt(...)` & `verify_chain(...)` detect any
                         post-hoc mutation, broken link, or forged signature
  * Exportable bundle    `export_proof_bundle(...)` yields a portable audit snapshot
"""
from __future__ import annotations

import asyncio
from datetime import datetime
import hashlib
import hmac
import inspect
import json
import os
from pathlib import Path
import secrets
from typing import Any, Callable

from ..gate import ALLOW
from ..journal import Journal
from ..redact import redact_secrets
from ..storage import atomic_write_bytes
from .db import UnifiedDB
from .registry import READ, CapabilityRegistry, CapabilitySpec

RECEIPTS_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS execution_receipts (
    receipt_id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    prev_hash TEXT NOT NULL,
    receipt_hash TEXT NOT NULL,
    signature TEXT NOT NULL,
    run_id TEXT NOT NULL DEFAULT '',
    graph_id TEXT NOT NULL DEFAULT '',
    tool_name TEXT NOT NULL,
    action_summary TEXT NOT NULL,
    args_sha256 TEXT NOT NULL,
    result_sha256 TEXT NOT NULL,
    status TEXT NOT NULL,
    verification_reason TEXT NOT NULL DEFAULT '',
    evidence_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    UNIQUE(tenant_id, seq)
);
CREATE INDEX IF NOT EXISTS idx_rcpt_tenant_seq ON execution_receipts(tenant_id, seq DESC);
"""

PROMPT = (
    "Verifiable Proof-of-Execution Receipts. Every mutating action, Action Bundle step, and verified DAG node is "
    "recorded in a tamper-evident HMAC-signed hash chain. Call `execution_receipts_list` to show proof of what ran "
    "or `execution_receipt_verify` to audit chain integrity before asserting high-stakes completion."
)


def _ok(text: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}]}


def _err(text: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], "is_error": True}


def _sha256_text(text: str) -> str:
    return hashlib.sha256(str(text).encode("utf-8")).hexdigest()


def _canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)


def _compute_payload_hash(payload: dict[str, Any]) -> str:
    return _sha256_text(_canonical_json(payload))


def _row_to_receipt(row: Any) -> dict[str, Any]:
    try:
        evidence = json.loads(row["evidence_json"] or "{}")
    except (ValueError, TypeError):
        evidence = {}
    return {
        "receipt_id": row["receipt_id"],
        "tenant_id": row["tenant_id"],
        "seq": int(row["seq"]),
        "prev_hash": row["prev_hash"],
        "receipt_hash": row["receipt_hash"],
        "signature": row["signature"],
        "run_id": row["run_id"],
        "graph_id": row["graph_id"],
        "tool_name": row["tool_name"],
        "action_summary": row["action_summary"],
        "args_sha256": row["args_sha256"],
        "result_sha256": row["result_sha256"],
        "status": row["status"],
        "verification_reason": row["verification_reason"],
        "evidence": evidence,
        "evidence_json": row["evidence_json"],
        "created_at": row["created_at"],
    }


def _canonical_payload_from_fields(
    *,
    tenant_id: str,
    seq: int,
    prev_hash: str,
    run_id: str,
    graph_id: str,
    tool_name: str,
    action_summary: str,
    args_sha256: str,
    result_sha256: str,
    status: str,
    verification_reason: str,
    evidence_json: str,
    created_at: str,
) -> dict[str, Any]:
    return {
        "tenant_id": tenant_id,
        "seq": int(seq),
        "prev_hash": prev_hash,
        "run_id": run_id,
        "graph_id": graph_id,
        "tool_name": tool_name,
        "action_summary": action_summary,
        "args_sha256": args_sha256,
        "result_sha256": result_sha256,
        "status": status,
        "verification_reason": verification_reason,
        "evidence_json": evidence_json,
        "created_at": created_at,
    }


def format_receipt_line(receipt: dict[str, Any]) -> str:
    """Concise human-readable proof badge for UI or chat summaries."""
    status = str(receipt.get("status") or "verified").capitalize()
    tool = str(receipt.get("tool_name") or "action")
    seq = int(receipt.get("seq") or 0)
    digest = str(receipt.get("receipt_hash") or "")[:8]
    return f"{status} · {tool} · #{seq} · sha256:{digest}"


class ExecutionReceiptLedger:
    """Tamper-evident HMAC-signed, hash-chained proof-of-execution receipt ledger."""

    def __init__(
        self,
        db: UnifiedDB,
        tenant_id: str,
        journal: Journal,
        *,
        key_file: Path | None = None,
        on_receipt: Callable[[dict[str, Any]], Any] | None = None,
        now: Callable[[], datetime] = datetime.now,
    ):
        self._db = db
        self._tid = str(tenant_id)
        self._journal = journal
        self._key_file = Path(key_file) if key_file is not None else None
        self._on_receipt = on_receipt
        self._now = now
        self._key = self._load_or_create_key()
        with self._db._lock:
            self._db._conn.executescript(RECEIPTS_SCHEMA_SQL)
            self._db._conn.commit()

    def _load_or_create_key(self) -> bytes:
        if self._key_file is None:
            return secrets.token_bytes(32)
        if self._key_file.exists():
            raw = self._key_file.read_bytes()
            if len(raw) >= 32:
                return raw[:32]
        key = secrets.token_bytes(32)
        atomic_write_bytes(self._key_file, key)
        try:
            os.chmod(self._key_file, 0o600)
        except OSError:
            pass
        return key

    def _stamp(self) -> str:
        return self._now().replace(microsecond=0).isoformat()

    def _sign(self, receipt_id: str, receipt_hash: str) -> str:
        msg = f"{receipt_id}:{receipt_hash}".encode("utf-8")
        return hmac.new(self._key, msg, hashlib.sha256).hexdigest()

    def record(
        self,
        tool_name: str,
        args: Any,
        result_text: str,
        *,
        status: str = "verified",
        action_summary: str = "",
        verification_reason: str = "",
        evidence: dict[str, Any] | None = None,
        run_id: str = "",
        graph_id: str = "",
    ) -> dict[str, Any]:
        """Append a redacted, hash-chained, HMAC-signed receipt to the ledger."""
        clean_tool = str(tool_name or "unknown").rsplit("__", 1)[-1][:80]
        clean_status = str(status or "verified").strip().lower()[:32] or "verified"
        clean_run = str(run_id or "")[:80]
        clean_graph = str(graph_id or "")[:80]

        safe_summary = redact_secrets(" ".join(str(action_summary or clean_tool).split()))[:280]
        safe_reason = redact_secrets(" ".join(str(verification_reason or "").split()))[:240]
        raw_ev_json = _canonical_json(evidence if isinstance(evidence, dict) else {})
        safe_ev_json = redact_secrets(raw_ev_json)[:4000]
        try:
            safe_ev_obj = json.loads(safe_ev_json)
            if not isinstance(safe_ev_obj, dict):
                safe_ev_obj = {"value": safe_ev_obj}
        except ValueError:
            safe_ev_obj = {"raw": safe_ev_json}
            safe_ev_json = _canonical_json(safe_ev_obj)

        safe_args_str = redact_secrets(_canonical_json(args if args is not None else {}))
        safe_res_str = redact_secrets(str(result_text or ""))
        args_sha = _sha256_text(safe_args_str)
        res_sha = _sha256_text(safe_res_str)
        created_at = self._stamp()
        receipt_id = "rcpt_" + secrets.token_hex(8)

        with self._db._lock:
            last = self._db._conn.execute(
                "SELECT seq, receipt_hash FROM execution_receipts WHERE tenant_id = ? ORDER BY seq DESC LIMIT 1",
                (self._tid,),
            ).fetchone()
            seq = (int(last["seq"]) + 1) if last is not None else 1
            prev_hash = str(last["receipt_hash"]) if last is not None else "GENESIS"

            payload = _canonical_payload_from_fields(
                tenant_id=self._tid,
                seq=seq,
                prev_hash=prev_hash,
                run_id=clean_run,
                graph_id=clean_graph,
                tool_name=clean_tool,
                action_summary=safe_summary,
                args_sha256=args_sha,
                result_sha256=res_sha,
                status=clean_status,
                verification_reason=safe_reason,
                evidence_json=safe_ev_json,
                created_at=created_at,
            )
            receipt_hash = _compute_payload_hash(payload)
            signature = self._sign(receipt_id, receipt_hash)

            self._db._conn.execute(
                """
                INSERT INTO execution_receipts (
                    receipt_id, tenant_id, seq, prev_hash, receipt_hash, signature,
                    run_id, graph_id, tool_name, action_summary, args_sha256,
                    result_sha256, status, verification_reason, evidence_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    receipt_id, self._tid, seq, prev_hash, receipt_hash, signature,
                    clean_run, clean_graph, clean_tool, safe_summary, args_sha,
                    res_sha, clean_status, safe_reason, safe_ev_json, created_at,
                ),
            )
            self._db._conn.commit()

        receipt = {
            "receipt_id": receipt_id,
            "tenant_id": self._tid,
            "seq": seq,
            "prev_hash": prev_hash,
            "receipt_hash": receipt_hash,
            "signature": signature,
            "run_id": clean_run,
            "graph_id": clean_graph,
            "tool_name": clean_tool,
            "action_summary": safe_summary,
            "args_sha256": args_sha,
            "result_sha256": res_sha,
            "status": clean_status,
            "verification_reason": safe_reason,
            "evidence": safe_ev_obj,
            "evidence_json": safe_ev_json,
            "created_at": created_at,
        }
        self._journal.write("execution_receipt", receipt_id=receipt_id, tool=clean_tool, status=clean_status, seq=seq)
        if self._on_receipt is not None:
            try:
                res = self._on_receipt(receipt)
                if inspect.isawaitable(res):
                    try:
                        loop = asyncio.get_running_loop()
                        loop.create_task(res)
                    except RuntimeError:
                        pass
            except Exception:
                pass
        return receipt

    def _verify_row(self, row: Any, expected_prev_hash: str) -> dict[str, Any]:
        payload = _canonical_payload_from_fields(
            tenant_id=str(row["tenant_id"]),
            seq=int(row["seq"]),
            prev_hash=str(row["prev_hash"]),
            run_id=str(row["run_id"]),
            graph_id=str(row["graph_id"]),
            tool_name=str(row["tool_name"]),
            action_summary=str(row["action_summary"]),
            args_sha256=str(row["args_sha256"]),
            result_sha256=str(row["result_sha256"]),
            status=str(row["status"]),
            verification_reason=str(row["verification_reason"]),
            evidence_json=str(row["evidence_json"]),
            created_at=str(row["created_at"]),
        )
        recomputed = _compute_payload_hash(payload)
        hash_valid = hmac.compare_digest(recomputed, str(row["receipt_hash"]))
        expected_sig = self._sign(str(row["receipt_id"]), str(row["receipt_hash"]))
        signature_valid = hmac.compare_digest(expected_sig, str(row["signature"]))
        chain_valid = hmac.compare_digest(expected_prev_hash, str(row["prev_hash"]))

        ok = hash_valid and signature_valid and chain_valid
        if ok:
            reason = "ok"
        elif not hash_valid:
            reason = "payload_hash_mismatch"
        elif not signature_valid:
            reason = "signature_invalid"
        else:
            reason = "prev_hash_chain_broken"

        return {
            "ok": ok,
            "receipt_id": str(row["receipt_id"]),
            "seq": int(row["seq"]),
            "hash_valid": hash_valid,
            "signature_valid": signature_valid,
            "chain_valid": chain_valid,
            "reason": reason,
        }

    def verify_receipt(self, receipt_id: str) -> dict[str, Any]:
        rid = str(receipt_id or "").strip()
        if not rid:
            return {"ok": False, "receipt_id": rid, "seq": 0, "hash_valid": False, "signature_valid": False, "chain_valid": False, "reason": "missing_receipt_id"}
        with self._db._lock:
            row = self._db._conn.execute(
                "SELECT * FROM execution_receipts WHERE tenant_id = ? AND receipt_id = ?",
                (self._tid, rid),
            ).fetchone()
            if row is None:
                return {"ok": False, "receipt_id": rid, "seq": 0, "hash_valid": False, "signature_valid": False, "chain_valid": False, "reason": "not_found"}
            seq = int(row["seq"])
            if seq == 1:
                expected_prev = "GENESIS"
            else:
                prev = self._db._conn.execute(
                    "SELECT receipt_hash FROM execution_receipts WHERE tenant_id = ? AND seq = ?",
                    (self._tid, seq - 1),
                ).fetchone()
                expected_prev = str(prev["receipt_hash"]) if prev is not None else "__MISSING_PREDECESSOR__"
        return self._verify_row(row, expected_prev)

    def verify_chain(self, limit: int = 200) -> dict[str, Any]:
        lim = max(1, min(int(limit or 200), 5000))
        with self._db._lock:
            rows = self._db._conn.execute(
                """
                SELECT * FROM (
                    SELECT * FROM execution_receipts WHERE tenant_id = ? ORDER BY seq DESC LIMIT ?
                ) sub ORDER BY seq ASC
                """,
                (self._tid, lim),
            ).fetchall()
            if not rows:
                return {"ok": True, "checked": 0, "head_hash": "GENESIS", "broken_at": None, "reason": "empty"}
            first_seq = int(rows[0]["seq"])
            if first_seq == 1:
                expected_prev = "GENESIS"
            else:
                pred = self._db._conn.execute(
                    "SELECT receipt_hash FROM execution_receipts WHERE tenant_id = ? AND seq = ?",
                    (self._tid, first_seq - 1),
                ).fetchone()
                expected_prev = str(pred["receipt_hash"]) if pred is not None else "__MISSING_PREDECESSOR__"

        expected_seq = first_seq
        head_hash = expected_prev
        for row in rows:
            cur_seq = int(row["seq"])
            if cur_seq != expected_seq:
                return {
                    "ok": False,
                    "checked": cur_seq - first_seq,
                    "head_hash": head_hash,
                    "broken_at": str(row["receipt_id"]),
                    "reason": "sequence_gap",
                }
            res = self._verify_row(row, expected_prev)
            if not res["ok"]:
                return {
                    "ok": False,
                    "checked": (cur_seq - first_seq) + 1,
                    "head_hash": head_hash,
                    "broken_at": res["receipt_id"],
                    "reason": res["reason"],
                }
            expected_prev = str(row["receipt_hash"])
            head_hash = expected_prev
            expected_seq += 1

        return {"ok": True, "checked": len(rows), "head_hash": head_hash, "broken_at": None, "reason": "ok"}

    def list_receipts(self, limit: int = 20, *, tool_name: str = "", status: str = "") -> list[dict[str, Any]]:
        lim = max(1, min(int(limit or 20), 200))
        clauses = ["tenant_id = ?"]
        params: list[Any] = [self._tid]
        if tool_name:
            clauses.append("tool_name = ?")
            params.append(str(tool_name).strip())
        if status:
            clauses.append("status = ?")
            params.append(str(status).strip().lower())
        params.append(lim)
        with self._db._lock:
            rows = self._db._conn.execute(
                f"SELECT * FROM execution_receipts WHERE {' AND '.join(clauses)} ORDER BY seq DESC LIMIT ?",
                params,
            ).fetchall()
        return [_row_to_receipt(r) for r in rows]

    def export_proof_bundle(self, limit: int = 50) -> dict[str, Any]:
        lim = max(1, min(int(limit or 50), 500))
        receipts = self.list_receipts(limit=lim)
        chain = self.verify_chain(limit=max(lim, 200))
        return {
            "tenant_id": self._tid,
            "exported_at": self._stamp(),
            "chain_verification": chain,
            "receipts": receipts,
        }

    def format_receipt_line(self, receipt: dict[str, Any]) -> str:
        return format_receipt_line(receipt)

    def register_into(self, reg: CapabilityRegistry) -> None:
        async def _list(args: dict[str, Any]) -> dict[str, Any]:
            lim = int(args.get("limit") or 15)
            tool = str(args.get("tool_name") or "").strip()
            status = str(args.get("status") or "").strip()
            items = self.list_receipts(limit=lim, tool_name=tool, status=status)
            chain = self.verify_chain(limit=200)
            payload = {
                "chain_ok": chain["ok"],
                "checked": chain["checked"],
                "head_hash": chain["head_hash"][:16],
                "receipts": [
                    {
                        "badge": format_receipt_line(r),
                        "receipt_id": r["receipt_id"],
                        "seq": r["seq"],
                        "tool_name": r["tool_name"],
                        "status": r["status"],
                        "summary": r["action_summary"],
                        "created_at": r["created_at"],
                        "receipt_hash": r["receipt_hash"][:16],
                    }
                    for r in items
                ],
            }
            return _ok(json.dumps(payload, ensure_ascii=False, indent=2))

        async def _verify(args: dict[str, Any]) -> dict[str, Any]:
            rid = str(args.get("receipt_id") or "all").strip()
            if not rid or rid.lower() == "all":
                res = self.verify_chain(limit=int(args.get("limit") or 500))
            else:
                res = self.verify_receipt(rid)
            return _ok(json.dumps(res, ensure_ascii=False, indent=2))

        reg.register(CapabilitySpec(
            name="execution_receipts_list",
            description="List recent tamper-evident Proof-of-Execution receipts and hash-chain integrity status.",
            schema={
                "type": "object",
                "properties": {
                    "limit": {"type": "integer", "description": "Maximum receipts to return (default 15)."},
                    "tool_name": {"type": "string", "description": "Optional tool name filter."},
                    "status": {"type": "string", "description": "Optional status filter (verified, failed, denied, rolled_back)."},
                },
            },
            handler=_list,
            risk=READ,
            decide=ALLOW,
        ))
        reg.register(CapabilitySpec(
            name="execution_receipt_verify",
            description="Cryptographically verify one execution receipt or the entire hash-chained receipt ledger ('all').",
            schema={
                "type": "object",
                "properties": {
                    "receipt_id": {"type": "string", "description": "Receipt ID to verify, or 'all' for full chain audit (default 'all')."},
                    "limit": {"type": "integer", "description": "Max tail receipts to verify when receipt_id='all' (default 500)."},
                },
            },
            handler=_verify,
            risk=READ,
            decide=ALLOW,
        ))
