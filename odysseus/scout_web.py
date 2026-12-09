"""Odysseus Scout Web Dashboard (`/app/scout`) and JSON/CSV APIs.

Serves a zero-build, dark-mode Harmonic-alternative UI behind Odysseus's Door and
`WebAppChannel`'s fail-closed authentication, plus an optional standalone local server:
  python -m odysseus.scout_web --port 8085 --data-dir var
"""
from __future__ import annotations

import asyncio
import json
import os
from typing import Any, Callable

SCOUT_SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
        "connect-src 'self'; img-src 'self' data: blob:; frame-ancestors 'none'; base-uri 'none'"
    ),
}

SCOUT_HTML = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="theme-color" content="#0b0e14">
<title>Odysseus Scout — Builder Intelligence</title>
<style>
  :root {
    --bg:#0b0e14; --panel:#121824; --panel2:#171f2e; --border:#243044;
    --text:#e6edf7; --muted:#8b9bb4; --accent:#5b8cff; --ok:#22c55e;
    --warn:#f59e0b; --bad:#ef4444; --chip:#1a2334;
  }
  * { box-sizing:border-box; }
  body { margin:0; font:14px/1.45 system-ui,-apple-system,Segoe UI,Roboto,sans-serif; background:var(--bg); color:var(--text); min-height:100dvh; display:flex; flex-direction:column; }
  header { display:flex; align-items:center; justify-content:space-between; gap:12px; padding:11px 18px; background:var(--panel); border-bottom:1px solid var(--border); flex-wrap:wrap; }
  .brand { display:flex; align-items:center; gap:9px; font-weight:700; font-size:16px; }
  .dot { width:9px; height:9px; border-radius:50%; background:var(--accent); box-shadow:0 0 12px var(--accent); }
  .hdr-acts { display:flex; gap:8px; align-items:center; flex-wrap:wrap; }
  .btn { padding:7px 12px; border-radius:8px; border:1px solid var(--border); background:#1c2536; color:var(--text); cursor:pointer; font-size:13px; font-weight:600; text-decoration:none; display:inline-flex; align-items:center; gap:5px; }
  .btn:hover { border-color:var(--accent); }
  .btn.pri { background:var(--accent); border-color:var(--accent); color:#fff; }
  .btn.ok { background:#14532d; border-color:#166534; color:#dcfce7; }
  .btn.bad { background:#450a0a; border-color:#7f1d1d; color:#fecaca; }
  #loginGate { margin:auto; width:min(380px,92vw); background:var(--panel); border:1px solid var(--border); border-radius:14px; padding:24px; display:none; flex-direction:column; gap:12px; }
  #loginGate input { padding:10px 12px; border-radius:8px; border:1px solid var(--border); background:var(--bg); color:var(--text); font-size:14px; }
  #appShell { display:none; flex:1; flex-direction:column; min-height:0; }
  .kpis { display:grid; grid-template-columns:repeat(auto-fit,minmax(145px,1fr)); gap:10px; padding:12px 18px; background:#0e131d; border-bottom:1px solid var(--border); }
  .kpi { background:var(--panel); border:1px solid var(--border); border-radius:10px; padding:10px 12px; }
  .kpi .lbl { font-size:11px; color:var(--muted); text-transform:uppercase; letter-spacing:0.05em; }
  .kpi .val { font-size:20px; font-weight:700; margin-top:2px; }
  .workspace { display:flex; flex:1; min-height:0; }
  aside.sidebar { width:260px; border-right:1px solid var(--border); background:#0f141f; padding:14px; display:flex; flex-direction:column; gap:14px; overflow-y:auto; }
  .sec-title { font-size:11px; font-weight:700; text-transform:uppercase; letter-spacing:0.06em; color:#93c5fd; display:flex; justify-content:space-between; align-items:center; }
  .thesis-item { padding:8px 10px; border-radius:8px; border:1px solid var(--border); background:var(--panel); cursor:pointer; font-size:13px; display:flex; flex-direction:column; gap:2px; }
  .thesis-item.active { border-color:var(--accent); background:#172238; }
  .thesis-sub { font-size:11px; color:var(--muted); }
  main.content { flex:1; display:flex; flex-direction:column; min-width:0; padding:14px 18px; gap:12px; overflow-y:auto; }
  .search-row { display:flex; gap:8px; flex-wrap:wrap; align-items:center; }
  .search-row input[type=text] { flex:1; min-width:220px; padding:10px 13px; border-radius:9px; border:1px solid var(--border); background:var(--panel); color:var(--text); font-size:14px; }
  select { padding:9px 10px; border-radius:8px; border:1px solid var(--border); background:var(--panel); color:var(--text); font-size:13px; }
  .tabs { display:flex; gap:6px; border-bottom:1px solid var(--border); padding-bottom:8px; flex-wrap:wrap; }
  .tab { padding:6px 12px; border-radius:8px; cursor:pointer; font-size:13px; font-weight:600; color:var(--muted); border:1px solid transparent; background:transparent; }
  .tab.active { color:#fff; background:var(--panel2); border-color:var(--border); }
  .feed { display:grid; grid-template-columns:repeat(auto-fill,minmax(320px,1fr)); gap:12px; }
  .card { background:var(--panel); border:1px solid var(--border); border-radius:12px; padding:14px; display:flex; flex-direction:column; gap:8px; cursor:pointer; transition:border-color 0.15s; }
  .card:hover { border-color:var(--accent); }
  .card-top { display:flex; justify-content:space-between; align-items:flex-start; gap:8px; }
  .card-name { font-size:15px; font-weight:700; color:#f1f5f9; }
  .score-pill { padding:3px 9px; border-radius:999px; font-size:12px; font-weight:700; background:#1e3a8a; color:#dbeafe; white-space:nowrap; }
  .score-pill.brk { background:#14532d; color:#bbf7d0; }
  .chips { display:flex; gap:5px; flex-wrap:wrap; }
  .chip { font-size:11px; padding:2px 8px; border-radius:999px; background:var(--chip); border:1px solid var(--border); color:#93c5fd; }
  .chip.brk { color:#86efac; border-color:#166534; }
  .liner { font-size:13px; color:#cbd5e1; }
  .why { font-size:12px; color:var(--muted); }
  .bars { display:grid; grid-template-columns:repeat(4,1fr); gap:6px; margin-top:2px; }
  .bar-box { background:#0b0e14; border-radius:6px; padding:4px 6px; font-size:10px; color:var(--muted); }
  .bar-fill { height:3px; background:var(--accent); border-radius:3px; margin-top:3px; }
  #drawer { position:fixed; top:0; right:-480px; width:min(460px,96vw); height:100dvh; background:var(--panel); border-left:1px solid var(--border); z-index:40; transition:right 0.2s ease; display:flex; flex-direction:column; padding:16px; gap:12px; overflow-y:auto; box-shadow:-12px 0 36px rgba(0,0,0,0.5); }
  #drawer.open { right:0; }
  .drawer-sec { background:#0f141e; border:1px solid var(--border); border-radius:10px; padding:11px; display:flex; flex-direction:column; gap:6px; }
  .sig-row { font-size:12px; border-left:2px solid var(--accent); padding-left:8px; }
  .modal-bg { display:none; position:fixed; inset:0; background:rgba(5,8,14,0.75); z-index:50; align-items:center; justify-content:center; padding:16px; }
  .modal-bg.open { display:flex; }
  .modal { width:min(440px,100%); background:var(--panel); border:1px solid var(--border); border-radius:14px; padding:18px; display:flex; flex-direction:column; gap:10px; }
  .modal input, .modal textarea { padding:9px 11px; border-radius:8px; border:1px solid var(--border); background:var(--bg); color:var(--text); font:13px/1.4 inherit; width:100%; }
  #toast { position:fixed; bottom:16px; right:16px; background:#1e293b; border:1px solid var(--accent); color:#fff; padding:9px 14px; border-radius:9px; font-size:13px; display:none; z-index:60; }
  @media (max-width:860px) { aside.sidebar { display:none; } }
</style>
</head>
<body>
<header>
  <div class="brand"><span class="dot"></span>Odysseus Scout <span style="font-size:12px;color:var(--muted);font-weight:500">Builder-First Intelligence</span></div>
  <div class="hdr-acts">
    <a class="btn" href="/app">Chat</a>
    <button id="syncBtn" class="btn pri" type="button">Sync Signals</button>
    <a class="btn" href="/app/api/scout/export.csv">Export CSV</a>
  </div>
</header>

<div id="loginGate">
  <h2 style="margin:0;font-size:17px">Sign in to Odysseus Scout</h2>
  <p style="margin:0;color:var(--muted);font-size:13px">Enter your <code>ODYSSEUS_WEB_TOKEN</code> to unlock Scout.</p>
  <input id="tokInput" type="password" placeholder="Access token" autocomplete="current-password">
  <button id="tokBtn" class="btn pri" type="button">Sign in</button>
  <div id="tokErr" style="color:#fca5a5;font-size:12px"></div>
</div>

<div id="appShell">
  <div class="kpis">
    <div class="kpi"><div class="lbl">Startups Tracked</div><div class="val" id="kTotal">0</div></div>
    <div class="kpi"><div class="lbl">Breakouts</div><div class="val" id="kBreakouts" style="color:#86efac">0</div></div>
    <div class="kpi"><div class="lbl">Builders Indexed</div><div class="val" id="kBuilders">0</div></div>
    <div class="kpi"><div class="lbl">Live Signals</div><div class="val" id="kSignals">0</div></div>
    <div class="kpi"><div class="lbl">Active Theses</div><div class="val" id="kTheses">0</div></div>
  </div>

  <div class="workspace">
    <aside class="sidebar">
      <div class="sec-title"><span>Saved Theses</span><button id="newThesisBtn" class="btn" style="padding:3px 8px;font-size:11px" type="button">+ New</button></div>
      <div id="thesesList" style="display:flex;flex-direction:column;gap:7px"></div>
      <div class="sec-title" style="margin-top:8px">Signal Sources</div>
      <div id="sourceStats" style="display:flex;flex-direction:column;gap:5px;font-size:12px;color:var(--muted)"></div>
    </aside>

    <main class="content">
      <div class="search-row">
        <input id="qInput" type="text" placeholder="Search builders, repos, thesis (e.g. 'voice agents rust', 'ex-DeepMind robotics')...">
        <label style="display:flex;align-items:center;gap:5px;font-size:12px;color:var(--muted)">
          <input id="liveChk" type="checkbox" checked> Live Fan-Out
        </label>
        <select id="srcFilter">
          <option value="">All Sources</option>
          <option value="GitHub">GitHub</option>
          <option value="Show HN">Show HN</option>
          <option value="HuggingFace">HuggingFace</option>
          <option value="arXiv">arXiv</option>
          <option value="SEC Form D">SEC Form D</option>
          <option value="YC">YC</option>
          <option value="Peak XV Surge">Surge</option>
        </select>
        <select id="sortSel">
          <option value="score">Sort: Conviction</option>
          <option value="velocity">Sort: Velocity</option>
          <option value="convergence">Sort: Convergence</option>
          <option value="recent">Sort: Recent</option>
        </select>
        <button id="searchBtn" class="btn pri" type="button">Scout</button>
      </div>

      <div class="tabs">
        <button class="tab active" data-view="feed" type="button">Signal Feed</button>
        <button class="tab" data-view="breakouts" type="button">Breakout Radar</button>
        <button class="tab" data-view="map" type="button">Market Map</button>
        <button class="tab" data-view="builders" type="button">Builders</button>
      </div>

      <div id="viewContainer"></div>
    </main>
  </div>
</div>

<aside id="drawer">
  <div style="display:flex;justify-content:space-between;align-items:center;gap:8px">
    <strong id="dTitle" style="font-size:17px">Dossier</strong>
    <button id="dClose" class="btn" type="button">Close</button>
  </div>
  <div id="dBody" style="display:flex;flex-direction:column;gap:10px"></div>
</aside>

<div id="thesisModal" class="modal-bg">
  <div class="modal">
    <strong style="font-size:15px">Create Investment Thesis</strong>
    <input id="thName" placeholder="Thesis name (e.g. Autonomous Security Agents)">
    <textarea id="thDesc" rows="2" placeholder="Thesis description"></textarea>
    <input id="thInc" placeholder="Include keywords (comma-separated, e.g. security, agent, zero-trust)">
    <input id="thGeo" placeholder="Geographies (optional, comma-separated, e.g. India, US)">
    <div style="display:flex;justify-content:flex-end;gap:8px">
      <button id="thCancel" class="btn" type="button">Cancel</button>
      <button id="thSave" class="btn pri" type="button">Save & Rescore</button>
    </div>
  </div>
</div>

<div id="toast"></div>

<script>
const state = { view: 'feed', thesis: '', selectedId: '' };

function el(tag, cls, txt) {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  if (txt !== undefined && txt !== null) node.textContent = String(txt);
  return node;
}

function safeHref(url) {
  const s = String(url || '').trim();
  return (s.startsWith('http://') || s.startsWith('https://')) ? s : '';
}

function toast(msg) {
  const t = document.getElementById('toast');
  t.textContent = msg;
  t.style.display = 'block';
  clearTimeout(toast._tm);
  toast._tm = setTimeout(() => { t.style.display = 'none'; }, 3200);
}

async function api(url, opts = {}) {
  const r = await fetch(url, { credentials: 'same-origin', ...opts });
  if (r.status === 401) {
    document.getElementById('appShell').style.display = 'none';
    document.getElementById('loginGate').style.display = 'flex';
    throw new Error('unauthorized');
  }
  return r;
}

async function loadStats() {
  const r = await api('/app/api/scout/stats');
  const d = await r.json();
  document.getElementById('kTotal').textContent = d.counts?.total || 0;
  document.getElementById('kBreakouts').textContent = d.breakouts || 0;
  document.getElementById('kBuilders').textContent = d.builders || 0;
  document.getElementById('kSignals').textContent = d.signals || 0;
  document.getElementById('kTheses').textContent = (d.theses || []).filter(t => t.active).length;

  const thBox = document.getElementById('thesesList');
  thBox.replaceChildren();
  const allItem = el('div', 'thesis-item' + (!state.thesis ? ' active' : ''));
  allItem.appendChild(el('strong', '', 'All Active Theses'));
  allItem.appendChild(el('span', 'thesis-sub', 'Blend across all enabled mandates'));
  allItem.onclick = () => { state.thesis = ''; loadStats(); loadView(); };
  thBox.appendChild(allItem);

  for (const t of (d.theses || [])) {
    const item = el('div', 'thesis-item' + (state.thesis === t.id ? ' active' : ''));
    item.appendChild(el('strong', '', t.name));
    item.appendChild(el('span', 'thesis-sub', (t.include_keywords || []).slice(0, 4).join(', ') || t.description));
    item.onclick = () => { state.thesis = t.id; loadStats(); loadView(); };
    thBox.appendChild(item);
  }

  const srcBox = document.getElementById('sourceStats');
  srcBox.replaceChildren();
  for (const [k, v] of Object.entries(d.sources || {})) {
    const row = el('div', '');
    row.style.display = 'flex';
    row.style.justifyContent = 'space-between';
    row.appendChild(el('span', '', k));
    row.appendChild(el('strong', '', String(v)));
    srcBox.appendChild(row);
  }
}

function renderStartupCard(item) {
  const bd = item.score_breakdown || {};
  const card = el('div', 'card');
  card.onclick = () => openDrawer(item.id);

  const top = el('div', 'card-top');
  const titleWrap = el('div', '');
  titleWrap.appendChild(el('div', 'card-name', item.name));
  if (item.cohort || item.geography) {
    titleWrap.appendChild(el('div', 'why', [item.cohort, item.geography].filter(Boolean).join(' · ')));
  }
  const badge = el('span', 'score-pill' + (bd.is_breakout ? ' brk' : ''), String(item.score || 0));
  top.append(titleWrap, badge);
  card.appendChild(top);

  const chips = el('div', 'chips');
  if (bd.is_breakout) chips.appendChild(el('span', 'chip brk', 'Breakout'));
  for (const src of (item.sources || [])) chips.appendChild(el('span', 'chip', src));
  if (item.status && item.status !== 'new') chips.appendChild(el('span', 'chip', item.status));
  card.appendChild(chips);

  if (item.one_liner) card.appendChild(el('div', 'liner', item.one_liner));
  if (item.why_now) card.appendChild(el('div', 'why', item.why_now));

  const bars = el('div', 'bars');
  const pillars = [
    ['Builder', item.builder_score || 0, 30],
    ['Velocity', item.velocity_score || 0, 30],
    ['Converge', item.convergence_score || 0, 20],
    ['Thesis', bd.thesis_score || 0, 20],
  ];
  for (const [lbl, val, max] of pillars) {
    const box = el('div', 'bar-box', `${lbl} ${val}/${max}`);
    const fill = el('div', 'bar-fill');
    fill.style.width = Math.min(100, Math.round((val / max) * 100)) + '%';
    box.appendChild(fill);
    bars.appendChild(box);
  }
  card.appendChild(bars);
  return card;
}

async function loadView() {
  const box = document.getElementById('viewContainer');
  box.replaceChildren(el('div', 'why', 'Loading...'));
  const q = document.getElementById('qInput').value.trim();
  const live = document.getElementById('liveChk').checked ? '1' : '0';
  const src = document.getElementById('srcFilter').value;
  const sort = document.getElementById('sortSel').value;

  if (state.view === 'feed') {
    const u = `/app/api/scout/search?q=${encodeURIComponent(q)}&thesis=${encodeURIComponent(state.thesis)}&source=${encodeURIComponent(src)}&sort=${encodeURIComponent(sort)}&live=${live}&limit=24`;
    const data = await (await api(u)).json();
    const grid = el('div', 'feed');
    if (!(data.results || []).length) {
      box.replaceChildren(el('div', 'why', 'No startups matched yet. Click "Sync Signals" or run a live Scout query.'));
      return;
    }
    for (const item of data.results) grid.appendChild(renderStartupCard(item));
    box.replaceChildren(grid);
  } else if (state.view === 'breakouts') {
    const data = await (await api('/app/api/scout/breakouts?days=7&limit=24')).json();
    const grid = el('div', 'feed');
    if (!(data.results || []).length) {
      box.replaceChildren(el('div', 'why', 'No breakout velocity or convergence hits yet.'));
      return;
    }
    for (const item of data.results) grid.appendChild(renderStartupCard(item));
    box.replaceChildren(grid);
  } else if (state.view === 'map') {
    const u = `/app/api/scout/market-map?q=${encodeURIComponent(q)}&thesis=${encodeURIComponent(state.thesis)}&limit=30`;
    const data = await (await api(u)).json();
    const grid = el('div', 'feed');
    for (const seg of (data.segments || [])) {
      const panel = el('div', 'card');
      panel.style.cursor = 'default';
      const top = el('div', 'card-top');
      top.appendChild(el('strong', '', `${seg.name} (${seg.count})`));
      top.appendChild(el('span', 'score-pill', `avg ${seg.avg_score}`));
      panel.appendChild(top);
      for (const st of (seg.startups || [])) {
        const row = el('div', 'sig-row');
        row.style.cursor = 'pointer';
        row.onclick = () => openDrawer(st.id);
        row.appendChild(el('strong', '', `${st.name} [${st.score}]`));
        row.appendChild(el('div', 'why', st.one_liner));
        panel.appendChild(row);
      }
      grid.appendChild(panel);
    }
    box.replaceChildren(grid);
  } else if (state.view === 'builders') {
    const data = await (await api(`/app/api/scout/builders?q=${encodeURIComponent(q)}&limit=40`)).json();
    const grid = el('div', 'feed');
    for (const b of (data.builders || [])) {
      const card = el('div', 'card');
      card.onclick = () => b.startup_id && openDrawer(b.startup_id);
      const top = el('div', 'card-top');
      top.appendChild(el('strong', '', `${b.name} (${b.platform})`));
      top.appendChild(el('span', 'score-pill', String(b.startup_score || 0)));
      card.appendChild(top);
      if (b.startup_name) card.appendChild(el('div', 'chip', `Building: ${b.startup_name}`));
      if (b.affiliations) card.appendChild(el('div', 'why', `Affiliations: ${b.affiliations}`));
      if (b.bio) card.appendChild(el('div', 'liner', b.bio));
      grid.appendChild(card);
    }
    box.replaceChildren(grid);
  }
}

async function openDrawer(id) {
  state.selectedId = id;
  const det = await (await api(`/app/api/scout/entity?id=${encodeURIComponent(id)}`)).json();
  document.getElementById('dTitle').textContent = `${det.name} · ${det.score}/100`;
  const body = document.getElementById('dBody');
  body.replaceChildren();

  const actRow = el('div', 'chips');
  const enrichBtn = el('button', 'btn pri', 'Deep Enrich');
  enrichBtn.onclick = async () => {
    enrichBtn.disabled = true; enrichBtn.textContent = 'Enriching...';
    await api('/app/api/scout/enrich', { method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({ id: det.id }) });
    toast('Dossier enriched');
    await openDrawer(det.id);
    await loadView();
  };
  const attioBtn = el('button', 'btn ok', 'Push to Attio');
  attioBtn.onclick = async () => {
    const r = await api('/app/api/scout/attio', { method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({ id: det.id }) });
    const out = await r.json();
    toast(out.ok ? 'Pushed to Attio' : (out.error || 'Attio unavailable'));
    await openDrawer(det.id);
  };
  const passBtn = el('button', 'btn bad', 'Pass');
  passBtn.onclick = async () => {
    await api('/app/api/scout/status', { method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({ id: det.id, status: 'passed', note: 'Passed in Scout UI' }) });
    toast('Marked passed');
    document.getElementById('drawer').classList.remove('open');
    await loadView();
  };
  const shortBtn = el('button', 'btn', 'Shortlist');
  shortBtn.onclick = async () => {
    await api('/app/api/scout/status', { method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({ id: det.id, status: 'shortlisted' }) });
    toast('Shortlisted');
    await openDrawer(det.id);
  };
  actRow.append(enrichBtn, shortBtn, attioBtn, passBtn);
  body.appendChild(actRow);

  const info = el('div', 'drawer-sec');
  info.appendChild(el('div', 'liner', det.one_liner || 'No description yet.'));
  info.appendChild(el('div', 'why', `Founders: ${det.founders || 'Unknown'} · Stage: ${det.stage || 'Early'} · Geo: ${det.geography || 'Global'}`));
  const links = el('div', 'chips');
  for (const [lbl, u] of [['Website', det.website], ['GitHub', det.github_url], ['HN', det.hn_url], ['HuggingFace', det.hf_url], ['arXiv', det.arxiv_url]]) {
    const safe = safeHref(u);
    if (safe) {
      const a = el('a', 'chip', lbl);
      a.href = safe; a.target = '_blank'; a.rel = 'noopener noreferrer';
      links.appendChild(a);
    }
  }
  info.appendChild(links);
  body.appendChild(info);

  if (det.conviction_summary) {
    const sumSec = el('div', 'drawer-sec');
    sumSec.appendChild(el('div', 'sec-title', 'Conviction Dossier'));
    const pre = el('div', 'liner', det.conviction_summary);
    pre.style.whiteSpace = 'pre-wrap';
    sumSec.appendChild(pre);
    body.appendChild(sumSec);
  }

  if ((det.warm_paths || []).length) {
    const wpSec = el('div', 'drawer-sec');
    wpSec.appendChild(el('div', 'sec-title', 'Warm Intro Paths (KnowledgeGraph)'));
    for (const wp of det.warm_paths) {
      wpSec.appendChild(el('div', 'sig-row', `${wp.contact} (${wp.relation} ${wp.target}) [${wp.match_on}]`));
    }
    body.appendChild(wpSec);
  }

  if ((det.builders || []).length) {
    const bSec = el('div', 'drawer-sec');
    bSec.appendChild(el('div', 'sec-title', 'Builders'));
    for (const b of det.builders) {
      bSec.appendChild(el('div', 'sig-row', `${b.name} (${b.platform}) ${b.affiliations ? '· ' + b.affiliations : ''} — ${b.bio || ''}`));
    }
    body.appendChild(bSec);
  }

  if ((det.signals || []).length) {
    const sSec = el('div', 'drawer-sec');
    sSec.appendChild(el('div', 'sec-title', 'Signal Timeline'));
    for (const sg of det.signals) {
      sSec.appendChild(el('div', 'sig-row', `[${sg.source}] ${sg.title} (${sg.observed_at || ''})`));
    }
    body.appendChild(sSec);
  }

  document.getElementById('drawer').classList.add('open');
}

document.getElementById('dClose').onclick = () => document.getElementById('drawer').classList.remove('open');
document.getElementById('searchBtn').onclick = () => loadView();
document.getElementById('qInput').addEventListener('keydown', e => { if (e.key === 'Enter') loadView(); });
document.getElementById('srcFilter').onchange = () => loadView();
document.getElementById('sortSel').onchange = () => loadView();

for (const tab of document.querySelectorAll('.tab')) {
  tab.onclick = () => {
    document.querySelectorAll('.tab').forEach(x => x.classList.remove('active'));
    tab.classList.add('active');
    state.view = tab.dataset.view;
    loadView();
  };
}

document.getElementById('syncBtn').onclick = async () => {
  const btn = document.getElementById('syncBtn');
  btn.disabled = true; btn.textContent = 'Syncing...';
  try {
    const r = await api('/app/api/scout/sync', { method:'POST', headers:{'Content-Type':'application/json'}, body: '{}' });
    const d = await r.json();
    toast(`Synced ${d.fetched || 0} entries (+${d.added || 0} new)`);
    await loadStats();
    await loadView();
  } finally {
    btn.disabled = false; btn.textContent = 'Sync Signals';
  }
};

document.getElementById('newThesisBtn').onclick = () => document.getElementById('thesisModal').classList.add('open');
document.getElementById('thCancel').onclick = () => document.getElementById('thesisModal').classList.remove('open');
document.getElementById('thSave').onclick = async () => {
  const payload = {
    name: document.getElementById('thName').value.trim(),
    description: document.getElementById('thDesc').value.trim(),
    include_keywords: document.getElementById('thInc').value,
    geographies: document.getElementById('thGeo').value,
  };
  await api('/app/api/scout/thesis', { method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify(payload) });
  document.getElementById('thesisModal').classList.remove('open');
  toast('Thesis saved & pool rescored');
  await loadStats();
  await loadView();
};

document.getElementById('tokBtn').onclick = async () => {
  const tok = document.getElementById('tokInput').value.trim();
  const r = await fetch('/app/auth', { method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({ token: tok }) });
  if (!r.ok) {
    document.getElementById('tokErr').textContent = 'Invalid token';
    return;
  }
  document.getElementById('loginGate').style.display = 'none';
  document.getElementById('appShell').style.display = 'flex';
  await loadStats();
  await loadView();
};

(async () => {
  try {
    await loadStats();
    document.getElementById('appShell').style.display = 'flex';
    await loadView();
  } catch (e) {
    // 401 handler reveals loginGate
  }
})();
</script>
</body>
</html>
"""


class ScoutWeb:
    """Mounts Odysseus Scout dashboard & APIs behind Door with fail-closed auth."""

    def __init__(
        self,
        sourcing: Any,
        *,
        auth_check: Callable[[Any], bool],
        journal: Any = None,
    ):
        self._sourcing = sourcing
        self._auth = auth_check
        self._journal = journal

    def attach(self, door: Any) -> list[Callable[[], None]]:
        if door is None or self._sourcing is None:
            return []
        return [
            door.route("GET", "/app/scout", self._handle_index),
            door.route("GET", "/app/api/scout/stats", self._handle_stats),
            door.route("GET", "/app/api/scout/search", self._handle_search),
            door.route("GET", "/app/api/scout/breakouts", self._handle_breakouts),
            door.route("GET", "/app/api/scout/builders", self._handle_builders),
            door.route("GET", "/app/api/scout/entity", self._handle_entity),
            door.route("GET", "/app/api/scout/market-map", self._handle_market_map),
            door.route("GET", "/app/api/scout/export.csv", self._handle_export_csv),
            door.route("POST", "/app/api/scout/sync", self._handle_sync),
            door.route("POST", "/app/api/scout/enrich", self._handle_enrich),
            door.route("POST", "/app/api/scout/status", self._handle_status),
            door.route("POST", "/app/api/scout/thesis", self._handle_thesis),
            door.route("POST", "/app/api/scout/attio", self._handle_attio),
        ]

    async def _handle_index(self, _request: Any) -> Any:
        from aiohttp import web
        return web.Response(text=SCOUT_HTML, content_type="text/html", headers=dict(SCOUT_SECURITY_HEADERS))

    def _deny(self, request: Any) -> Any:
        from aiohttp import web
        if not self._auth(request):
            return web.Response(status=401, text="unauthorized")
        return None

    async def _handle_stats(self, request: Any) -> Any:
        from aiohttp import web
        if (denied := self._deny(request)) is not None:
            return denied
        return web.json_response(self._sourcing.stats(), headers={"Cache-Control": "no-store"})

    async def _handle_search(self, request: Any) -> Any:
        from aiohttp import web
        if (denied := self._deny(request)) is not None:
            return denied
        q = request.query
        live = str(q.get("live") or "0").strip().lower() in ("1", "true", "yes")
        res = await self._sourcing.scout_search(
            str(q.get("q") or ""),
            thesis_id=str(q.get("thesis") or ""),
            source=str(q.get("source") or ""),
            status=str(q.get("status") or ""),
            min_score=int(q.get("min_score") or 0),
            sort=str(q.get("sort") or "score"),
            live=live,
            limit=int(q.get("limit") or 24),
        )
        return web.json_response(res, headers={"Cache-Control": "no-store"})

    async def _handle_breakouts(self, request: Any) -> Any:
        from aiohttp import web
        if (denied := self._deny(request)) is not None:
            return denied
        q = request.query
        rows = self._sourcing.list_breakouts(days=int(q.get("days") or 7), limit=int(q.get("limit") or 15))
        return web.json_response({"results": rows}, headers={"Cache-Control": "no-store"})

    async def _handle_builders(self, request: Any) -> Any:
        from aiohttp import web
        if (denied := self._deny(request)) is not None:
            return denied
        q = request.query
        rows = self._sourcing.list_builders(query=str(q.get("q") or ""), limit=int(q.get("limit") or 50))
        return web.json_response({"builders": rows}, headers={"Cache-Control": "no-store"})

    async def _handle_entity(self, request: Any) -> Any:
        from aiohttp import web
        if (denied := self._deny(request)) is not None:
            return denied
        key = str(request.query.get("id") or "").strip()
        det = self._sourcing.get_startup_detail(key)
        if det is None:
            return web.json_response({"error": "not found"}, status=404)
        return web.json_response(det, headers={"Cache-Control": "no-store"})

    async def _handle_market_map(self, request: Any) -> Any:
        from aiohttp import web
        if (denied := self._deny(request)) is not None:
            return denied
        q = request.query
        mm = await self._sourcing.market_map(
            str(q.get("q") or ""),
            thesis_id=str(q.get("thesis") or ""),
            limit=int(q.get("limit") or 30),
        )
        return web.json_response(mm, headers={"Cache-Control": "no-store"})

    async def _handle_export_csv(self, request: Any) -> Any:
        from aiohttp import web
        if (denied := self._deny(request)) is not None:
            return denied
        inc = str(request.query.get("include_passed") or "0").lower() in ("1", "true")
        data = self._sourcing.export_csv(include_passed=inc)
        return web.Response(
            body=data,
            content_type="text/csv",
            headers={
                "Content-Disposition": 'attachment; filename="odysseus_scout.csv"',
                "Cache-Control": "no-store",
            },
        )

    async def _handle_sync(self, request: Any) -> Any:
        from aiohttp import web
        if (denied := self._deny(request)) is not None:
            return denied
        try:
            body = await request.json() if request.can_read_body else {}
        except Exception:
            body = {}
        srcs = body.get("sources") if isinstance(body, dict) else None
        res = await self._sourcing.sync(sources=srcs)
        return web.json_response(res, headers={"Cache-Control": "no-store"})

    async def _handle_enrich(self, request: Any) -> Any:
        from aiohttp import web
        if (denied := self._deny(request)) is not None:
            return denied
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "invalid json"}, status=400)
        key = str((body or {}).get("id") or (body or {}).get("name") or "").strip()
        det = await self._sourcing.enrich(key, deep_web=bool((body or {}).get("deep_web", True)))
        if det is None:
            return web.json_response({"error": "not found"}, status=404)
        return web.json_response(det, headers={"Cache-Control": "no-store"})

    async def _handle_status(self, request: Any) -> Any:
        from aiohttp import web
        if (denied := self._deny(request)) is not None:
            return denied
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "invalid json"}, status=400)
        try:
            row = self._sourcing.mark_status(
                str((body or {}).get("id") or (body or {}).get("name") or ""),
                str((body or {}).get("status") or ""),
                note=str((body or {}).get("note") or ""),
            )
        except ValueError as e:
            return web.json_response({"error": str(e)}, status=400)
        if row is None:
            return web.json_response({"error": "not found"}, status=404)
        return web.json_response(row, headers={"Cache-Control": "no-store"})

    async def _handle_thesis(self, request: Any) -> Any:
        from aiohttp import web
        if (denied := self._deny(request)) is not None:
            return denied
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "invalid json"}, status=400)
        if not isinstance(body, dict):
            return web.json_response({"error": "invalid payload"}, status=400)
        if body.get("delete"):
            ok = self._sourcing.delete_thesis(str(body.get("id") or ""))
            return web.json_response({"ok": ok}, status=200 if ok else 404, headers={"Cache-Control": "no-store"})
        try:
            th = self._sourcing.upsert_thesis(body)
        except ValueError as e:
            return web.json_response({"error": str(e)}, status=400)
        rescored = self._sourcing.rescore_all()
        return web.json_response({"thesis": th, "rescored": rescored}, headers={"Cache-Control": "no-store"})

    async def _handle_attio(self, request: Any) -> Any:
        from aiohttp import web
        if (denied := self._deny(request)) is not None:
            return denied
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "invalid json"}, status=400)
        key = str((body or {}).get("id") or (body or {}).get("name") or "").strip()
        res = await self._sourcing.push_to_attio(key)
        return web.json_response(res, status=200 if res.get("ok") else 400, headers={"Cache-Control": "no-store"})


async def _run_standalone(port: int, data_dir: str, token: str) -> None:
    from pathlib import Path
    from aiohttp import web
    from .door import Door
    from .journal import Journal
    from .kernel.db import UnifiedDB
    from .sourcing import StartupSourcingEngine

    dd = Path(data_dir)
    dd.mkdir(parents=True, exist_ok=True)
    db = UnifiedDB(dd / "odysseus.db")
    journal = Journal(dd / "scout_journal.jsonl")
    exa = None
    exa_key = os.environ.get("EXA_API_KEY", "").strip()
    if exa_key:
        try:
            from exa_py import Exa
            exa = Exa(api_key=exa_key)
        except Exception:
            exa = None

    engine = StartupSourcingEngine(
        db,
        os.environ.get("OWNER_TELEGRAM_ID", "owner"),
        journal,
        exa=exa,
        github_token=os.environ.get("GITHUB_TOKEN", "").strip(),
    )
    door = Door()
    await door.open(port)
    # Local standalone auth helper if ODYSSEUS_WEB_TOKEN is set; otherwise local-only open mode.
    expected = token.strip()
    sessions: set[str] = set()

    def _is_auth(req: Any) -> bool:
        if not expected:
            return True
        auth = str(req.headers.get("Authorization") or "")
        if auth.startswith("Bearer ") and auth[7:].strip() == expected:
            return True
        return str(req.cookies.get("odysseus_scout_sid") or "") in sessions

    async def _auth_post(req: Any) -> Any:
        body = await req.json()
        if str((body or {}).get("token") or "").strip() != expected:
            return web.Response(status=401, text="unauthorized")
        sid = os.urandom(16).hex()
        sessions.add(sid)
        resp = web.json_response({"ok": True})
        resp.set_cookie("odysseus_scout_sid", sid, httponly=True, samesite="Strict", path="/app")
        return resp

    if expected:
        door.route("POST", "/app/auth", _auth_post)
    ScoutWeb(engine, auth_check=_is_auth, journal=journal).attach(door)
    print(f"Odysseus Scout running at http://127.0.0.1:{port}/app/scout")
    try:
        while True:
            await asyncio.sleep(3600)
    finally:
        await engine.close()
        await door.close()
        db.close()


if __name__ == "__main__":
    import argparse
    p = argparse.ArgumentParser(description="Run standalone Odysseus Scout Web Dashboard")
    p.add_argument("--port", type=int, default=8085)
    p.add_argument("--data-dir", default="var")
    p.add_argument("--token", default=os.environ.get("ODYSSEUS_WEB_TOKEN", ""))
    args = p.parse_args()
    asyncio.run(_run_standalone(args.port, args.data_dir, args.token))
