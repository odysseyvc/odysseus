"""Deterministic Venture Capital financial, SaaS/unit-economics, waterfall, cohort, and fund calculators.

Every figure in an IC memo or partner deal note should come from code, never mental arithmetic:
  - vc_saas_metrics: ARR bridge, YoY growth, NRR/GRR, Burn Multiple, Rule of 40, Magic Number,
    CAC Payback, LTV/CAC, SaaS Quick Ratio, ARR/employee, AI inference-adjusted GM%, and red flags.
  - vc_exit_waterfall: Seniority-ordered liquidation preference & optimal conversion exit waterfall
    (participating preferred with optional caps, non-participating preferred vs. common pro-rata).
  - vc_fund_math: Ownership, post-dilution ownership, follow-on reserve impact, 1x/3x fund-returner
    valuations, and exit-scenario MOIC/IRR/%-of-fund matrix.
  - vc_cohort_audit: Cohort retention checkpoints, weighted retention curve, expansion smile vs. decay
    detection across cohort vintages.
"""
from __future__ import annotations

import math
from typing import Any


class MetricsError(Exception):
    """Invalid input to a deterministic VC calculator, phrased cleanly for the model."""


def _num(val: Any, name: str, *, least: float = -1e15, most: float = 1e15, allow_none: bool = True) -> float | None:
    if val is None:
        return None if allow_none else _fail(f"{name} is required.")
    if isinstance(val, bool):
        raise MetricsError(f"{name} must be a number, not boolean.")
    try:
        n = float(val)
    except (TypeError, ValueError):
        raise MetricsError(f"{name} must be a number.") from None
    if math.isnan(n) or math.isinf(n) or not (least <= n <= most):
        raise MetricsError(f"{name} ({val!r}) is out of range.")
    return n


def _fail(msg: str) -> Any:
    raise MetricsError(msg)


def _money(n: float, currency: str = "") -> str:
    cur = (str(currency or "").strip()[:6] + " ") if currency else ""
    sign = "-" if n < 0 else ""
    mag = abs(n)
    for size, mark in ((1e9, "bn"), (1e6, "m"), (1e3, "k")):
        if mag >= size:
            return f"{sign}{cur}{mag / size:.2f}".rstrip("0").rstrip(".") + mark
    return f"{sign}{cur}{mag:.2f}".rstrip("0").rstrip(".")


def _pct(x: float) -> str:
    return f"{x:.1f}%"


# ---------------------------------------------------------------------------
# 1. SaaS & AI Unit Economics Calculator
# ---------------------------------------------------------------------------

def compute_saas_metrics(a: dict[str, Any]) -> dict[str, Any]:
    start_arr = _num(a.get("starting_arr"), "starting_arr", least=0) or 0.0
    new_arr = _num(a.get("new_arr"), "new_arr", least=0)
    exp_arr = _num(a.get("expansion_arr"), "expansion_arr", least=0) or 0.0
    contr_arr = abs(_num(a.get("contraction_arr"), "contraction_arr") or 0.0)
    churn_arr = abs(_num(a.get("churned_arr"), "churned_arr") or 0.0)
    end_arr = _num(a.get("ending_arr"), "ending_arr", least=0)

    if end_arr is None and start_arr and new_arr is not None:
        end_arr = max(0.0, start_arr + new_arr + exp_arr - contr_arr - churn_arr)
    if end_arr is None and start_arr <= 0 and new_arr is None:
        raise MetricsError("Provide at least `starting_arr` & `ending_arr` (or `new_arr`).")

    period_m = _num(a.get("period_months") or 12, "period_months", least=1, most=60) or 12.0
    ann_factor = 12.0 / period_m

    net_new_arr = ((end_arr or 0.0) - start_arr) if (end_arr is not None and start_arr) else (
        ((new_arr or 0.0) + exp_arr - contr_arr - churn_arr) if new_arr is not None else None
    )
    arr_base = end_arr if end_arr is not None else ((start_arr + net_new_arr) if net_new_arr is not None else None)
    yoy_growth_pct: float | None = None
    if start_arr > 0 and arr_base is not None:
        ratio = arr_base / start_arr
        yoy_growth_pct = ((ratio ** ann_factor) - 1.0) * 100.0

    nrr_pct: float | None = None
    grr_pct: float | None = None
    if start_arr > 0 and (exp_arr or contr_arr or churn_arr):
        nrr_pct = ((start_arr + exp_arr - contr_arr - churn_arr) / start_arr) * 100.0
        grr_pct = (max(0.0, start_arr - contr_arr - churn_arr) / start_arr) * 100.0

    quick_ratio: float | None = None
    if new_arr is not None and (contr_arr + churn_arr) > 0:
        quick_ratio = (new_arr + exp_arr) / (contr_arr + churn_arr)

    raw_burn = _num(a.get("net_burn"), "net_burn")
    burn_abs = abs(raw_burn) if raw_burn is not None else None
    notes: list[str] = []
    if raw_burn is not None and raw_burn < 0:
        notes.append("Normalized negative `net_burn` to positive cash-outflow magnitude.")

    # Interpret `net_burn` as monthly burn by default if period_months >= 6 and burn looks < revenue, or caller can pass period total.
    # Convention documented clearly: if `burn_is_monthly` is not False and burn_abs is given alongside period_months, treat `net_burn` as total if > start_arr else annualize monthly burn when burn_is_monthly=True.
    burn_is_monthly = a.get("burn_is_monthly")
    period_burn: float | None = None
    if burn_abs is not None:
        if burn_is_monthly is True:
            period_burn = burn_abs * period_m
        elif burn_is_monthly is False:
            period_burn = burn_abs
        else:
            # Explicit, predictable rule: treat net_burn as burn for `period_months` unless clearly labelled monthly via burn_is_monthly=True
            period_burn = burn_abs

    burn_multiple: float | None = None
    if period_burn is not None and net_new_arr is not None and net_new_arr > 0:
        burn_multiple = period_burn / net_new_arr

    gm_pct = _num(a.get("gross_margin_pct"), "gross_margin_pct", least=-100, most=100)
    revenue = _num(a.get("revenue"), "revenue", least=0)
    ai_cogs = _num(a.get("ai_inference_cogs"), "ai_inference_cogs", least=0)
    ai_adj_gm_pct: float | None = None
    if revenue and revenue > 0 and ai_cogs is not None:
        base_cogs = (revenue * (1.0 - (gm_pct or 0.0) / 100.0)) if gm_pct is not None else 0.0
        ai_adj_gm_pct = ((revenue - base_cogs - ai_cogs) / revenue) * 100.0
        notes.append(f"AI inference COGS deducted from revenue ({_money(ai_cogs)} on {_money(revenue)}) -> AI-adjusted GM {ai_adj_gm_pct:.1f}%.")
    elif gm_pct is not None:
        ai_adj_gm_pct = gm_pct

    eff_gm = (ai_adj_gm_pct if ai_adj_gm_pct is not None else gm_pct)
    rule_of_40: float | None = None
    rev_base = revenue or (arr_base * (period_m / 12.0) if arr_base else None)
    if yoy_growth_pct is not None and period_burn is not None and rev_base and rev_base > 0:
        fcf_margin_pct = (-period_burn / rev_base) * 100.0
        rule_of_40 = yoy_growth_pct + fcf_margin_pct

    sm_spend = _num(a.get("sales_marketing_spend"), "sales_marketing_spend", least=0)
    magic_number: float | None = None
    if sm_spend and sm_spend > 0 and net_new_arr is not None:
        magic_number = (net_new_arr * ann_factor) / sm_spend

    cac = _num(a.get("cac"), "cac", least=0)
    new_cust = _num(a.get("new_customers"), "new_customers", least=0)
    if cac is None and sm_spend is not None and new_cust and new_cust > 0:
        cac = sm_spend / new_cust

    arpa_m = _num(a.get("arpa_monthly"), "arpa_monthly", least=0)
    payback_m: float | None = None
    ltv_cac: float | None = None
    if cac and cac > 0 and arpa_m and arpa_m > 0:
        gm_frac = max(0.05, (eff_gm / 100.0) if eff_gm is not None else 0.75)
        gm_per_m = arpa_m * gm_frac
        payback_m = cac / gm_per_m
        if grr_pct is not None and grr_pct < 100.0:
            monthly_churn = max(0.002, (1.0 - (grr_pct / 100.0) ** (1.0 / period_m)))
            ltv = gm_per_m / monthly_churn
            ltv_cac = ltv / cac

    employees = _num(a.get("employees"), "employees", least=1)
    arr_per_emp = (arr_base / employees) if (arr_base is not None and employees) else None

    red_flags: list[str] = []
    if burn_multiple is not None and burn_multiple > 2.5:
        red_flags.append(f"High Burn Multiple ({burn_multiple:.2f}x > 2.5x threshold): burning too much per $1 net new ARR.")
    if period_burn is not None and net_new_arr is not None and net_new_arr <= 0:
        red_flags.append(f"Negative/zero Net New ARR ({_money(net_new_arr)}) while burning cash.")
    if grr_pct is not None and grr_pct < 85.0:
        red_flags.append(f"Low GRR ({grr_pct:.1f}% < 85%): leaky bucket / high gross dollar churn.")
    if nrr_pct is not None and nrr_pct < 100.0:
        red_flags.append(f"Sub-100% NRR ({nrr_pct:.1f}%): existing cohort base is shrinking without new logos.")
    if quick_ratio is not None and quick_ratio < 2.0:
        red_flags.append(f"Low SaaS Quick Ratio ({quick_ratio:.2f}x < 2.0x): churn/contraction offsetting new bookings.")
    if payback_m is not None and payback_m > 24.0:
        red_flags.append(f"Long CAC Payback ({payback_m:.1f} months > 24m).")
    if eff_gm is not None and eff_gm < 55.0:
        red_flags.append(f"Low Software Gross Margin ({eff_gm:.1f}% < 55%): resembles tech-enabled services or heavy inference COGS.")

    return {
        "starting_arr": start_arr or None,
        "ending_arr": arr_base,
        "net_new_arr": net_new_arr,
        "yoy_growth_pct": yoy_growth_pct,
        "nrr_pct": nrr_pct,
        "grr_pct": grr_pct,
        "quick_ratio": quick_ratio,
        "burn_multiple": burn_multiple,
        "magic_number": magic_number,
        "rule_of_40": rule_of_40,
        "gross_margin_pct": gm_pct,
        "ai_adjusted_gm_pct": ai_adj_gm_pct,
        "cac": cac,
        "payback_months": payback_m,
        "ltv_cac": ltv_cac,
        "arr_per_employee": arr_per_emp,
        "red_flags": red_flags,
        "notes": notes,
    }


def format_saas_metrics(r: dict[str, Any], currency: str = "") -> str:
    lines = ["SaaS & Unit Economics Summary:"]
    if r["starting_arr"] is not None:
        lines.append(f"  Starting ARR: {_money(r['starting_arr'], currency)}")
    if r["ending_arr"] is not None:
        lines.append(f"  Ending ARR: {_money(r['ending_arr'], currency)}")
    if r["net_new_arr"] is not None:
        lines.append(f"  Net New ARR: {_money(r['net_new_arr'], currency)}")
    if r["yoy_growth_pct"] is not None:
        lines.append(f"  Annualized ARR Growth: {_pct(r['yoy_growth_pct'])}")
    if r["nrr_pct"] is not None:
        lines.append(f"  NRR (Net Dollar Retention): {_pct(r['nrr_pct'])}")
    if r["grr_pct"] is not None:
        lines.append(f"  GRR (Gross Dollar Retention): {_pct(r['grr_pct'])}")
    if r["quick_ratio"] is not None:
        lines.append(f"  SaaS Quick Ratio: {r['quick_ratio']:.2f}x")
    if r["burn_multiple"] is not None:
        lines.append(f"  Burn Multiple: {r['burn_multiple']:.2f}x")
    if r["magic_number"] is not None:
        lines.append(f"  Magic Number: {r['magic_number']:.2f}x")
    if r["rule_of_40"] is not None:
        lines.append(f"  Rule of 40: {_pct(r['rule_of_40'])}")
    if r["ai_adjusted_gm_pct"] is not None and r["ai_adjusted_gm_pct"] != r["gross_margin_pct"]:
        lines.append(f"  Stated GM: {_pct(r['gross_margin_pct'])} -> AI-Adjusted GM: {_pct(r['ai_adjusted_gm_pct'])}")
    elif r["gross_margin_pct"] is not None:
        lines.append(f"  Gross Margin: {_pct(r['gross_margin_pct'])}")
    if r["payback_months"] is not None:
        lines.append(f"  GM-Adjusted CAC Payback: {r['payback_months']:.1f} months")
    if r["ltv_cac"] is not None:
        lines.append(f"  LTV / CAC: {r['ltv_cac']:.2f}x")
    if r["arr_per_employee"] is not None:
        lines.append(f"  ARR / Employee: {_money(r['arr_per_employee'], currency)}")
    if r["red_flags"]:
        lines.append("\nRed Flags:")
        lines.extend(f"  - {rf}" for rf in r["red_flags"])
    if r["notes"]:
        lines.append("\nNotes: " + " ".join(r["notes"]))
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 2. Seniority-Ordered Liquidation Preference & Exit Waterfall
# ---------------------------------------------------------------------------

def _solve_single_exit(exit_val: float, classes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Exact liquidation preference + optimal conversion equilibrium at a fixed exit valuation."""
    # Evaluate all conversion subsets for non-participating preferred classes (<=12 pref classes -> bitmask <= 4096).
    pref_indices = [i for i, c in enumerate(classes) if c["pref_claim"] > 0 and not c["participating"]]
    best_payouts: list[float] | None = None
    best_statuses: list[str] | None = None

    if len(pref_indices) <= 10:
        for mask in range(1 << len(pref_indices)):
            converted_set = {pref_indices[b] for b in range(len(pref_indices)) if (mask >> b) & 1}
            payouts, statuses = _waterfall_for_mask(exit_val, classes, converted_set)
            # Check Nash stability: no non-participating pref class can improve its payout by flipping conversion.
            stable = True
            for idx in pref_indices:
                alt_set = (converted_set - {idx}) if idx in converted_set else (converted_set | {idx})
                alt_payouts, _ = _waterfall_for_mask(exit_val, classes, alt_set)
                if alt_payouts[idx] > payouts[idx] + 1e-3:
                    stable = False
                    break
            if stable:
                best_payouts, best_statuses = payouts, statuses
                break

    if best_payouts is None:
        # Iterative fallback if >10 preferred classes
        converted_set = set()
        for _ in range(30):
            payouts, statuses = _waterfall_for_mask(exit_val, classes, converted_set)
            changed = False
            for idx in pref_indices:
                as_conv = exit_val * classes[idx]["own"]
                if as_conv > payouts[idx] + 1e-3 and idx not in converted_set:
                    converted_set.add(idx)
                    changed = True
            if not changed:
                break
        best_payouts, best_statuses = _waterfall_for_mask(exit_val, classes, converted_set)

    rows = []
    for i, c in enumerate(classes):
        pay = best_payouts[i]
        moic = (pay / c["invested"]) if c["invested"] > 0 else None
        rows.append({
            "name": c["name"],
            "payout": pay,
            "share_pct": (pay / exit_val * 100.0) if exit_val > 0 else 0.0,
            "moic": moic,
            "status": best_statuses[i],
        })
    return rows


def _waterfall_for_mask(exit_val: float, classes: list[dict[str, Any]], converted_set: set[int]) -> tuple[list[float], list[str]]:
    rem = float(exit_val)
    payouts = [0.0] * len(classes)
    statuses = ["common" if c["pref_claim"] == 0 else "converted" for c in classes]

    # Step 1: Pay senior-to-junior liquidation preferences for non-converted preferred classes
    tiers = sorted({c["seniority"] for i, c in enumerate(classes) if c["pref_claim"] > 0 and i not in converted_set}, reverse=True)
    for tier in tiers:
        if rem <= 0:
            break
        idxs = [i for i, c in enumerate(classes) if c["seniority"] == tier and c["pref_claim"] > 0 and i not in converted_set]
        tier_claim = sum(classes[i]["pref_claim"] for i in idxs)
        if tier_claim <= 0:
            continue
        frac = min(1.0, rem / tier_claim)
        for i in idxs:
            take = classes[i]["pref_claim"] * frac
            payouts[i] += take
            statuses[i] = "participating" if classes[i]["participating"] else "pref"
        rem -= tier_claim * frac

    # Step 2: Distribute remaining proceeds pro-rata among common + converted + active participating preferred (respecting caps)
    active = {i for i, c in enumerate(classes) if c["pref_claim"] == 0 or i in converted_set or c["participating"]}
    for _ in range(len(classes) + 2):
        if rem <= 1e-6 or not active:
            break
        total_own = sum(classes[i]["own"] for i in active)
        if total_own <= 0:
            break
        hit_cap = False
        new_active = set(active)
        for i in sorted(active):
            c = classes[i]
            share = rem * (c["own"] / total_own)
            cap = c["cap_dollars"]
            if c["participating"] and i not in converted_set and cap is not None:
                room = max(0.0, cap - payouts[i])
                if share > room + 1e-6:
                    payouts[i] += room
                    rem -= room
                    statuses[i] = "capped"
                    new_active.discard(i)
                    hit_cap = True
                    break
        if not hit_cap:
            for i in active:
                payouts[i] += rem * (classes[i]["own"] / total_own)
            rem = 0.0
        active = new_active

    return payouts, statuses


def compute_exit_waterfall(a: dict[str, Any]) -> dict[str, Any]:
    raw_exits = a.get("exit_values") or []
    if not isinstance(raw_exits, list) or not raw_exits:
        raise MetricsError("Provide `exit_values` (non-empty list of exit valuations).")
    exits = [_num(v, "exit_value", least=1, allow_none=False) for v in raw_exits[:10]]

    raw_classes = a.get("classes") or []
    if not isinstance(raw_classes, list) or not raw_classes:
        raise MetricsError("Provide `classes` (list of share classes with ownership_pct).")

    parsed: list[dict[str, Any]] = []
    for i, c in enumerate(raw_classes[:20], 1):
        if not isinstance(c, dict):
            continue
        name = " ".join(str(c.get("name") or f"Class {i}").split())[:50]
        own_pct = _num(c.get("ownership_pct"), f"{name} ownership_pct", least=0, most=100, allow_none=False) or 0.0
        invested = _num(c.get("invested") or 0.0, f"{name} invested", least=0) or 0.0
        default_mult = 1.0 if invested > 0 and "common" not in name.lower() else 0.0
        mult = _num(c.get("pref_multiple") if c.get("pref_multiple") is not None else default_mult, f"{name} pref_multiple", least=0, most=20) or 0.0
        cap_mult = _num(c.get("participation_cap_multiple"), f"{name} participation_cap_multiple", least=0, most=50)
        pref_claim = invested * mult
        cap_dollars = (invested * cap_mult) if (cap_mult is not None and invested > 0) else None
        parsed.append({
            "name": name,
            "own": own_pct / 100.0,
            "invested": invested,
            "pref_claim": pref_claim,
            "participating": bool(c.get("participating")) and pref_claim > 0,
            "cap_dollars": cap_dollars,
            "seniority": int(_num(c.get("seniority") if c.get("seniority") is not None else 1, "seniority", least=0, most=100) or 1),
        })
    if not parsed:
        raise MetricsError("No valid share classes supplied.")
    own_sum = sum(c["own"] for c in parsed)
    if own_sum <= 0:
        raise MetricsError("Total ownership_pct across classes must exceed 0.")
    notes: list[str] = []
    if abs(own_sum - 1.0) > 0.005:
        for c in parsed:
            c["own"] /= own_sum
        notes.append(f"Normalized class ownerships from {own_sum * 100:.1f}% to 100.0%.")

    total_pref = sum(c["pref_claim"] for c in parsed)
    scenarios = [{"exit_value": ev, "rows": _solve_single_exit(float(ev), parsed)} for ev in exits]
    overhang = [ev for ev in exits if total_pref > ev * 0.5]
    return {"total_preference": total_pref, "scenarios": scenarios, "overhang_exits": overhang, "notes": notes}


def format_exit_waterfall(r: dict[str, Any], currency: str = "") -> str:
    lines = [f"Exit Waterfall (Total Liquidation Preference Stack: {_money(r['total_preference'], currency)}):"]
    for sc in r["scenarios"]:
        lines.append(f"\nExit at {_money(sc['exit_value'], currency)}:")
        for row in sc["rows"]:
            moic_txt = f" ({row['moic']:.2f}x)" if row["moic"] is not None else ""
            lines.append(f"  {row['name']}: {_money(row['payout'], currency)} ({row['share_pct']:.1f}%{moic_txt}) [{row['status']}]")
    if r["overhang_exits"]:
        ex_list = ", ".join(_money(x, currency) for x in r["overhang_exits"])
        lines.append(f"\nPreference Overhang Alert: preference stack exceeds 50% of exit proceeds at {ex_list}.")
    if r["notes"]:
        lines.append("\nNotes: " + " ".join(r["notes"]))
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 3. Fund-Returner & Ownership/MOIC/IRR Math
# ---------------------------------------------------------------------------

def compute_fund_math(a: dict[str, Any]) -> dict[str, Any]:
    fund_size = _num(a.get("fund_size"), "fund_size", least=1, allow_none=False) or 1.0
    cheque = _num(a.get("cheque"), "cheque", least=1, allow_none=False) or 1.0
    post_val = _num(a.get("entry_post_money"), "entry_post_money", least=1)
    entry_own_pct = _num(a.get("entry_ownership_pct"), "entry_ownership_pct", least=0.001, most=100)
    if entry_own_pct is not None:
        entry_own = entry_own_pct / 100.0
    elif post_val is not None and post_val >= cheque:
        entry_own = cheque / post_val
    else:
        raise MetricsError("Provide `entry_post_money` (>= cheque) or `entry_ownership_pct`.")

    dil_pct = _num(a.get("future_dilution_pct") if a.get("future_dilution_pct") is not None else 40.0, "future_dilution_pct", least=0, most=95) or 0.0
    follow_cheque = _num(a.get("follow_on_cheque") or 0.0, "follow_on_cheque", least=0) or 0.0
    follow_post = _num(a.get("follow_on_post_money"), "follow_on_post_money", least=1)
    years = _num(a.get("years_to_exit") if a.get("years_to_exit") is not None else 7.0, "years_to_exit", least=0.5, most=25.0) or 7.0

    follow_own = (follow_cheque / follow_post) if (follow_cheque > 0 and follow_post) else 0.0
    exit_own = min(1.0, entry_own * (1.0 - dil_pct / 100.0) + follow_own)
    total_deployed = cheque + follow_cheque
    ret_1x = fund_size / exit_own if exit_own > 0 else 0.0
    ret_3x = (3.0 * fund_size) / exit_own if exit_own > 0 else 0.0

    raw_exits = a.get("exit_values") or [100e6, 250e6, 500e6, 1e9, 2.5e9, 5e9]
    exits = [_num(v, "exit_value", least=1, allow_none=False) for v in raw_exits[:10]]
    table = []
    for ev in exits:
        proceeds = float(ev) * exit_own
        moic = proceeds / total_deployed
        irr = ((moic ** (1.0 / years)) - 1.0) * 100.0 if moic > 0 else -100.0
        fund_pct = (proceeds / fund_size) * 100.0
        table.append({"exit_value": float(ev), "proceeds": proceeds, "moic": moic, "irr_pct": irr, "fund_returned_pct": fund_pct})

    return {
        "fund_size": fund_size,
        "total_deployed": total_deployed,
        "entry_ownership_pct": entry_own * 100.0,
        "exit_ownership_pct": exit_own * 100.0,
        "years_to_exit": years,
        "return_1x_exit": ret_1x,
        "return_3x_exit": ret_3x,
        "scenarios": table,
    }


def format_fund_math(r: dict[str, Any], currency: str = "") -> str:
    lines = [
        f"Fund Math (Fund Size {_money(r['fund_size'], currency)} | Deployed {_money(r['total_deployed'], currency)}):",
        f"  Ownership: {r['entry_ownership_pct']:.2f}% entry -> {r['exit_ownership_pct']:.2f}% at exit.",
        f"  1x Fund Returner Exit: {_money(r['return_1x_exit'], currency)} | 3x Fund Returner Exit: {_money(r['return_3x_exit'], currency)}",
        f"\nExit Scenarios ({r['years_to_exit']:g}-year hold):",
    ]
    for s in r["scenarios"]:
        lines.append(
            f"  Exit {_money(s['exit_value'], currency)}: Proceeds {_money(s['proceeds'], currency)} | "
            f"{s['moic']:.2f}x MOIC | {s['irr_pct']:.1f}% IRR | {s['fund_returned_pct']:.1f}% of fund"
        )
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 4. Cohort Retention & Degradation Audit
# ---------------------------------------------------------------------------

def compute_cohort_audit(a: dict[str, Any]) -> dict[str, Any]:
    raw_cohorts = a.get("cohorts") or []
    if not isinstance(raw_cohorts, list) or not raw_cohorts:
        raise MetricsError("Provide `cohorts` as a non-empty list of {name, values}.")
    kind = str(a.get("metric_kind") or "revenue").strip().lower()

    rows: list[dict[str, Any]] = []
    max_len = 0
    for i, c in enumerate(raw_cohorts[:36], 1):
        if not isinstance(c, dict):
            continue
        name = " ".join(str(c.get("name") or f"Cohort {i}").split())[:40]
        vals = [_num(v, f"{name}[{idx}]", least=0, allow_none=False) or 0.0 for idx, v in enumerate(c.get("values") or [])]
        if not vals or vals[0] <= 0:
            raise MetricsError(f"Cohort {name!r} needs a positive starting value at period 0.")
        pcts = [v / vals[0] * 100.0 for v in vals]
        max_len = max(max_len, len(pcts))
        smile = len(pcts) >= 3 and pcts[-1] > min(pcts[1:-1]) + 2.0
        rows.append({"name": name, "base": vals[0], "pcts": pcts, "latest_pct": pcts[-1], "smile": smile})
    if not rows:
        raise MetricsError("No valid cohorts supplied.")

    # Weighted curve across periods where at least 1 cohort has observations
    curve: list[float] = []
    for t in range(max_len):
        obs = [(r["pcts"][t], r["base"]) for r in rows if t < len(r["pcts"])]
        w_sum = sum(b for _, b in obs)
        curve.append(sum(p * b for p, b in obs) / w_sum if w_sum > 0 else 0.0)

    # Cohort vintage degradation check: compare newer half vs older half at shared late tenure
    degradation_note = ""
    if len(rows) >= 2:
        half = len(rows) // 2
        older, newer = rows[:half], rows[half:]
        min_new_len = min(len(r["pcts"]) for r in newer)
        t_check = min_new_len - 1
        if t_check >= 1:
            old_avg = sum(r["pcts"][t_check] for r in older if t_check < len(r["pcts"])) / max(1, sum(1 for r in older if t_check < len(r["pcts"])))
            new_avg = sum(r["pcts"][t_check] for r in newer) / len(newer)
            drop = old_avg - new_avg
            if drop >= 5.0:
                degradation_note = f"Cohort Degradation Alert: newer cohorts retain {new_avg:.1f}% vs {old_avg:.1f}% for older cohorts at tenure {t_check} (-{drop:.1f}pp)."

    smiles = [r["name"] for r in rows if r["smile"]]
    return {"kind": kind, "rows": rows, "weighted_curve": curve, "degradation_alert": degradation_note, "smile_cohorts": smiles}


def format_cohort_audit(r: dict[str, Any]) -> str:
    lines = [f"Cohort Retention Audit ({r['kind']}):"]
    for row in r["rows"]:
        t_last = len(row["pcts"]) - 1
        smile_tag = " [retention smile]" if row["smile"] else ""
        mid = f" | T3={row['pcts'][3]:.1f}%" if len(row["pcts"]) > 3 else ""
        lines.append(f"  {row['name']} (base {row['base']:g}): T1={row['pcts'][1]:.1f}%{mid} | T{t_last}={row['latest_pct']:.1f}%{smile_tag}" if len(row["pcts"]) > 1
                     else f"  {row['name']} (base {row['base']:g}): T0=100.0%")
    if len(r["weighted_curve"]) > 1:
        pts = ", ".join(f"T{i}={v:.1f}%" for i, v in enumerate(r["weighted_curve"][:13]))
        lines.append(f"\nWeighted retention curve: {pts}")
    if r["smile_cohorts"]:
        lines.append(f"Expansion smile seen in: {', '.join(r['smile_cohorts'])}.")
    if r["degradation_alert"]:
        lines.append(f"\n{r['degradation_alert']}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Schemas & Async Handlers
# ---------------------------------------------------------------------------

SAAS_SCHEMA = (
    "Compute deterministic SaaS & AI unit-economics metrics (Ending ARR, Net New ARR, YoY Growth %, NRR, GRR, "
    "Burn Multiple, Magic Number, Rule of 40, GM-adjusted CAC Payback, LTV/CAC, Quick Ratio, ARR/Employee, AI-adjusted GM%) "
    "and surface VC red flags. Pass figures read from the deck/model; never do SaaS math in your head.",
    {
        "type": "object",
        "properties": {
            "starting_arr": {"type": "number"},
            "ending_arr": {"type": "number"},
            "new_arr": {"type": "number"},
            "expansion_arr": {"type": "number"},
            "contraction_arr": {"type": "number"},
            "churned_arr": {"type": "number"},
            "net_burn": {"type": "number"},
            "burn_is_monthly": {"type": "boolean", "description": "true if net_burn is monthly burn rather than total burn over period_months."},
            "period_months": {"type": "number", "description": "Length of measurement period in months (default 12)."},
            "gross_margin_pct": {"type": "number"},
            "revenue": {"type": "number"},
            "ai_inference_cogs": {"type": "number", "description": "Optional AI/cloud inference costs excluded from stated gross margin."},
            "sales_marketing_spend": {"type": "number"},
            "new_customers": {"type": "number"},
            "cac": {"type": "number"},
            "arpa_monthly": {"type": "number"},
            "employees": {"type": "number"},
            "currency": {"type": "string"},
        },
    },
)

WATERFALL_SCHEMA = (
    "Compute an exact liquidation-preference and conversion exit waterfall across multiple exit valuations. "
    "Handles seniority stacking, participating preferred (with optional cap), non-participating preferred optimal "
    "conversion, common pro-rata payout, MOIC per class, and preference-overhang alerts.",
    {
        "type": "object",
        "properties": {
            "exit_values": {"type": "array", "items": {"type": "number"}},
            "classes": {
                "type": "array",
                "items": {
                    "type": "object",
                    "required": ["name", "ownership_pct"],
                    "properties": {
                        "name": {"type": "string"},
                        "ownership_pct": {"type": "number"},
                        "invested": {"type": "number"},
                        "pref_multiple": {"type": "number"},
                        "participating": {"type": "boolean"},
                        "participation_cap_multiple": {"type": "number"},
                        "seniority": {"type": "integer", "description": "Higher pays first (e.g. Series B=2 before Series A=1)."},
                    },
                },
            },
            "currency": {"type": "string"},
        },
        "required": ["exit_values", "classes"],
    },
)

FUND_MATH_SCHEMA = (
    "Work out deterministic VC fund-construction math: entry & diluted exit ownership %, 1x & 3x fund-returner "
    "exit valuations, follow-on dilution impact, and a MOIC / Gross IRR / %-of-fund exit scenario table.",
    {
        "type": "object",
        "properties": {
            "fund_size": {"type": "number"},
            "cheque": {"type": "number"},
            "entry_post_money": {"type": "number"},
            "entry_ownership_pct": {"type": "number"},
            "future_dilution_pct": {"type": "number", "description": "Expected dilution before exit, default 40."},
            "follow_on_cheque": {"type": "number"},
            "follow_on_post_money": {"type": "number"},
            "years_to_exit": {"type": "number", "description": "Holding years for IRR, default 7."},
            "exit_values": {"type": "array", "items": {"type": "number"}},
            "currency": {"type": "string"},
        },
        "required": ["fund_size", "cheque"],
    },
)

COHORT_SCHEMA = (
    "Audit cohort retention tables deterministically: computes retention % across tenures, weighted retention curve, "
    "expansion smile detection, and vintage degradation alerts.",
    {
        "type": "object",
        "properties": {
            "cohorts": {
                "type": "array",
                "items": {
                    "type": "object",
                    "required": ["name", "values"],
                    "properties": {
                        "name": {"type": "string"},
                        "values": {"type": "array", "items": {"type": "number"}},
                    },
                },
            },
            "metric_kind": {"type": "string", "description": "'revenue' or 'logo'"},
        },
        "required": ["cohorts"],
    },
)


SCHEMAS = {
    "vc_saas_metrics": SAAS_SCHEMA,
    "vc_exit_waterfall": WATERFALL_SCHEMA,
    "vc_fund_math": FUND_MATH_SCHEMA,
    "vc_cohort_audit": COHORT_SCHEMA,
}


def _wrap(name: str, journal: Any, compute_fn, format_fn, with_currency: bool = True):
    async def _run(args: dict[str, Any]) -> dict[str, Any]:
        try:
            res = compute_fn(args)
            txt = format_fn(res, str(args.get("currency") or "")) if with_currency else format_fn(res)
        except MetricsError as e:
            journal.write("tool", name=name, ok=False, error=str(e)[:90])
            return {"content": [{"type": "text", "text": str(e)}], "is_error": True}
        journal.write("tool", name=name, ok=True)
        return {"content": [{"type": "text", "text": txt}]}
    return _run


def handlers(journal: Any) -> dict[str, Any]:
    return {
        "vc_saas_metrics": _wrap("vc_saas_metrics", journal, compute_saas_metrics, format_saas_metrics, True),
        "vc_exit_waterfall": _wrap("vc_exit_waterfall", journal, compute_exit_waterfall, format_exit_waterfall, True),
        "vc_fund_math": _wrap("vc_fund_math", journal, compute_fund_math, format_fund_math, True),
        "vc_cohort_audit": _wrap("vc_cohort_audit", journal, compute_cohort_audit, format_cohort_audit, False),
    }
