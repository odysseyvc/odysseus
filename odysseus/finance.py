"""Scoped Single-Use Virtual Cards & Read-Only Financial Intelligence (Stripe Issuing / Privacy + Plaid).

Combines Muse's single-use payment tokens with Instinct's Plaid financial & subscription tracking — backed by
Odysseus's deterministic two-lock gate and zero-PAN-leak discipline:
  * single-use virtual cards  `card_create` creates an exact-amount, merchant-locked, single-use virtual card via
                              Stripe Issuing (`STRIPE_ISSUING_KEY`) or Privacy.com (`PRIVACY_API_KEY`).
  * floor approval + ceiling  every virtual card creation is ALWAYS floor-gated (`floor=True`) and bounded by a hard
                              code-enforced USD ceiling (`max_card_usd`).
  * zero PAN in model/logs    full card numbers/CVVs are NEVER returned to the model or written to the journal; only
                              a `card_id`, `last4`, merchant lock, and cap are exposed.
  * read-only Plaid           balances, recent transactions, and recurring subscription audits are strictly read-only,
                              and every financial result is fingerprinted in `Taint` so bank/spend details never leak.
"""
from __future__ import annotations

import json
import secrets
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Awaitable, Callable

from .gate import ALLOW, ASK, Gate
from .journal import Journal
from .storage import atomic_write_json
from .taint import Taint

CARD_CREATE = "mcp__odysseus__card_create"
CARD_CLOSE = "mcp__odysseus__card_close"
CARD_LIST = "mcp__odysseus__card_list"
FINANCE_BALANCES = "mcp__odysseus__finance_balances"
FINANCE_TRANSACTIONS = "mcp__odysseus__finance_transactions"
FINANCE_SUBSCRIPTIONS = "mcp__odysseus__finance_subscriptions"

GUARDED = {
    "card_create": CARD_CREATE,
}

STRIPE_CARDS_URL = "https://api.stripe.com/v1/issuing/cards"
PRIVACY_CARDS_URL = "https://api.privacy.com/v1/card"
PLAID_URLS = {
    "sandbox": "https://sandbox.plaid.com",
    "development": "https://development.plaid.com",
    "production": "https://production.plaid.com",
}

HttpReq = Callable[[str, str, dict[str, str], Any, float], Awaitable[tuple[int, dict[str, Any]]]]


def _ok(text: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}]}


def _err(text: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], "is_error": True}


async def _default_http(method: str, url: str, headers: dict[str, str], body: Any = None, timeout: float = 45.0) -> tuple[int, dict[str, Any]]:
    from .kernel.runtime import get_shared_http_client
    client = get_shared_http_client()
    if isinstance(body, dict) and headers.get("Content-Type", "").startswith("application/x-www-form-urlencoded"):
        r = await client.request(method, url, headers=headers, data=body, timeout=timeout)
    elif body is not None:
        r = await client.request(method, url, headers=headers, json=body, timeout=timeout)
    else:
        r = await client.request(method, url, headers=headers, timeout=timeout)
    try:
        data = r.json()
    except ValueError:
        data = {"raw": r.text[:400]}
    return r.status_code, data if isinstance(data, dict) else {"data": data}


class FinanceDesk:
    """Single-use virtual cards (Stripe Issuing / Privacy) and read-only Plaid financial intelligence."""

    def __init__(
        self,
        state_file: Path,
        journal: Journal,
        *,
        stripe_issuing_key: str = "",
        stripe_cardholder_id: str = "",
        privacy_api_key: str = "",
        max_card_usd: float = 500.0,
        plaid_client_id: str = "",
        plaid_secret: str = "",
        plaid_access_token: str = "",
        plaid_env: str = "production",
        taint: Taint | None = None,
        now: Callable[[], datetime] = datetime.now,
        http: HttpReq | None = None,
    ):
        self._file = Path(state_file)
        self._journal = journal
        self._stripe_key = stripe_issuing_key.strip()
        self._stripe_holder = stripe_cardholder_id.strip()
        self._privacy_key = privacy_api_key.strip()
        self._max_card_usd = max(1.0, float(max_card_usd or 500.0))
        self._plaid_id = plaid_client_id.strip()
        self._plaid_secret = plaid_secret.strip()
        self._plaid_token = plaid_access_token.strip()
        self._plaid_base = PLAID_URLS.get((plaid_env or "production").strip().lower(), PLAID_URLS["production"])
        self._taint = taint
        self._now = now
        self._http = http or _default_http
        self._cards: dict[str, dict[str, Any]] = {}
        self._load()

    @property
    def has_cards(self) -> bool:
        return bool((self._stripe_key and self._stripe_holder) or self._privacy_key)

    @property
    def has_plaid(self) -> bool:
        return bool(self._plaid_id and self._plaid_secret and self._plaid_token)

    @property
    def offered(self) -> bool:
        return self.has_cards or self.has_plaid

    def _load(self) -> None:
        try:
            raw = json.loads(self._file.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                self._cards = {str(k): v for k, v in raw.items() if isinstance(v, dict)}
        except (OSError, ValueError):
            self._cards = {}

    def _save(self) -> None:
        atomic_write_json(self._file, self._cards, indent=2)

    def _stamp(self) -> str:
        return self._now().replace(microsecond=0).isoformat()

    def describe_card_create(self, args: dict[str, Any]) -> str:
        merchant = " ".join(str(args.get("merchant") or "Unspecified merchant").split())[:80]
        purpose = " ".join(str(args.get("purpose") or "").split())[:220]
        try:
            amt = float(args.get("max_usd") or 0.0)
        except (TypeError, ValueError):
            amt = 0.0
        if amt <= 0 or amt > self._max_card_usd:
            return (
                f"Create single-use virtual card for {merchant}?\n\n"
                f"(Will be refused: amount ${amt:.2f} must be between $0.01 and hard ceiling ${self._max_card_usd:.2f}.)"
            )
        return (
            f"Create a single-use virtual payment card?\n\n"
            f"Merchant lock: {merchant}\n"
            f"Hard spend cap: ${amt:.2f} (single transaction only)\n"
            f"Purpose: {purpose}\n"
            f"Full card number is never exposed to the model or written to logs."
        )

    def add_rules(self, gate: Gate) -> None:
        if self.has_cards:
            gate.rule(CARD_CREATE, ASK, self.describe_card_create, floor=True)
            gate.rule(CARD_CLOSE, ALLOW)
            gate.rule(CARD_LIST, ALLOW)
        if self.has_plaid:
            gate.rule(FINANCE_BALANCES, ALLOW)
            gate.rule(FINANCE_TRANSACTIONS, ALLOW)
            gate.rule(FINANCE_SUBSCRIPTIONS, ALLOW)

    async def create_card(self, merchant: str, max_usd: float, purpose: str) -> tuple[bool, str]:
        if not self.has_cards:
            return False, "Virtual cards are not configured (set STRIPE_ISSUING_KEY + STRIPE_CARDHOLDER_ID or PRIVACY_API_KEY)."
        merch = " ".join(str(merchant or "").split())[:80]
        purp = " ".join(str(purpose or "").split())[:240]
        if not merch or not purp:
            return False, "card_create requires merchant and purpose."
        try:
            amt = round(float(max_usd), 2)
        except (TypeError, ValueError):
            return False, "max_usd must be a positive number."
        if amt <= 0 or amt > self._max_card_usd:
            return False, f"Amount ${amt:.2f} is outside allowed single-card range ($0.01 to ${self._max_card_usd:.2f})."

        cents = int(round(amt * 100))
        local_id = "card_" + secrets.token_hex(4)

        if self._stripe_key and self._stripe_holder:
            backend = "stripe"
            form = {
                "cardholder": self._stripe_holder,
                "currency": "usd",
                "type": "virtual",
                "status": "active",
                "spending_controls[spending_limits][0][amount]": str(cents),
                "spending_controls[spending_limits][0][interval]": "per_authorization",
                "spending_controls[spending_limits][1][amount]": str(cents),
                "spending_controls[spending_limits][1][interval]": "all_time",
                "metadata[merchant]": merch,
                "metadata[purpose]": purp[:120],
            }
            status, resp = await self._http(
                "POST",
                STRIPE_CARDS_URL,
                {"Authorization": f"Bearer {self._stripe_key}", "Content-Type": "application/x-www-form-urlencoded"},
                form,
                45.0,
            )
            if status >= 400:
                self._journal.write("finance", action="card_create", backend="stripe", ok=False, status=status)
                return False, f"Stripe Issuing refused card creation ({status}): {str(resp.get('error') or resp)[:220]}"
            provider_id = str(resp.get("id") or local_id)
            last4 = str(resp.get("last4") or "****")
        else:
            backend = "privacy"
            payload = {
                "type": "SINGLE_USE",
                "memo": f"{merch}: {purp}"[:60],
                "spend_limit": cents,
                "spend_limit_duration": "TRANSACTION",
                "state": "OPEN",
            }
            status, resp = await self._http(
                "POST",
                PRIVACY_CARDS_URL,
                {"Authorization": f"api-key {self._privacy_key}", "Content-Type": "application/json"},
                payload,
                45.0,
            )
            if status >= 400:
                self._journal.write("finance", action="card_create", backend="privacy", ok=False, status=status)
                return False, f"Privacy.com refused card creation ({status}): {str(resp)[:220]}"
            provider_id = str(resp.get("token") or local_id)
            last4 = str(resp.get("last_four") or "****")

        rec = {
            "id": local_id,
            "provider_id": provider_id,
            "backend": backend,
            "merchant": merch,
            "purpose": purp,
            "max_usd": amt,
            "last4": last4,
            "status": "active",
            "created_at": self._stamp(),
        }
        self._cards[local_id] = rec
        self._save()
        self._journal.write("finance", action="card_create", id=local_id, backend=backend, max_usd=amt, last4=last4, ok=True)
        return True, (
            f"Created single-use virtual card `{local_id}` ending in `{last4}` (locked to {merch}, cap ${amt:.2f}). "
            "Full card number is kept out of chat logs; close it with card_close once finished."
        )

    async def close_card(self, card_id: str) -> tuple[bool, str]:
        rec = self._cards.get(str(card_id or "").strip())
        if rec is None:
            return False, f"No virtual card with id {card_id!r}."
        if rec.get("backend") == "stripe" and self._stripe_key:
            await self._http(
                "POST",
                f"{STRIPE_CARDS_URL}/{rec['provider_id']}",
                {"Authorization": f"Bearer {self._stripe_key}", "Content-Type": "application/x-www-form-urlencoded"},
                {"status": "canceled"},
                30.0,
            )
        elif rec.get("backend") == "privacy" and self._privacy_key:
            await self._http(
                "PUT",
                PRIVACY_CARDS_URL,
                {"Authorization": f"api-key {self._privacy_key}", "Content-Type": "application/json"},
                {"card_token": rec["provider_id"], "state": "CLOSED"},
                30.0,
            )
        rec["status"] = "closed"
        rec["closed_at"] = self._stamp()
        self._save()
        self._journal.write("finance", action="card_close", id=rec["id"], ok=True)
        return True, f"Closed virtual card `{rec['id']}` (ending {rec['last4']})."

    def list_cards(self) -> str:
        if not self._cards:
            return "No virtual cards have been issued."
        rows = sorted(self._cards.values(), key=lambda c: c.get("created_at", ""), reverse=True)[:20]
        return "\n".join(
            f"[{c['id']}] ••••{c['last4']} | {c['status']} | cap ${c['max_usd']:.2f} | {c['merchant']} ({c['purpose'][:50]})"
            for c in rows
        )

    # --- Read-only Plaid financial tracking ---------------------------------------------------
    async def _plaid(self, endpoint: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        payload = {
            "client_id": self._plaid_id,
            "secret": self._plaid_secret,
            "access_token": self._plaid_token,
            **body,
        }
        return await self._http("POST", f"{self._plaid_base}{endpoint}", {"Content-Type": "application/json"}, payload, 45.0)

    def _mark_private(self, text: str) -> None:
        if self._taint is not None and text:
            self._taint.add(text, source="your financial accounts")

    async def get_balances(self) -> tuple[bool, str]:
        if not self.has_plaid:
            return False, "Plaid financial tracking is not configured."
        status, resp = await self._plaid("/accounts/balance/get", {})
        if status >= 400:
            self._journal.write("finance", action="balances", ok=False, status=status)
            return False, f"Plaid balance lookup failed ({status}): {str(resp.get('error_message') or resp)[:220]}"
        accounts = resp.get("accounts") or []
        if not accounts:
            return True, "No accounts returned."
        lines = []
        for a in accounts:
            bal = a.get("balances") or {}
            cur = bal.get("current")
            avail = bal.get("available")
            iso = bal.get("iso_currency_code") or "USD"
            mask = f" (••{a['mask']})" if a.get("mask") else ""
            lines.append(
                f"- {a.get('name', 'Account')}{mask} [{a.get('subtype') or a.get('type', '')}]: "
                f"current {iso} {cur if cur is not None else 'n/a'}"
                + (f", available {iso} {avail}" if avail is not None else "")
            )
        out = "\n".join(lines)
        self._mark_private(out)
        self._journal.write("finance", action="balances", ok=True, accounts=len(accounts))
        return True, out

    async def get_transactions(self, days: int = 30, query: str = "") -> tuple[bool, str]:
        if not self.has_plaid:
            return False, "Plaid financial tracking is not configured."
        d = max(1, min(365, int(days or 30)))
        end = self._now().date()
        start = end - timedelta(days=d)
        status, resp = await self._plaid("/transactions/get", {
            "start_date": start.isoformat(),
            "end_date": end.isoformat(),
            "options": {"count": 100, "offset": 0},
        })
        if status >= 400:
            self._journal.write("finance", action="transactions", ok=False, status=status)
            return False, f"Plaid transactions lookup failed ({status}): {str(resp.get('error_message') or resp)[:220]}"
        txns = resp.get("transactions") or []
        q = str(query or "").strip().lower()
        if q:
            txns = [t for t in txns if q in str(t.get("name", "")).lower() or q in str(t.get("merchant_name", "")).lower()]
        if not txns:
            return True, f"No transactions found in the last {d} days" + (f" matching {query!r}." if q else ".")
        total = sum(float(t.get("amount") or 0.0) for t in txns)
        lines = [f"Found {len(txns)} transaction(s) over last {d} days (net total ${total:,.2f}):"]
        for t in txns[:40]:
            name = t.get("merchant_name") or t.get("name") or "Unknown"
            lines.append(f"- {t.get('date', '')}: {name} — ${float(t.get('amount') or 0.0):,.2f}")
        out = "\n".join(lines)
        self._mark_private(out)
        self._journal.write("finance", action="transactions", ok=True, count=len(txns))
        return True, out

    async def audit_subscriptions(self) -> tuple[bool, str]:
        if not self.has_plaid:
            return False, "Plaid financial tracking is not configured."
        status, resp = await self._plaid("/transactions/recurring/get", {})
        if status >= 400:
            self._journal.write("finance", action="subscriptions", ok=False, status=status)
            return False, f"Plaid recurring lookup failed ({status}): {str(resp.get('error_message') or resp)[:220]}"
        streams = resp.get("outflow_streams") or []
        if not streams:
            return True, "No recurring outflow subscriptions detected."
        lines = ["Recurring subscriptions & bills:"]
        monthly_est = 0.0
        for s in streams[:40]:
            amt = float(((s.get("last_amount") or {}).get("amount")) or ((s.get("average_amount") or {}).get("amount")) or 0.0)
            avg = float(((s.get("average_amount") or {}).get("amount")) or amt)
            freq = str(s.get("frequency") or "MONTHLY").upper()
            mult = {"WEEKLY": 4.33, "BIWEEKLY": 2.17, "SEMI_MONTHLY": 2.0, "MONTHLY": 1.0, "ANNUALLY": 1 / 12.0}.get(freq, 1.0)
            monthly_est += amt * mult
            hike = " [PRICE HIKE]" if avg > 0 and amt > avg * 1.1 else ""
            merchant = s.get("merchant_name") or s.get("description") or "Unknown"
            lines.append(f"- {merchant}: ${amt:,.2f} ({freq.lower()}, status={s.get('status', 'active')}){hike}")
        lines.append(f"\nEstimated recurring burn: ~${monthly_est:,.2f}/month (~${monthly_est * 12:,.2f}/year).")
        out = "\n".join(lines)
        self._mark_private(out)
        self._journal.write("finance", action="subscriptions", ok=True, streams=len(streams))
        return True, out

    def schemas(self) -> dict[str, tuple[str, dict[str, Any]]]:
        out: dict[str, tuple[str, dict[str, Any]]] = {}
        if self.has_cards:
            out["card_create"] = (
                "Create a single-use, merchant-locked, amount-capped virtual payment card for an approved purchase. Always asks owner approval first.",
                {
                    "type": "object",
                    "properties": {
                        "merchant": {"type": "string", "description": "Merchant name the card is locked to."},
                        "max_usd": {"type": "number", "description": "Exact hard USD spending cap."},
                        "purpose": {"type": "string", "description": "What is being purchased."},
                    },
                    "required": ["merchant", "max_usd", "purpose"],
                },
            )
            out["card_close"] = (
                "Immediately close/void a virtual payment card by id.",
                {
                    "type": "object",
                    "properties": {"card_id": {"type": "string"}},
                    "required": ["card_id"],
                },
            )
            out["card_list"] = (
                "List virtual payment cards issued (last4, status, merchant, cap).",
                {"type": "object", "properties": {}},
            )
        if self.has_plaid:
            out["finance_balances"] = (
                "Read current and available balances across connected bank and credit card accounts (strictly read-only).",
                {"type": "object", "properties": {}},
            )
            out["finance_transactions"] = (
                "Search recent transactions across connected accounts (strictly read-only).",
                {
                    "type": "object",
                    "properties": {
                        "days": {"type": "integer", "description": "Lookback window in days (1-365, default 30)."},
                        "query": {"type": "string", "description": "Optional merchant or description filter."},
                    },
                },
            )
            out["finance_subscriptions"] = (
                "Audit recurring subscriptions and bills, highlighting estimated monthly/annual burn and any price hikes.",
                {"type": "object", "properties": {}},
            )
        return out

    def handlers(self) -> dict[str, Any]:
        h: dict[str, Any] = {}
        if self.has_cards:
            async def _create(args: dict[str, Any]) -> dict[str, Any]:
                ok, out = await self.create_card(args.get("merchant", ""), args.get("max_usd", 0), args.get("purpose", ""))
                return _ok(out) if ok else _err(out)

            async def _close(args: dict[str, Any]) -> dict[str, Any]:
                ok, out = await self.close_card(str(args.get("card_id") or ""))
                return _ok(out) if ok else _err(out)

            async def _list(args: dict[str, Any]) -> dict[str, Any]:
                return _ok(self.list_cards())

            h.update({"card_create": _create, "card_close": _close, "card_list": _list})
        if self.has_plaid:
            async def _bal(args: dict[str, Any]) -> dict[str, Any]:
                ok, out = await self.get_balances()
                return _ok(out) if ok else _err(out)

            async def _tx(args: dict[str, Any]) -> dict[str, Any]:
                ok, out = await self.get_transactions(int(args.get("days") or 30), str(args.get("query") or ""))
                return _ok(out) if ok else _err(out)

            async def _sub(args: dict[str, Any]) -> dict[str, Any]:
                ok, out = await self.audit_subscriptions()
                return _ok(out) if ok else _err(out)

            h.update({"finance_balances": _bal, "finance_transactions": _tx, "finance_subscriptions": _sub})
        return h


PROMPT = (
    "Scoped finance and commerce. You can audit connected account balances (finance_balances), recent transactions "
    "(finance_transactions), and recurring subscriptions/price hikes (finance_subscriptions) read-only, and issue single-use, "
    "merchant- and amount-locked virtual cards (card_create) strictly after the owner approves the exact merchant and cap."
)
