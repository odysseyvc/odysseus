"""Interactive Living Micro-Apps (`LivingMicroAppEngine`).

Generates polished, self-contained, single-file HTML/CSS/JS interactive apps
tailored to Odysseus's strict zero-exfil CSP (`default-src 'none'; script-src
'unsafe-inline'; style-src 'unsafe-inline'; img-src data:; connect-src 'none'`):

  * `cap_table_lab`       Interactive Pre-Money / SAFE / Option-Pool / Pro-Rata
                          Dilution Simulator with live sliders & SVG ownership bar
  * `deal_radar_board`    Filterable, sortable Deal & Stealth Radar table fed
                          directly from `FounderIntelligenceGraph` + `StealthRadar`
  * `partner_prep_brief`  Interactive Partner Meeting Prep dashboard with KPI strip,
                          Bull/Bear debate gauges, claim audits, & 5 kill-questions

All embedded JSON passes through `safe_json_embed(...)` (escaping `<`, `>`, `&`,
`\\u2028`, `\\u2029`) so untrusted deal names or notes can never break out of the
data block (zero XSS). Publishing to a shareable `/p/<id>` link still goes through
`page_publish` (`floor=True` owner gate).
"""
from __future__ import annotations

from datetime import datetime
import html as _html
import json
import re
from typing import Any, Callable

from ..gate import ALLOW
from ..journal import Journal
from ..pages_out import read_html
from .registry import CHANGE, CapabilityRegistry, CapabilitySpec

PROMPT = (
    "Interactive Living Micro-Apps. When the owner wants an interactive calculator, board, or prep dashboard "
    "(cap-table dilution simulator, filterable deal/stealth radar board, or partner prep brief), call "
    "`build_living_microapp` to generate a zero-external-resource HTML artifact saved to the shelf and optionally "
    "rendered in the Web Canvas. Call `page_publish` if the owner wants a shareable `/p/<id>` link."
)

SUPPORTED_KINDS = (
    "cap_table_lab",
    "deal_radar_board",
    "partner_prep_brief",
    "comparison_matrix",
    "trip_budget_planner",
    "expense_visualizer",
    "document_audit_board",
)


def _ok(text: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}]}


def _err(text: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], "is_error": True}


def safe_json_embed(obj: Any) -> str:
    """Serialize Python data safely for embedding inside `<script type="application/json">`."""
    raw = json.dumps(obj, ensure_ascii=False, default=str)
    return (
        raw.replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


_BASE_CSS = """
:root {
  --bg: #0b0f17; --panel: #131a27; --panel2: #192233; --border: #263249;
  --text: #e9eef7; --muted: #93a4c3; --accent: #5b9bff; --green: #38d39f;
  --amber: #f7b955; --red: #ff6b7a; --purple: #9f7aea;
}
* { box-sizing: border-box; }
body {
  margin: 0; padding: 24px; background: var(--bg); color: var(--text);
  font: 14px/1.5 -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
}
.wrap { max-width: 1120px; margin: 0 auto; }
header { display: flex; justify-content: space-between; align-items: baseline; gap: 16px; margin-bottom: 20px; border-bottom: 1px solid var(--border); padding-bottom: 14px; }
h1 { margin: 0; font-size: 22px; font-weight: 700; letter-spacing: -0.02em; }
.sub { color: var(--muted); font-size: 13px; }
.grid { display: grid; gap: 16px; grid-template-columns: repeat(auto-fit, minmax(260px, 1fr)); }
.card { background: var(--panel); border: 1px solid var(--border); border-radius: 12px; padding: 16px; }
.kpi { font-size: 26px; font-weight: 700; margin-top: 4px; }
.kpi-label { color: var(--muted); font-size: 12px; text-transform: uppercase; letter-spacing: 0.05em; }
label.slider { display: block; margin-bottom: 12px; }
label.slider .row { display: flex; justify-content: space-between; font-size: 13px; margin-bottom: 4px; }
input[type=range] { width: 100%; accent-color: var(--accent); }
input[type=search] {
  width: 100%; max-width: 340px; background: var(--panel2); color: var(--text);
  border: 1px solid var(--border); border-radius: 8px; padding: 8px 12px; font-size: 13px;
}
.chips { display: flex; flex-wrap: wrap; gap: 8px; margin: 12px 0; }
.chip {
  background: var(--panel2); color: var(--muted); border: 1px solid var(--border);
  border-radius: 999px; padding: 5px 12px; font-size: 12px; cursor: pointer;
}
.chip.active { background: var(--accent); color: #07111f; border-color: var(--accent); font-weight: 600; }
table { width: 100%; border-collapse: collapse; margin-top: 10px; }
th, td { text-align: left; padding: 10px 12px; border-bottom: 1px solid var(--border); font-size: 13px; }
th { color: var(--muted); font-weight: 600; cursor: pointer; user-select: none; }
tr.data-row:hover { background: var(--panel2); cursor: pointer; }
.badge { display: inline-block; padding: 2px 8px; border-radius: 999px; font-size: 11px; font-weight: 600; }
.b-ok { background: rgba(56,211,159,0.16); color: var(--green); }
.b-warn { background: rgba(247,185,85,0.16); color: var(--amber); }
.b-bad { background: rgba(255,107,122,0.16); color: var(--red); }
.b-info { background: rgba(91,155,255,0.16); color: var(--accent); }
.bar { height: 22px; width: 100%; border-radius: 8px; overflow: hidden; display: flex; background: var(--panel2); margin: 12px 0; }
.legend { display: flex; flex-wrap: wrap; gap: 14px; font-size: 12px; color: var(--muted); }
.dot { display: inline-block; width: 10px; height: 10px; border-radius: 3px; margin-right: 6px; vertical-align: middle; }
details { margin-top: 10px; border-top: 1px solid var(--border); padding-top: 10px; }
summary { cursor: pointer; font-weight: 600; color: var(--accent); }
.meter { height: 8px; border-radius: 999px; background: var(--panel2); overflow: hidden; display: flex; margin: 6px 0; }
.drawer { margin-top: 14px; padding: 14px; background: var(--panel2); border-radius: 10px; border: 1px solid var(--border); }
"""


def _page_shell(title: str, subtitle: str, data_obj: Any, body_html: str, script_js: str) -> str:
    esc_title = _html.escape(str(title or "Odysseus Micro-App"))
    esc_sub = _html.escape(str(subtitle or "Self-contained offline interactive artifact"))
    return (
        "<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
        f"<title>{esc_title}</title><style>{_BASE_CSS}</style></head><body>"
        "<div class=\"wrap\">"
        f"<header><div><h1>{esc_title}</h1><div class=\"sub\">{esc_sub}</div></div>"
        "<div class=\"sub\">Offline • Zero-exfil CSP</div></header>"
        f"{body_html}</div>"
        f"<script id=\"app-data\" type=\"application/json\">{safe_json_embed(data_obj)}</script>"
        f"<script>{script_js}</script></body></html>"
    )


def render_cap_table_lab(title: str = "Cap-Table & Dilution Lab", config: dict[str, Any] | None = None) -> str:
    cfg = {
        "pre_money_m": float((config or {}).get("pre_money_m", 16.0)),
        "round_size_m": float((config or {}).get("round_size_m", 4.0)),
        "option_pool_pct": float((config or {}).get("option_pool_pct", 10.0)),
        "safe_amount_m": float((config or {}).get("safe_amount_m", 1.5)),
        "safe_cap_m": float((config or {}).get("safe_cap_m", 12.0)),
        "safe_discount_pct": float((config or {}).get("safe_discount_pct", 20.0)),
        "fund_check_m": float((config or {}).get("fund_check_m", 1.5)),
        "exit_val_m": float((config or {}).get("exit_val_m", 250.0)),
    }
    body = """
<div class="grid" style="grid-template-columns: 1.1fr 1fr;">
  <div class="card">
    <h3 style="margin-top:0">Round Parameters</h3>
    <label class="slider"><div class="row"><span>Pre-Money Valuation ($M)</span><b id="v_pre"></b></div><input id="pre_money_m" type="range" min="2" max="150" step="0.5"></label>
    <label class="slider"><div class="row"><span>New Priced Round ($M)</span><b id="v_round"></b></div><input id="round_size_m" type="range" min="0.5" max="40" step="0.5"></label>
    <label class="slider"><div class="row"><span>Post-Round Option Pool (%)</span><b id="v_pool"></b></div><input id="option_pool_pct" type="range" min="0" max="25" step="0.5"></label>
    <label class="slider"><div class="row"><span>Prior Post-Money SAFEs ($M)</span><b id="v_safe"></b></div><input id="safe_amount_m" type="range" min="0" max="15" step="0.25"></label>
    <label class="slider"><div class="row"><span>SAFE Cap ($M)</span><b id="v_cap"></b></div><input id="safe_cap_m" type="range" min="2" max="100" step="0.5"></label>
    <label class="slider"><div class="row"><span>SAFE Discount (%)</span><b id="v_disc"></b></div><input id="safe_discount_pct" type="range" min="0" max="35" step="1"></label>
    <label class="slider"><div class="row"><span>Your Fund Check ($M)</span><b id="v_chk"></b></div><input id="fund_check_m" type="range" min="0.1" max="20" step="0.1"></label>
    <label class="slider"><div class="row"><span>Exit Scenario Valuation ($M)</span><b id="v_exit"></b></div><input id="exit_val_m" type="range" min="10" max="2000" step="10"></label>
  </div>
  <div class="card">
    <h3 style="margin-top:0">Live Ownership &amp; Return Math</h3>
    <div class="grid" style="grid-template-columns:1fr 1fr; gap:10px;">
      <div><div class="kpi-label">Post-Money</div><div class="kpi" id="k_post"></div></div>
      <div><div class="kpi-label">Founders Left</div><div class="kpi" id="k_founders" style="color:var(--green)"></div></div>
      <div><div class="kpi-label">Your Ownership</div><div class="kpi" id="k_fund" style="color:var(--accent)"></div></div>
      <div><div class="kpi-label">Your Exit / MOIC</div><div class="kpi" id="k_moic" style="color:var(--amber)"></div></div>
    </div>
    <div class="bar" id="bar"></div>
    <div class="legend">
      <span><i class="dot" style="background:var(--green)"></i>Founders</span>
      <span><i class="dot" style="background:var(--accent)"></i>New Round</span>
      <span><i class="dot" style="background:var(--purple)"></i>SAFEs</span>
      <span><i class="dot" style="background:var(--amber)"></i>Option Pool</span>
    </div>
    <table id="tbl"><thead><tr><th>Holder Class</th><th>Ownership %</th><th>Implied Value ($M)</th></tr></thead><tbody></tbody></table>
  </div>
</div>
"""
    js = """
(function(){
  const cfg = JSON.parse(document.getElementById('app-data').textContent || '{}');
  const ids = ['pre_money_m','round_size_m','option_pool_pct','safe_amount_m','safe_cap_m','safe_discount_pct','fund_check_m','exit_val_m'];
  ids.forEach(id => { const el = document.getElementById(id); if (el) el.value = cfg[id]; });
  function num(id){ return parseFloat(document.getElementById(id).value) || 0; }
  function pct(x){ return (Math.max(0, x) * 100).toFixed(1) + '%'; }
  function recalc(){
    const pre = num('pre_money_m'), rnd = num('round_size_m'), poolPct = num('option_pool_pct') / 100;
    const safeAmt = num('safe_amount_m'), safeCap = Math.max(0.5, num('safe_cap_m'));
    const disc = Math.min(0.5, num('safe_discount_pct') / 100);
    const chk = Math.min(rnd, num('fund_check_m')), exitV = num('exit_val_m');
    const post = pre + rnd;
    const effSafeVal = Math.min(safeCap, pre * (1 - disc));
    const safePct = safeAmt > 0 ? Math.min(0.6, (safeAmt / Math.max(0.5, effSafeVal)) * (pre / Math.max(0.5, post))) : 0;
    const invPct = rnd / Math.max(0.5, post);
    const foundersPct = Math.max(0, 1 - invPct - safePct - poolPct);
    const fundPct = rnd > 0 ? invPct * (chk / rnd) : 0;
    const proceeds = exitV * fundPct;
    const moic = chk > 0 ? proceeds / chk : 0;

    document.getElementById('v_pre').textContent = '$' + pre.toFixed(1) + 'M';
    document.getElementById('v_round').textContent = '$' + rnd.toFixed(1) + 'M';
    document.getElementById('v_pool').textContent = (poolPct*100).toFixed(1) + '%';
    document.getElementById('v_safe').textContent = '$' + safeAmt.toFixed(2) + 'M';
    document.getElementById('v_cap').textContent = '$' + safeCap.toFixed(1) + 'M';
    document.getElementById('v_disc').textContent = (disc*100).toFixed(0) + '%';
    document.getElementById('v_chk').textContent = '$' + chk.toFixed(2) + 'M';
    document.getElementById('v_exit').textContent = '$' + exitV.toFixed(0) + 'M';

    document.getElementById('k_post').textContent = '$' + post.toFixed(1) + 'M';
    document.getElementById('k_founders').textContent = pct(foundersPct);
    document.getElementById('k_fund').textContent = pct(fundPct);
    document.getElementById('k_moic').textContent = '$' + proceeds.toFixed(1) + 'M (' + moic.toFixed(1) + 'x)';

    const segs = [
      ['Founders', foundersPct, 'var(--green)'],
      ['New Round Investors', invPct, 'var(--accent)'],
      ['Converted SAFEs', safePct, 'var(--purple)'],
      ['Option Pool', poolPct, 'var(--amber)'],
    ];
    document.getElementById('bar').innerHTML = segs.map(s =>
      `<div style="width:${(s[1]*100).toFixed(2)}%;background:${s[2]}"></div>`
    ).join('');
    document.querySelector('#tbl tbody').innerHTML = segs.map(s =>
      `<tr><td>${s[0]}</td><td>${pct(s[1])}</td><td>$${(post*s[1]).toFixed(2)}M</td></tr>`
    ).join('');
  }
  ids.forEach(id => document.getElementById(id).addEventListener('input', recalc));
  recalc();
})();
"""
    return _page_shell(title, "Interactive SAFE, option-pool, and priced-round dilution simulator", cfg, body, js)


def render_deal_radar_board(title: str = "Deal & Stealth Radar Board", rows: list[dict[str, Any]] | None = None) -> str:
    clean_rows = []
    for r in (rows or []):
        clean_rows.append({
            "name": str(r.get("name") or r.get("canonical_name") or r.get("person_name") or ""),
            "company": str(r.get("company") or r.get("current_company") or r.get("company_hint") or ""),
            "status": str(r.get("status") or r.get("stage") or "watching").lower(),
            "stealth": int(r.get("stealth_score") or 0),
            "pedigree": int(r.get("pedigree_score") or 0),
            "momentum": int(r.get("momentum_score") or 0),
            "relationship": round(float(r.get("relationship_score") or 0.0), 1),
            "summary": str(r.get("summary") or r.get("warmest_path") or "")[:300],
        })
    body = """
<div class="card">
  <div style="display:flex;justify-content:space-between;flex-wrap:wrap;gap:12px;align-items:center;">
    <input id="q" type="search" placeholder="Search founder, company, sector...">
    <div id="count" class="sub"></div>
  </div>
  <div class="chips" id="chips"></div>
  <table>
    <thead><tr>
      <th data-k="name">Founder</th>
      <th data-k="company">Company</th>
      <th data-k="status">Status</th>
      <th data-k="stealth">Stealth</th>
      <th data-k="pedigree">Pedigree</th>
      <th data-k="momentum">Momentum</th>
      <th data-k="relationship">Warmth</th>
    </tr></thead>
    <tbody id="tbody"></tbody>
  </table>
  <div id="drawer" class="drawer" style="display:none"></div>
</div>
"""
    js = """
(function(){
  const rows = JSON.parse(document.getElementById('app-data').textContent || '[]');
  const statuses = ['all', ...Array.from(new Set(rows.map(r => r.status).filter(Boolean)))];
  let curStatus = 'all', sortKey = 'momentum', sortDir = -1;
  const esc = s => String(s||'').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const chipsEl = document.getElementById('chips');
  chipsEl.innerHTML = statuses.map(s => `<button class="chip${s==='all'?' active':''}" data-s="${esc(s)}">${esc(s)}</button>`).join('');
  chipsEl.querySelectorAll('.chip').forEach(btn => btn.addEventListener('click', () => {
    curStatus = btn.dataset.s;
    chipsEl.querySelectorAll('.chip').forEach(b => b.classList.toggle('active', b === btn));
    draw();
  }));
  document.querySelectorAll('th[data-k]').forEach(th => th.addEventListener('click', () => {
    const k = th.dataset.k;
    if (sortKey === k) sortDir *= -1; else { sortKey = k; sortDir = (k==='name'||k==='company'||k==='status') ? 1 : -1; }
    draw();
  }));
  document.getElementById('q').addEventListener('input', draw);
  function draw(){
    const q = (document.getElementById('q').value || '').toLowerCase().trim();
    const list = rows.filter(r => {
      if (curStatus !== 'all' && r.status !== curStatus) return false;
      if (!q) return true;
      return `${r.name} ${r.company} ${r.status} ${r.summary}`.toLowerCase().includes(q);
    }).sort((a,b) => {
      const av = a[sortKey], bv = b[sortKey];
      if (typeof av === 'number' && typeof bv === 'number') return (av - bv) * sortDir;
      return String(av||'').localeCompare(String(bv||'')) * sortDir;
    });
    document.getElementById('count').textContent = `${list.length} of ${rows.length} shown`;
    const tbody = document.getElementById('tbody');
    tbody.innerHTML = list.map((r, i) => `
      <tr class="data-row" data-i="${i}">
        <td><b>${esc(r.name)}</b></td><td>${esc(r.company)}</td>
        <td><span class="badge b-info">${esc(r.status)}</span></td>
        <td>${r.stealth}</td><td>${r.pedigree}</td><td>${r.momentum}</td><td>${r.relationship}</td>
      </tr>`).join('') || '<tr><td colspan="7" class="sub">No matching entries.</td></tr>';
    tbody.querySelectorAll('tr.data-row').forEach(tr => tr.addEventListener('click', () => {
      const r = list[parseInt(tr.dataset.i, 10)];
      const d = document.getElementById('drawer');
      d.style.display = 'block';
      d.innerHTML = `<b>${esc(r.name)}</b> — ${esc(r.company)} <span class="badge b-info">${esc(r.status)}</span><p class="sub" style="margin:8px 0 0">${esc(r.summary || 'No summary notes yet.')}</p>`;
    }));
  }
  draw();
})();
"""
    return _page_shell(title, "Filterable & sortable live pipeline and stealth founder signals", clean_rows, body, js)


def render_partner_prep_brief(
    title: str = "Partner Meeting Prep Brief",
    deals: list[dict[str, Any]] | None = None,
    debates: list[dict[str, Any]] | None = None,
) -> str:
    payload = {"deals": deals or [], "debates": debates or []}
    body = """
<div class="grid" id="kpis" style="margin-bottom:16px"></div>
<h3 style="margin:12px 0">Adversarial Debates &amp; Kill-Questions</h3>
<div class="grid" id="debates"></div>
<h3 style="margin:20px 0 12px">Active Deal Pipeline</h3>
<div class="grid" id="deals"></div>
"""
    js = """
(function(){
  const data = JSON.parse(document.getElementById('app-data').textContent || '{}');
  const deals = data.deals || [], debates = data.debates || [];
  const esc = s => String(s||'').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const avgMom = deals.length ? (deals.reduce((a,d)=>a+(Number(d.momentum_score)||0),0)/deals.length).toFixed(0) : '0';
  document.getElementById('kpis').innerHTML = [
    ['Tracked Deals', deals.length, 'var(--accent)'],
    ['Debate Memos', debates.length, 'var(--purple)'],
    ['Avg Momentum', avgMom, 'var(--green)'],
  ].map(k => `<div class="card"><div class="kpi-label">${esc(k[0])}</div><div class="kpi" style="color:${k[2]}">${esc(k[1])}</div></div>`).join('');
  document.getElementById('debates').innerHTML = debates.map(db => {
    const bull = Number(db.bull_score)||50, bear = Number(db.bear_score)||50;
    const total = Math.max(1, bull + bear);
    const claims = (db.claims_audit||[]).map(c => {
      const cls = c.status==='Verified'?'b-ok':(c.status==='Contradicted'?'b-bad':'b-warn');
      return `<li style="margin:4px 0"><span class="badge ${cls}">${esc(c.status)}</span> ${esc(c.claim)}</li>`;
    }).join('');
    const kqs = (db.kill_questions||[]).map(q => `<li style="margin:4px 0">${esc(q)}</li>`).join('');
    return `<div class="card">
      <div style="display:flex;justify-content:space-between;gap:8px"><b>${esc(db.subject)}</b><span class="badge b-info">${esc(db.verdict)}</span></div>
      <div class="sub" style="margin-top:6px">Bull ${bull} vs Bear ${bear}</div>
      <div class="meter"><div style="width:${(bull/total*100).toFixed(1)}%;background:var(--green)"></div><div style="width:${(bear/total*100).toFixed(1)}%;background:var(--red)"></div></div>
      <details><summary>Claims Audit &amp; 5 Kill-Questions</summary><ul style="padding-left:18px;font-size:12px">${claims}</ul><ol style="padding-left:18px;font-size:12px;color:var(--amber)">${kqs}</ol></details>
    </div>`;
  }).join('') || '<div class="card sub">No adversarial debate reports generated yet.</div>';
  document.getElementById('deals').innerHTML = deals.map(d => `
    <div class="card">
      <div style="display:flex;justify-content:space-between"><b>${esc(d.canonical_name||d.name||'')}</b><span class="badge b-info">${esc(d.status||'watching')}</span></div>
      <div class="sub">${esc(d.current_company||d.company||'')}</div>
      <div class="sub" style="margin-top:8px">Pedigree: <b>${esc(d.pedigree_score||0)}</b> • Momentum: <b>${esc(d.momentum_score||0)}</b></div>
    </div>`).join('') || '<div class="card sub">No active deals loaded yet.</div>';
})();
"""
    return _page_shell(title, "Interactive partner briefing with debate meters & kill-questions", payload, body, js)


def render_comparison_matrix(title: str = "Decision Comparison Matrix", data: dict[str, Any] | None = None) -> str:
    payload = data if isinstance(data, dict) else {}
    criteria = list(payload.get("criteria") or [
        {"key": "cost", "label": "Cost / Value", "weight": 8},
        {"key": "quality", "label": "Quality", "weight": 7},
        {"key": "location", "label": "Convenience", "weight": 6},
    ])
    options = list(payload.get("options") or [
        {"name": "Option A", "scores": {"cost": 8, "quality": 7, "location": 9}, "note": "Balanced choice"},
        {"name": "Option B", "scores": {"cost": 6, "quality": 9, "location": 7}, "note": "Higher quality tier"},
    ])
    cfg = {"criteria": criteria, "options": options}
    body = """
<div class="grid" style="grid-template-columns: 0.9fr 1.3fr;">
  <div class="card">
    <h3 style="margin-top:0">Criterion Weights</h3>
    <div id="weights"></div>
  </div>
  <div class="card">
    <div style="display:flex;justify-content:space-between;align-items:center">
      <h3 style="margin:0">Ranked Options</h3>
      <span class="badge b-ok" id="winner"></span>
    </div>
    <table><thead><tr id="thead"></tr></thead><tbody id="tbody"></tbody></table>
  </div>
</div>
"""
    js = """
(function(){
  const cfg = JSON.parse(document.getElementById('app-data').textContent || '{}');
  const criteria = cfg.criteria || [], options = cfg.options || [];
  const esc = s => String(s||'').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const weights = {};
  criteria.forEach(c => { weights[c.key] = Number(c.weight ?? 5); });
  document.getElementById('weights').innerHTML = criteria.map(c =>
    `<label class="slider"><div class="row"><span>${esc(c.label)}</span><b id="w_${esc(c.key)}">${weights[c.key]}</b></div><input data-k="${esc(c.key)}" type="range" min="0" max="10" step="1" value="${weights[c.key]}"></label>`
  ).join('');
  document.getElementById('thead').innerHTML = '<th>Rank</th><th>Option</th>' + criteria.map(c => `<th>${esc(c.label)}</th>`).join('') + '<th>Score</th>';
  function draw(){
    const wsum = Math.max(1, criteria.reduce((a,c)=>a+(weights[c.key]||0),0));
    const scored = options.map(o => {
      const sc = o.scores || {};
      const tot = criteria.reduce((a,c)=>a+(Number(sc[c.key])||0)*(weights[c.key]||0),0) / wsum * 10;
      return {o, tot};
    }).sort((a,b)=>b.tot-a.tot);
    document.getElementById('winner').textContent = scored.length ? '#1 ' + scored[0].o.name : '—';
    document.getElementById('tbody').innerHTML = scored.map((r,i) => `
      <tr>
        <td><b>#${i+1}</b></td>
        <td><b>${esc(r.o.name)}</b><div class="sub">${esc(r.o.note||'')}</div></td>
        ${criteria.map(c => `<td>${esc((r.o.scores||{})[c.key] ?? 0)}/10</td>`).join('')}
        <td><b style="color:${i===0?'var(--green)':'var(--accent)'}">${r.tot.toFixed(1)}</b></td>
      </tr>`).join('');
  }
  document.querySelectorAll('#weights input[type=range]').forEach(el => el.addEventListener('input', () => {
    weights[el.dataset.k] = Number(el.value)||0;
    document.getElementById('w_' + el.dataset.k).textContent = weights[el.dataset.k];
    draw();
  }));
  draw();
})();
"""
    return _page_shell(title, "Interactive weighted decision matrix — drag sliders to re-rank live", cfg, body, js)


def render_trip_budget_planner(title: str = "Trip & Budget Planner", data: dict[str, Any] | None = None) -> str:
    p = data if isinstance(data, dict) else {}
    cfg = {
        "budget_cap": float(p.get("budget_cap", 3500)),
        "currency": str(p.get("currency") or "$"),
        "flights": float(p.get("flights", 950)),
        "hotel_per_night": float(p.get("hotel_per_night", 220)),
        "nights": int(p.get("nights", 5)),
        "daily_food": float(p.get("daily_food", 90)),
        "daily_transit": float(p.get("daily_transit", 40)),
        "activities": list(p.get("activities") or [
            {"name": "Guided walking tour", "cost": 120, "included": True},
            {"name": "Museum pass", "cost": 65, "included": True},
            {"name": "Day trip train", "cost": 180, "included": False},
        ]),
    }
    body = """
<div class="grid" style="grid-template-columns: 1.05fr 1fr;">
  <div class="card">
    <h3 style="margin-top:0">Trip Controls</h3>
    <label class="slider"><div class="row"><span>Flights</span><b id="v_flights"></b></div><input id="flights" type="range" min="100" max="6000" step="50"></label>
    <label class="slider"><div class="row"><span>Hotel / night</span><b id="v_hotel"></b></div><input id="hotel_per_night" type="range" min="50" max="1200" step="10"></label>
    <label class="slider"><div class="row"><span>Nights</span><b id="v_nights"></b></div><input id="nights" type="range" min="1" max="21" step="1"></label>
    <label class="slider"><div class="row"><span>Food / day</span><b id="v_food"></b></div><input id="daily_food" type="range" min="15" max="400" step="5"></label>
    <label class="slider"><div class="row"><span>Transit / day</span><b id="v_transit"></b></div><input id="daily_transit" type="range" min="0" max="200" step="5"></label>
    <div id="acts" style="margin-top:12px"></div>
  </div>
  <div class="card">
    <h3 style="margin-top:0">Live Budget Breakdown</h3>
    <div class="grid" style="grid-template-columns:1fr 1fr; gap:10px;">
      <div><div class="kpi-label">Total Cost</div><div class="kpi" id="k_tot"></div></div>
      <div><div class="kpi-label">Remaining</div><div class="kpi" id="k_rem"></div></div>
    </div>
    <div class="bar" id="bar"></div>
    <div class="legend">
      <span><i class="dot" style="background:var(--accent)"></i>Flights</span>
      <span><i class="dot" style="background:var(--purple)"></i>Lodging</span>
      <span><i class="dot" style="background:var(--green)"></i>Food &amp; Transit</span>
      <span><i class="dot" style="background:var(--amber)"></i>Activities</span>
    </div>
    <table style="margin-top:12px"><thead><tr><th>Category</th><th>Amount</th></tr></thead><tbody id="tbody"></tbody></table>
  </div>
</div>
"""
    js = """
(function(){
  const cfg = JSON.parse(document.getElementById('app-data').textContent || '{}');
  const cur = cfg.currency || '$';
  const esc = s => String(s||'').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const ids = ['flights','hotel_per_night','nights','daily_food','daily_transit'];
  ids.forEach(id => { document.getElementById(id).value = cfg[id]; });
  const acts = (cfg.activities || []).map(a => ({name: a.name, cost: Number(a.cost)||0, included: Boolean(a.included)}));
  document.getElementById('acts').innerHTML = '<b>Optional Activities</b>' + acts.map((a,i) =>
    `<label style="display:flex;justify-content:space-between;margin-top:6px;cursor:pointer"><span><input type="checkbox" data-i="${i}"${a.included?' checked':''}> ${esc(a.name)}</span><span>${esc(cur)}${a.cost}</span></label>`
  ).join('');
  document.querySelectorAll('#acts input[type=checkbox]').forEach(cb => cb.addEventListener('change', () => {
    acts[Number(cb.dataset.i)].included = cb.checked; recalc();
  }));
  function recalc(){
    const fl = Number(document.getElementById('flights').value)||0;
    const hpn = Number(document.getElementById('hotel_per_night').value)||0;
    const nights = Number(document.getElementById('nights').value)||1;
    const food = Number(document.getElementById('daily_food').value)||0;
    const tr = Number(document.getElementById('daily_transit').value)||0;
    const lodg = hpn * nights, ft = (food + tr) * nights;
    const actSum = acts.filter(a=>a.included).reduce((s,a)=>s+a.cost,0);
    const total = fl + lodg + ft + actSum;
    const rem = Number(cfg.budget_cap||0) - total;
    document.getElementById('v_flights').textContent = cur + fl.toFixed(0);
    document.getElementById('v_hotel').textContent = cur + hpn.toFixed(0);
    document.getElementById('v_nights').textContent = String(nights);
    document.getElementById('v_food').textContent = cur + food.toFixed(0);
    document.getElementById('v_transit').textContent = cur + tr.toFixed(0);
    document.getElementById('k_tot').textContent = cur + total.toFixed(0);
    const remEl = document.getElementById('k_rem');
    remEl.textContent = (rem >= 0 ? cur : '-' + cur) + Math.abs(rem).toFixed(0);
    remEl.style.color = rem >= 0 ? 'var(--green)' : 'var(--red)';
    const denom = Math.max(1, total);
    const segs = [['Flights', fl, 'var(--accent)'], ['Lodging', lodg, 'var(--purple)'], ['Food & Transit', ft, 'var(--green)'], ['Activities', actSum, 'var(--amber)']];
    document.getElementById('bar').innerHTML = segs.map(s=>`<div style="width:${(s[1]/denom*100).toFixed(1)}%;background:${s[2]}"></div>`).join('');
    document.getElementById('tbody').innerHTML = segs.map(s=>`<tr><td>${s[0]}</td><td>${esc(cur)}${s[1].toFixed(0)}</td></tr>`).join('');
  }
  ids.forEach(id => document.getElementById(id).addEventListener('input', recalc));
  recalc();
})();
"""
    return _page_shell(title, "Interactive trip cost simulator with live budget cap tracking", cfg, body, js)


def render_expense_visualizer(title: str = "Subscriptions & Expense Visualizer", data: dict[str, Any] | list[dict[str, Any]] | None = None) -> str:
    items = data if isinstance(data, list) else (list((data or {}).get("items") or []) if isinstance(data, dict) else [])
    if not items:
        items = [
            {"name": "Cloud Storage", "category": "Software", "monthly": 12.0},
            {"name": "Streaming Bundle", "category": "Media", "monthly": 24.0},
            {"name": "Gym Membership", "category": "Health", "monthly": 65.0},
        ]
    currency = str((data or {}).get("currency") if isinstance(data, dict) else "$") or "$"
    cfg = {"currency": currency, "items": items}
    body = """
<div class="grid" style="margin-bottom:14px">
  <div class="card"><div class="kpi-label">Active Monthly</div><div class="kpi" id="k_mo" style="color:var(--accent)"></div></div>
  <div class="card"><div class="kpi-label">Active Annual</div><div class="kpi" id="k_yr"></div></div>
  <div class="card"><div class="kpi-label">Annual Savings</div><div class="kpi" id="k_save" style="color:var(--green)"></div></div>
</div>
<div class="card">
  <div style="display:flex;justify-content:space-between;flex-wrap:wrap;gap:10px;align-items:center">
    <input id="q" type="search" placeholder="Filter expenses...">
    <div class="chips" id="chips" style="margin:0"></div>
  </div>
  <table><thead><tr><th>Keep</th><th>Service</th><th>Category</th><th>Monthly</th><th>Annual</th></tr></thead><tbody id="tbody"></tbody></table>
</div>
"""
    js = """
(function(){
  const cfg = JSON.parse(document.getElementById('app-data').textContent || '{}');
  const cur = cfg.currency || '$';
  const esc = s => String(s||'').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const items = (cfg.items || []).map(x => ({name: x.name, category: x.category||'Other', monthly: Number(x.monthly)||0, keep: x.keep !== false}));
  const cats = ['all', ...Array.from(new Set(items.map(i=>i.category)))];
  let curCat = 'all';
  const chipsEl = document.getElementById('chips');
  chipsEl.innerHTML = cats.map(c=>`<button class="chip${c==='all'?' active':''}" data-c="${esc(c)}">${esc(c)}</button>`).join('');
  chipsEl.querySelectorAll('.chip').forEach(b=>b.addEventListener('click',()=>{curCat=b.dataset.c; chipsEl.querySelectorAll('.chip').forEach(x=>x.classList.toggle('active',x===b)); draw();}));
  document.getElementById('q').addEventListener('input', draw);
  function draw(){
    const mo = items.filter(i=>i.keep).reduce((a,i)=>a+i.monthly,0);
    const saved = items.filter(i=>!i.keep).reduce((a,i)=>a+i.monthly,0) * 12;
    document.getElementById('k_mo').textContent = cur + mo.toFixed(0);
    document.getElementById('k_yr').textContent = cur + (mo*12).toFixed(0);
    document.getElementById('k_save').textContent = cur + saved.toFixed(0);
    const q = (document.getElementById('q').value||'').toLowerCase().trim();
    const list = items.filter(i=>(curCat==='all'||i.category===curCat)&&(!q||`${i.name} ${i.category}`.toLowerCase().includes(q)));
    const tb = document.getElementById('tbody');
    tb.innerHTML = list.map(i=>{
      const idx = items.indexOf(i);
      return `<tr style="opacity:${i.keep?1:0.5}"><td><input type="checkbox" data-i="${idx}"${i.keep?' checked':''}></td><td><b>${esc(i.name)}</b></td><td><span class="badge b-info">${esc(i.category)}</span></td><td>${esc(cur)}${i.monthly.toFixed(2)}</td><td>${esc(cur)}${(i.monthly*12).toFixed(0)}</td></tr>`;
    }).join('');
    tb.querySelectorAll('input[type=checkbox]').forEach(cb=>cb.addEventListener('change',()=>{items[Number(cb.dataset.i)].keep = cb.checked; draw();}));
  }
  draw();
})();
"""
    return _page_shell(title, "Toggle recurring charges to model instant monthly & annual savings", cfg, body, js)


def render_document_audit_board(title: str = "Cross-Document Truth Audit", data: dict[str, Any] | None = None) -> str:
    rep = data if isinstance(data, dict) else {}
    body = """
<div class="grid" style="margin-bottom:14px">
  <div class="card"><div class="kpi-label">Trust Score</div><div class="kpi" id="k_trust"></div></div>
  <div class="card"><div class="kpi-label">Contradictions</div><div class="kpi" id="k_bad" style="color:var(--red)"></div></div>
  <div class="card"><div class="kpi-label">Corroborated</div><div class="kpi" id="k_ok" style="color:var(--green)"></div></div>
</div>
<div class="card">
  <div class="chips" id="chips"></div>
  <table><thead><tr><th>Status</th><th>Metric / Date</th><th>Delta</th><th>Source Citations</th></tr></thead><tbody id="tbody"></tbody></table>
</div>
"""
    js = """
(function(){
  const rep = JSON.parse(document.getElementById('app-data').textContent || '{}');
  const esc = s => String(s||'').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const rows = [
    ...(rep.contradictions||[]).map(x=>({...x, status:'Contradicted'})),
    ...(rep.corroborated||[]).map(x=>({...x, status:'Corroborated'})),
    ...(rep.single_source||[]).map(x=>({...x, status:'Single-Source'})),
  ];
  const score = Number(rep.trust_score ?? 70);
  const tsEl = document.getElementById('k_trust');
  tsEl.textContent = score + '/100';
  tsEl.style.color = score >= 80 ? 'var(--green)' : (score >= 50 ? 'var(--amber)' : 'var(--red)');
  document.getElementById('k_bad').textContent = String((rep.contradictions||[]).length);
  document.getElementById('k_ok').textContent = String((rep.corroborated||[]).length);
  const filters = ['All', 'Contradicted', 'Corroborated', 'Single-Source'];
  let cur = 'All';
  const chipsEl = document.getElementById('chips');
  chipsEl.innerHTML = filters.map(f=>`<button class="chip${f==='All'?' active':''}" data-f="${esc(f)}">${esc(f)}</button>`).join('');
  chipsEl.querySelectorAll('.chip').forEach(b=>b.addEventListener('click',()=>{cur=b.dataset.f; chipsEl.querySelectorAll('.chip').forEach(x=>x.classList.toggle('active',x===b)); draw();}));
  function draw(){
    const list = rows.filter(r=>cur==='All'||r.status===cur);
    document.getElementById('tbody').innerHTML = list.map(r=>{
      const cls = r.status==='Contradicted'?'b-bad':(r.status==='Corroborated'?'b-ok':'b-warn');
      const cites = (r.sources||[]).map(s=>`${esc(s.source)} (${esc(s.location)}): <b>${esc(s.raw)}</b>`).join(' <br> ');
      return `<tr><td><span class="badge ${cls}">${esc(r.status)}</span></td><td><b>${esc(r.metric)}</b></td><td>${esc(r.delta_pct ?? 0)}%</td><td>${cites}</td></tr>`;
    }).join('') || '<tr><td colspan="4" class="sub">No claims in this category.</td></tr>';
  }
  draw();
})();
"""
    return _page_shell(title, "Side-by-side verified facts vs contradictions with exact citations", rep, body, js)


class LivingMicroAppEngine:
    """Builds zero-exfil single-file interactive HTML micro-apps stored on the Shelf."""

    def __init__(
        self,
        journal: Journal,
        *,
        shelf: Any = None,
        founder_graph: Any = None,
        stealth_radar: Any = None,
        debate_engine: Any = None,
        doc_auditor: Any = None,
        canvas_sink: Any = None,
        send_file: Any = None,
        now: Callable[[], datetime] = datetime.now,
    ):
        self._journal = journal
        self._shelf = shelf
        self._founder_graph = founder_graph
        self._stealth_radar = stealth_radar
        self._debate_engine = debate_engine
        self._doc_auditor = doc_auditor
        self._canvas_sink = canvas_sink
        self._send_file = send_file
        self._now = now

    def _collect_radar_rows(self) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        if self._founder_graph is not None and hasattr(self._founder_graph, "export_rows"):
            try:
                rows.extend(self._founder_graph.export_rows(limit=80) or [])
            except Exception:
                pass
        if self._stealth_radar is not None and hasattr(self._stealth_radar, "feed"):
            try:
                for sr in self._stealth_radar.feed(limit=40) or []:
                    rows.append({
                        "name": sr.get("person_name", ""),
                        "company": sr.get("company_hint", ""),
                        "status": sr.get("stage", "stealth"),
                        "stealth_score": sr.get("stealth_score", 0),
                        "pedigree_score": 0,
                        "momentum_score": sr.get("stealth_score", 0),
                        "relationship_score": 0.0,
                        "summary": sr.get("summary", ""),
                    })
            except Exception:
                pass
        return rows

    async def build(
        self,
        kind: str,
        title: str = "",
        data: Any = None,
        *,
        publish_to_canvas: bool = True,
        deliver_file: bool = False,
    ) -> dict[str, Any]:
        k = str(kind or "").strip().lower()
        if k not in SUPPORTED_KINDS:
            raise ValueError(f"Unsupported micro-app kind {k!r}. Use one of: {', '.join(SUPPORTED_KINDS)}.")

        if k == "cap_table_lab":
            app_title = title or "Cap-Table & Dilution Lab"
            html_doc = render_cap_table_lab(app_title, data if isinstance(data, dict) else None)
        elif k == "deal_radar_board":
            app_title = title or "Deal & Stealth Radar Board"
            rows = data if isinstance(data, list) else self._collect_radar_rows()
            html_doc = render_deal_radar_board(app_title, rows)
        elif k == "comparison_matrix":
            app_title = title or "Decision Comparison Matrix"
            html_doc = render_comparison_matrix(app_title, data if isinstance(data, dict) else None)
        elif k == "trip_budget_planner":
            app_title = title or "Trip & Budget Planner"
            html_doc = render_trip_budget_planner(app_title, data if isinstance(data, dict) else None)
        elif k == "expense_visualizer":
            app_title = title or "Subscriptions & Expense Visualizer"
            html_doc = render_expense_visualizer(app_title, data)
        elif k == "document_audit_board":
            app_title = title or "Cross-Document Truth Audit"
            rep_data = data if isinstance(data, dict) else None
            if rep_data is None and self._doc_auditor is not None and hasattr(self._doc_auditor, "recent_audits"):
                try:
                    rec = self._doc_auditor.recent_audits(limit=1) or []
                    rep_data = rec[0] if rec else {}
                except Exception:
                    rep_data = {}
            html_doc = render_document_audit_board(app_title, rep_data)
        else:
            app_title = title or "Partner Meeting Prep Brief"
            deals = (data.get("deals") if isinstance(data, dict) else None)
            if deals is None and self._founder_graph is not None and hasattr(self._founder_graph, "export_rows"):
                try:
                    deals = self._founder_graph.export_rows(limit=24) or []
                except Exception:
                    deals = []
            debates = (data.get("debates") if isinstance(data, dict) else None)
            if debates is None and self._debate_engine is not None and hasattr(self._debate_engine, "recent_reports"):
                try:
                    debates = self._debate_engine.recent_reports(limit=12) or []
                except Exception:
                    debates = []
            html_doc = render_partner_prep_brief(app_title, deals or [], debates or [])

        # Strict CSP verification: zero external resources allowed.
        _, _, outside = read_html(html_doc)
        if outside != 0:
            raise RuntimeError(f"Micro-app HTML unexpectedly referenced {outside} external resource(s).")

        raw_bytes = html_doc.encode("utf-8")
        safe_slug = re.sub(r"[^a-z0-9]+", "_", app_title.lower()).strip("_")[:36] or k
        filename = f"{safe_slug}.html"
        file_id = ""
        if self._shelf is not None:
            entry = self._shelf.add(raw_bytes, filename, "text/html", len(raw_bytes), source="microapp", origin=k)
            if entry is not None:
                file_id = str(entry.get("id") or "")
                if deliver_file and self._send_file is not None:
                    try:
                        await self._send_file(entry)
                    except Exception:
                        pass
        if publish_to_canvas and self._canvas_sink is not None:
            try:
                await self._canvas_sink(app_title, html_doc)
            except Exception:
                pass
        self._journal.write("microapp", action="build", app_kind=k, bytes=len(raw_bytes), file_id=file_id)
        return {
            "file_id": file_id,
            "filename": filename,
            "kind": k,
            "title": app_title,
            "bytes": len(raw_bytes),
            "outside_resources": outside,
            "html": html_doc,
            "next_step": "Call `page_publish(file=..., title=...)` to publish at a private `/p/<id>` link (owner-gated).",
        }

    def register_into(self, registry: CapabilityRegistry) -> None:
        async def _build(args: dict[str, Any]) -> dict[str, Any]:
            try:
                res = await self.build(
                    str(args.get("kind") or ""),
                    title=str(args.get("title") or ""),
                    data=args.get("data"),
                    publish_to_canvas=bool(args.get("publish_to_canvas", True)),
                    deliver_file=bool(args.get("deliver_file", False)),
                )
            except (ValueError, RuntimeError) as exc:
                return _err(str(exc))
            return _ok(
                f"Built interactive micro-app `{res['title']}` ({res['kind']}, {res['bytes']} bytes, zero external resources).\n"
                f"Kept file id: `{res['file_id'] or 'none'}` ({res['filename']}).\n"
                f"{res['next_step']}"
            )

        registry.register(CapabilitySpec(
            name="build_living_microapp",
            description=(
                "Generate a self-contained, zero-exfil interactive HTML micro-app "
                "(`comparison_matrix`, `trip_budget_planner`, `expense_visualizer`, `document_audit_board`, "
                "`cap_table_lab`, `deal_radar_board`, or `partner_prep_brief`), save it as a kept HTML file, "
                "and render it in the Web Canvas. Call `page_publish` afterward if the owner wants a `/p/<id>` link."
            ),
            schema={
                "type": "object",
                "properties": {
                    "kind": {"type": "string", "enum": list(SUPPORTED_KINDS)},
                    "title": {"type": "string"},
                    "data": {"description": "Optional JSON object/array overriding auto-populated live graph data."},
                    "publish_to_canvas": {"type": "boolean"},
                    "deliver_file": {"type": "boolean"},
                },
                "required": ["kind"],
            },
            handler=_build,
            risk=CHANGE,
            decide=ALLOW,
            describe=lambda a: f"Build interactive micro-app `{a.get('kind', '')}`",
        ))
