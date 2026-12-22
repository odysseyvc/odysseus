"""Managed Multi-Tenant SaaS Control Plane (Dual-Mode Cloud + Sovereign BYOK Self-Host).

Enables a single Odysseus v2 deployment to operate in two modes via `ODYSSEUS_MODE`:
  * `selfhost` (default): 100% sovereign BYOK, zero billing gates.
  * `managed`:            30-second consumer signup on pooled provider keys with atomic
                          per-tenant credit metering, sliding-window rate limits, verified
                          Stripe Checkout webhooks, and optional per-user BYOK opt-in.

Security invariants:
  * Per-tenant access tokens are stored strictly as SHA-256 hashes (never plaintext in DB).
  * Stripe webhooks verify HMAC-SHA256 `Stripe-Signature` with +-300s timestamp tolerance
    and idempotent `event.id` deduplication so replayed webhooks NEVER double-credit.
  * Pooled provider keys are resolved internally and never emitted in API responses or logs.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import time
from datetime import datetime
from typing import Any, Callable

from ..journal import Journal
from .db import UnifiedDB

SAAS_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS saas_tenants (
    tenant_id TEXT PRIMARY KEY,
    email TEXT UNIQUE NOT NULL,
    display_name TEXT NOT NULL DEFAULT '',
    plan TEXT NOT NULL DEFAULT 'free',
    token_hash TEXT UNIQUE NOT NULL,
    credit_usd REAL NOT NULL DEFAULT 2.0,
    spent_total_usd REAL NOT NULL DEFAULT 0.0,
    byok_anthropic_key TEXT NOT NULL DEFAULT '',
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS saas_ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tenant_id TEXT NOT NULL,
    delta_usd REAL NOT NULL,
    balance_after REAL NOT NULL,
    reason TEXT NOT NULL,
    ref_id TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_saas_ledger_tenant ON saas_ledger(tenant_id, id DESC);

CREATE TABLE IF NOT EXISTS saas_webhook_events (
    event_id TEXT PRIMARY KEY,
    provider TEXT NOT NULL DEFAULT 'stripe',
    received_at TEXT NOT NULL
);
"""

PLANS: dict[str, dict[str, Any]] = {
    "free": {
        "name": "Starter",
        "monthly_usd": 0.0,
        "starter_credit_usd": 2.0,
        "req_per_hour": 30,
        "max_watchers": 5,
        "max_taught_demos": 5,
        "max_task_graphs": 10,
    },
    "pro": {
        "name": "Pro",
        "monthly_usd": 29.0,
        "starter_credit_usd": 25.0,
        "req_per_hour": 180,
        "max_watchers": 25,
        "max_taught_demos": 25,
        "max_task_graphs": 50,
    },
    "executive": {
        "name": "Executive",
        "monthly_usd": 99.0,
        "starter_credit_usd": 100.0,
        "req_per_hour": 600,
        "max_watchers": 100,
        "max_taught_demos": 100,
        "max_task_graphs": 200,
    },
    "byok": {
        "name": "Sovereign BYOK",
        "monthly_usd": 9.0,
        "starter_credit_usd": 0.0,
        "req_per_hour": 600,
        "max_watchers": 100,
        "max_taught_demos": 100,
        "max_task_graphs": 200,
    },
}

_RESOURCE_QUOTA_KEYS: dict[str, str] = {
    "watchers": "max_watchers",
    "web_watchers": "max_watchers",
    "max_watchers": "max_watchers",
    "taught_demos": "max_taught_demos",
    "demos": "max_taught_demos",
    "max_taught_demos": "max_taught_demos",
    "task_graphs": "max_task_graphs",
    "graphs": "max_task_graphs",
    "max_task_graphs": "max_task_graphs",
}

_ISOLATION_AUDIT_TABLES: tuple[str, ...] = (
    "life_entities",
    "life_interactions",
    "task_graphs",
    "task_nodes",
    "doc_audits",
    "execution_receipts",
    "web_watchers",
    "web_watch_snapshots",
    "taught_demonstrations",
    "shadow_drafts",
    "compiled_skill_candidates",
)

EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,120}\.[^@\s]{2,24}$")


class QuotaExceededError(PermissionError):
    """Raised when a managed tenant runs out of credits or exceeds hourly rate limits."""


def _sha256(val: str) -> str:
    return hashlib.sha256(val.encode("utf-8")).hexdigest()


def verify_stripe_signature(
    raw_body: bytes,
    sig_header: str,
    webhook_secret: str,
    *,
    now_ts: float | None = None,
    tolerance_s: int = 300,
) -> bool:
    """Verify Stripe-Signature header (`t=<ts>,v1=<hex>`) with constant-time HMAC-SHA256 & replay window."""
    if not webhook_secret or not sig_header:
        return False
    ts_val = None
    v1_sigs: list[str] = []
    for part in sig_header.split(","):
        k, _, v = part.strip().partition("=")
        if k == "t":
            try:
                ts_val = int(v)
            except ValueError:
                return False
        elif k == "v1" and v:
            v1_sigs.append(v)
    if ts_val is None or not v1_sigs:
        return False
    cur = time.time() if now_ts is None else float(now_ts)
    if abs(cur - ts_val) > tolerance_s:
        return False
    signed_payload = f"{ts_val}.".encode("ascii") + raw_body
    expected = hmac.new(webhook_secret.encode("utf-8"), signed_payload, hashlib.sha256).hexdigest()
    return any(hmac.compare_digest(expected, sig) for sig in v1_sigs)


class SaaSControlPlane:
    """Multi-tenant signup, credit metering, rate limiting, pooled key resolution, and Stripe webhook billing."""

    def __init__(
        self,
        db: UnifiedDB,
        journal: Journal,
        *,
        mode: str = "selfhost",
        pooled_keys: dict[str, str] | None = None,
        stripe_webhook_secret: str = "",
        now: Callable[[], datetime] = datetime.now,
        clock: Callable[[], float] = time.time,
    ):
        self._db = db
        self._journal = journal
        self.mode = "managed" if str(mode or "").strip().lower() == "managed" else "selfhost"
        self._pooled = {k: str(v).strip() for k, v in (pooled_keys or {}).items() if str(v).strip()}
        self._stripe_secret = str(stripe_webhook_secret or "").strip()
        self._now = now
        self._clock = clock
        self._req_windows: dict[str, list[float]] = {}
        with self._db._lock:
            self._db._conn.executescript(SAAS_SCHEMA_SQL)
            self._db._conn.commit()

    def _stamp(self) -> str:
        return self._now().replace(microsecond=0).isoformat()

    # --- 30-Second Tenant Signup & Auth ----------------------------------------------------------

    def signup(self, email: str, *, display_name: str = "", plan: str = "free") -> dict[str, Any]:
        clean_email = str(email or "").strip().lower()
        if not EMAIL_RE.match(clean_email):
            raise ValueError("Please provide a valid email address.")
        plan_key = plan if plan in PLANS else "free"
        starter_credit = float(PLANS[plan_key]["starter_credit_usd"])
        tid = "ten_" + secrets.token_hex(6)
        raw_token = "ody_" + secrets.token_urlsafe(32)
        ts = self._stamp()
        clean_name = " ".join(str(display_name or "").split())[:80]

        with self._db._lock:
            existing = self._db._conn.execute("SELECT tenant_id FROM saas_tenants WHERE email = ?", (clean_email,)).fetchone()
            if existing is not None:
                raise ValueError("An account with that email already exists.")
            self._db._conn.execute(
                "INSERT INTO saas_tenants(tenant_id, email, display_name, plan, token_hash, credit_usd, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (tid, clean_email, clean_name, plan_key, _sha256(raw_token), starter_credit, ts, ts),
            )
            if starter_credit > 0:
                self._db._conn.execute(
                    "INSERT INTO saas_ledger(tenant_id, delta_usd, balance_after, reason, ref_id, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                    (tid, starter_credit, starter_credit, f"starter_credit:{plan_key}", "signup", ts),
                )
            self._db._conn.commit()
        self._journal.write("saas", action="signup", tenant=tid, plan=plan_key)
        return {
            "tenant_id": tid,
            "email": clean_email,
            "display_name": clean_name,
            "plan": plan_key,
            "credit_usd": starter_credit,
            "access_token": raw_token,   # returned once on signup; only SHA-256 hash stored
        }

    def authenticate_token(self, raw_token: str) -> dict[str, Any] | None:
        tok = str(raw_token or "").strip()
        if not tok:
            return None
        th = _sha256(tok)
        with self._db._lock:
            row = self._db._conn.execute(
                "SELECT tenant_id, email, display_name, plan, credit_usd, spent_total_usd, active, created_at "
                "FROM saas_tenants WHERE token_hash = ? AND active = 1",
                (th,),
            ).fetchone()
        return dict(row) if row else None

    def get_tenant(self, tenant_id: str) -> dict[str, Any] | None:
        with self._db._lock:
            row = self._db._conn.execute(
                "SELECT tenant_id, email, display_name, plan, credit_usd, spent_total_usd, "
                "(byok_anthropic_key != '') AS has_byok, active, created_at, updated_at "
                "FROM saas_tenants WHERE tenant_id = ?",
                (str(tenant_id),),
            ).fetchone()
        if not row:
            return None
        d = dict(row)
        d["has_byok"] = bool(d["has_byok"])
        d["plan_meta"] = PLANS.get(d["plan"], PLANS["free"])
        return d

    def set_byok_key(self, tenant_id: str, anthropic_api_key: str) -> dict[str, Any]:
        key = str(anthropic_api_key or "").strip()
        with self._db._lock:
            cur = self._db._conn.execute(
                "UPDATE saas_tenants SET byok_anthropic_key = ?, plan = CASE WHEN ? != '' THEN 'byok' ELSE plan END, updated_at = ? "
                "WHERE tenant_id = ?",
                (key, key, self._stamp(), str(tenant_id)),
            )
            self._db._conn.commit()
            if cur.rowcount == 0:
                raise KeyError("Unknown tenant.")
        self._journal.write("saas", action="set_byok", tenant=str(tenant_id), enabled=bool(key))
        return self.get_tenant(tenant_id) or {}

    def check_resource_quota(self, tenant_id: str, resource: str, current_count: int) -> dict[str, Any]:
        """Enforce per-plan resource caps (watchers, taught_demos, task_graphs) in managed mode."""
        raw_res = str(resource or "").strip().lower()
        quota_key = _RESOURCE_QUOTA_KEYS.get(raw_res)
        if not quota_key:
            raise ValueError(f"Unknown quota resource: {resource!r}")
        cur = max(0, int(current_count))
        if self.mode != "managed":
            return {
                "allowed": True,
                "mode": "selfhost",
                "resource": raw_res,
                "quota_key": quota_key,
                "current": cur,
                "limit": None,
                "remaining": None,
            }
        tid = str(tenant_id)
        with self._db._lock:
            row = self._db._conn.execute(
                "SELECT plan, active FROM saas_tenants WHERE tenant_id = ?",
                (tid,),
            ).fetchone()
        if row is None or not row["active"]:
            raise QuotaExceededError("Account is inactive or not registered.")
        plan_key = str(row["plan"])
        plan = PLANS.get(plan_key, PLANS["free"])
        limit = int(plan[quota_key])
        if cur >= limit:
            raise QuotaExceededError(
                f"Plan limit reached for {raw_res} ({cur}/{limit} on {plan['name']} plan). Upgrade or remove existing items."
            )
        return {
            "allowed": True,
            "mode": "managed",
            "plan": plan_key,
            "resource": raw_res,
            "quota_key": quota_key,
            "current": cur,
            "limit": limit,
            "remaining": max(0, limit - cur),
        }

    def suspend_tenant(self, tenant_id: str, reason: str = "") -> dict[str, Any]:
        """Suspend a tenant immediately so auth, LLM turns, and resource quotas fail closed."""
        tid = str(tenant_id)
        clean_reason = " ".join(str(reason or "").split())[:160]
        ts = self._stamp()
        with self._db._lock:
            cur = self._db._conn.execute(
                "UPDATE saas_tenants SET active = 0, updated_at = ? WHERE tenant_id = ?",
                (ts, tid),
            )
            self._db._conn.commit()
            if cur.rowcount == 0:
                raise KeyError(f"Unknown tenant: {tid}")
        self._req_windows.pop(tid, None)
        self._journal.write("saas", action="suspend", tenant=tid, reason=clean_reason)
        info = self.get_tenant(tid) or {"tenant_id": tid, "active": 0}
        info["reason"] = clean_reason
        return info

    def reactivate_tenant(self, tenant_id: str) -> dict[str, Any]:
        """Restore a suspended tenant to active status."""
        tid = str(tenant_id)
        ts = self._stamp()
        with self._db._lock:
            cur = self._db._conn.execute(
                "UPDATE saas_tenants SET active = 1, updated_at = ? WHERE tenant_id = ?",
                (ts, tid),
            )
            self._db._conn.commit()
            if cur.rowcount == 0:
                raise KeyError(f"Unknown tenant: {tid}")
        self._journal.write("saas", action="reactivate", tenant=tid)
        return self.get_tenant(tid) or {"tenant_id": tid, "active": 1}

    def rotate_token(self, tenant_id: str) -> dict[str, Any]:
        """Issue a fresh access token, replacing only its SHA-256 hash so the old token stops working."""
        tid = str(tenant_id)
        raw_token = "ody_" + secrets.token_urlsafe(32)
        ts = self._stamp()
        with self._db._lock:
            cur = self._db._conn.execute(
                "UPDATE saas_tenants SET token_hash = ?, updated_at = ? WHERE tenant_id = ?",
                (_sha256(raw_token), ts, tid),
            )
            self._db._conn.commit()
            if cur.rowcount == 0:
                raise KeyError(f"Unknown tenant: {tid}")
        self._journal.write("saas", action="rotate_token", tenant=tid)
        return {
            "tenant_id": tid,
            "access_token": raw_token,   # returned once on rotation; only SHA-256 hash stored
            "rotated_at": ts,
        }

    def audit_isolation_snapshot(self, tenant_id: str) -> dict[str, Any]:
        """Return strictly tenant-scoped row counts and plan limits without exposing secrets or token hashes."""
        tid = str(tenant_id)
        t = self.get_tenant(tid)
        if not t:
            return {"found": False, "tenant_id": tid, "counts": {}, "total_records": 0}
        plan_meta = t.get("plan_meta") or PLANS["free"]
        counts: dict[str, int] = {}
        with self._db._lock:
            existing_tables = {
                str(r[0])
                for r in self._db._conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                ).fetchall()
            }
            for table in _ISOLATION_AUDIT_TABLES:
                if table not in existing_tables:
                    counts[table] = 0
                    continue
                row = self._db._conn.execute(
                    f"SELECT COUNT(*) FROM {table} WHERE tenant_id = ?",
                    (tid,),
                ).fetchone()
                counts[table] = int(row[0]) if row else 0
        return {
            "found": True,
            "tenant_id": tid,
            "plan": t["plan"],
            "active": bool(t["active"]),
            "has_byok": bool(t["has_byok"]),
            "limits": {
                "req_per_hour": int(plan_meta["req_per_hour"]),
                "max_watchers": int(plan_meta["max_watchers"]),
                "max_taught_demos": int(plan_meta["max_taught_demos"]),
                "max_task_graphs": int(plan_meta["max_task_graphs"]),
            },
            "counts": counts,
            "total_records": sum(counts.values()),
            "checked_at": self._stamp(),
        }

    # --- Quota Authorization, Metering & Pooled Key Resolution -----------------------------------

    def authorize_request(self, tenant_id: str) -> dict[str, Any]:
        """Pre-flight quota + rate-limit check before an LLM turn. Always allows in `selfhost` mode."""
        if self.mode != "managed":
            return {"allowed": True, "mode": "selfhost"}
        tid = str(tenant_id)
        with self._db._lock:
            row = self._db._conn.execute(
                "SELECT plan, credit_usd, byok_anthropic_key, active FROM saas_tenants WHERE tenant_id = ?",
                (tid,),
            ).fetchone()
        if row is None or not row["active"]:
            raise QuotaExceededError("Account is inactive or not registered.")

        plan = PLANS.get(str(row["plan"]), PLANS["free"])
        limit_hr = int(plan["req_per_hour"])
        now_ts = self._clock()
        hits = [t for t in self._req_windows.get(tid, []) if now_ts - t < 3600]
        if len(hits) >= limit_hr:
            raise QuotaExceededError(f"Hourly rate limit reached ({limit_hr}/hr on {plan['name']} plan).")
        hits.append(now_ts)
        self._req_windows[tid] = hits

        has_byok = bool(str(row["byok_anthropic_key"] or "").strip())
        bal = float(row["credit_usd"] or 0.0)
        if not has_byok and bal <= 0.0:
            raise QuotaExceededError("Out of Odysseus credits. Top up or add your own BYOK key to continue.")
        return {"allowed": True, "mode": "managed", "plan": row["plan"], "credit_usd": round(bal, 6), "has_byok": has_byok}

    def debit_usage(self, tenant_id: str, cost_usd: float, *, reason: str = "model_call", ref_id: str = "") -> float:
        """Atomically deduct actual token cost from a managed tenant's credit balance (no-op for selfhost/BYOK)."""
        if self.mode != "managed" or cost_usd <= 0:
            return 0.0
        tid = str(tenant_id)
        with self._db._lock:
            row = self._db._conn.execute(
                "SELECT credit_usd, spent_total_usd, byok_anthropic_key FROM saas_tenants WHERE tenant_id = ?",
                (tid,),
            ).fetchone()
            if row is None or str(row["byok_anthropic_key"] or "").strip():
                return 0.0
            new_bal = round(max(0.0, float(row["credit_usd"]) - float(cost_usd)), 6)
            new_spent = round(float(row["spent_total_usd"]) + float(cost_usd), 6)
            ts = self._stamp()
            self._db._conn.execute(
                "UPDATE saas_tenants SET credit_usd = ?, spent_total_usd = ?, updated_at = ? WHERE tenant_id = ?",
                (new_bal, new_spent, ts, tid),
            )
            self._db._conn.execute(
                "INSERT INTO saas_ledger(tenant_id, delta_usd, balance_after, reason, ref_id, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (tid, -round(float(cost_usd), 6), new_bal, reason[:80], ref_id[:80], ts),
            )
            self._db._conn.commit()
        return new_bal

    def credit_account(self, tenant_id: str, amount_usd: float, *, reason: str, ref_id: str = "", new_plan: str = "") -> float:
        amt = round(float(amount_usd), 6)
        if amt <= 0:
            raise ValueError("Credit amount must be positive.")
        tid = str(tenant_id)
        with self._db._lock:
            row = self._db._conn.execute("SELECT credit_usd, plan FROM saas_tenants WHERE tenant_id = ?", (tid,)).fetchone()
            if row is None:
                raise KeyError(f"Unknown tenant: {tid}")
            new_bal = round(float(row["credit_usd"]) + amt, 6)
            plan_val = new_plan if new_plan in PLANS else row["plan"]
            ts = self._stamp()
            self._db._conn.execute(
                "UPDATE saas_tenants SET credit_usd = ?, plan = ?, updated_at = ? WHERE tenant_id = ?",
                (new_bal, plan_val, ts, tid),
            )
            self._db._conn.execute(
                "INSERT INTO saas_ledger(tenant_id, delta_usd, balance_after, reason, ref_id, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (tid, amt, new_bal, reason[:80], ref_id[:80], ts),
            )
            self._db._conn.commit()
        self._journal.write("saas", action="credit", tenant=tid, amount_usd=amt, plan=plan_val)
        return new_bal

    def resolve_provider_key(self, tenant_id: str, provider: str = "anthropic") -> str:
        """Return tenant's BYOK key if configured, otherwise pooled host key (after quota check in managed mode)."""
        prov = str(provider or "anthropic").strip().lower()
        if self.mode == "managed":
            tid = str(tenant_id)
            with self._db._lock:
                row = self._db._conn.execute(
                    "SELECT byok_anthropic_key, credit_usd, active FROM saas_tenants WHERE tenant_id = ?",
                    (tid,),
                ).fetchone()
            if row is None or not row["active"]:
                raise QuotaExceededError("Account is inactive or not found.")
            if prov == "anthropic" and str(row["byok_anthropic_key"] or "").strip():
                return str(row["byok_anthropic_key"]).strip()
            if float(row["credit_usd"] or 0.0) <= 0.0:
                raise QuotaExceededError("Insufficient credit balance.")
        return self._pooled.get(prov, "")

    # --- Verified Idempotent Stripe Webhook Handler ----------------------------------------------

    def handle_stripe_webhook(self, raw_body: bytes, sig_header: str) -> dict[str, Any]:
        """Verify Stripe signature, deduplicate by event.id, and atomically credit/upgrade tenant."""
        if not verify_stripe_signature(raw_body, sig_header, self._stripe_secret, now_ts=self._clock()):
            raise PermissionError("Invalid Stripe webhook signature.")
        try:
            event = json.loads(raw_body.decode("utf-8"))
        except ValueError as e:
            raise ValueError("Invalid JSON payload.") from e
        ev_id = str(event.get("id") or "").strip()
        ev_type = str(event.get("type") or "").strip()
        if not ev_id:
            raise ValueError("Missing Stripe event id.")

        # Idempotency guard: replay of an already-processed Stripe event MUST NOT double-credit.
        with self._db._lock:
            seen = self._db._conn.execute("SELECT 1 FROM saas_webhook_events WHERE event_id = ?", (ev_id,)).fetchone()
            if seen is not None:
                return {"ok": True, "duplicate": True, "event_id": ev_id}
            self._db._conn.execute(
                "INSERT INTO saas_webhook_events(event_id, provider, received_at) VALUES (?, 'stripe', ?)",
                (ev_id, self._stamp()),
            )
            self._db._conn.commit()

        if ev_type in ("checkout.session.completed", "invoice.paid"):
            obj = (event.get("data") or {}).get("object") or {}
            meta = obj.get("metadata") or {}
            tid = str(meta.get("tenant_id") or obj.get("client_reference_id") or "").strip()
            plan = str(meta.get("plan") or "").strip().lower()
            cents = int(obj.get("amount_total") or obj.get("amount_paid") or 0)
            credit_usd = float(meta.get("credit_usd") or 0.0)
            if credit_usd <= 0:
                if plan in PLANS and PLANS[plan]["starter_credit_usd"] > 0:
                    credit_usd = float(PLANS[plan]["starter_credit_usd"])
                elif cents > 0:
                    credit_usd = round(cents / 100.0, 2)
            if tid and credit_usd > 0:
                bal = self.credit_account(tid, credit_usd, reason=f"stripe:{ev_type}", ref_id=ev_id, new_plan=plan)
                return {"ok": True, "event_id": ev_id, "tenant_id": tid, "credited_usd": credit_usd, "balance_usd": bal, "plan": plan or None}
        return {"ok": True, "event_id": ev_id, "ignored": ev_type}

    def billing_summary(self, tenant_id: str) -> dict[str, Any]:
        if self.mode != "managed":
            return {
                "mode": "selfhost",
                "plan": "sovereign_selfhost",
                "credit_usd": None,
                "spent_total_usd": 0.0,
                "has_byok": True,
            }
        t = self.get_tenant(tenant_id)
        if not t:
            return {"mode": "managed", "registered": False}
        with self._db._lock:
            led = self._db._conn.execute(
                "SELECT delta_usd, balance_after, reason, created_at FROM saas_ledger WHERE tenant_id = ? ORDER BY id DESC LIMIT 15",
                (str(tenant_id),),
            ).fetchall()
        return {
            "mode": "managed",
            "tenant_id": t["tenant_id"],
            "email": t["email"],
            "plan": t["plan"],
            "plan_meta": t["plan_meta"],
            "credit_usd": round(float(t["credit_usd"]), 4),
            "spent_total_usd": round(float(t["spent_total_usd"]), 4),
            "has_byok": t["has_byok"],
            "recent_ledger": [dict(r) for r in led],
        }
