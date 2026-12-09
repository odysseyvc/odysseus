"""Native Web Chat & Installable PWA Channel served on Odysseus's Door (`/app`, `/app/ws`).

Provides a zero-build, mobile-first dark-mode Progressive Web App with:
  * Living "Today at a Glance" Home Screen (next actions, pending /meet requests, open goals, 1-tap bundles)
  * Real-time streaming assistant replies over WebSocket (`/app/ws`) with XSS-safe Markdown rendering
  * Native interactive cards: Two-Lock Approval Cards, Editable Email Draft Cards, Time-Slot Picker Cards,
    and Action Receipts with live 1-tap Undo (Saga Rollback)
  * Collapsible Live Execution Trace inside active replies
  * Command Palette (`Ctrl+K` / `Cmd+K`) + Connections Hub drawer + Trust Ladder + 60s Life Sweep
  * Full-Duplex Voice Orb overlay (WebRTC Realtime / Browser Speech) + Live Screen/Camera Vision preview
  * Hardened fail-closed auth: requires `ODYSSEUS_WEB_TOKEN` via `POST /app/auth` (sets
    `HttpOnly; SameSite=Strict` session cookie) or `Authorization: Bearer <token>` header;
    never passes tokens in URL query strings or logs.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import secrets
import time
from typing import Any, Callable

from ..journal import Journal

COOKIE_NAME = "odysseus_web_sid"
SESSION_TTL_S = 86400 * 7
MAX_SESSIONS = 32

SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
        "connect-src 'self' ws: wss:; img-src 'self' data: blob:; frame-ancestors 'none'; base-uri 'none'"
    ),
}

PWA_MANIFEST = {
    "name": "Odysseus",
    "short_name": "Odysseus",
    "start_url": "/app",
    "display": "standalone",
    "background_color": "#0b0e14",
    "theme_color": "#0b0e14",
    "description": "Personal AI OS with deterministic Two-Lock approvals",
}

WEB_HTML = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1">
<meta name="theme-color" content="#0b0e14">
<link rel="manifest" href="/app/manifest.json">
<title>Odysseus</title>
<style>
  :root { --bg:#0b0e14; --panel:#131924; --panel2:#171f2e; --border:#243044; --text:#e6edf7; --muted:#8b9bb4; --accent:#5b8cff; --ok:#22c55e; --warn:#f59e0b; --bad:#ef4444; }
  * { box-sizing:border-box; }
  body { margin:0; font:15px/1.5 system-ui,-apple-system,Segoe UI,Roboto,sans-serif; background:var(--bg); color:var(--text); height:100dvh; display:flex; flex-direction:column; }
  header { display:flex; align-items:center; justify-content:space-between; padding:10px 16px; background:var(--panel); border-bottom:1px solid var(--border); gap:10px; }
  header h1 { font-size:16px; margin:0; letter-spacing:0.02em; display:flex; align-items:center; gap:8px; }
  .dot { width:8px; height:8px; border-radius:50%; background:var(--accent); display:inline-block; }
  .hdr-acts { display:flex; gap:6px; align-items:center; flex-wrap:wrap; }
  .pill { font-size:12px; padding:3px 10px; border-radius:999px; background:#1c2536; color:var(--muted); border:1px solid var(--border); }
  .pill.on { color:#86efac; border-color:#166534; }
  .pill.warn { color:#fde68a; border-color:#854d0e; }
  #login { margin:auto; width:min(380px,92vw); background:var(--panel); border:1px solid var(--border); border-radius:14px; padding:24px; display:none; flex-direction:column; gap:12px; }
  #login input { padding:10px 12px; border-radius:8px; border:1px solid var(--border); background:var(--bg); color:var(--text); font-size:15px; }
  #login button, #sendBtn { padding:10px 16px; border-radius:8px; border:none; background:var(--accent); color:#fff; font-weight:600; cursor:pointer; }
  #shell { display:none; flex:1; flex-direction:column; min-height:0; }
  #bar { display:flex; gap:10px; align-items:center; justify-content:space-between; padding:7px 16px; background:#0f141e; border-bottom:1px solid var(--border); overflow-x:auto; font-size:12px; color:var(--muted); }
  #feed { flex:1; overflow-y:auto; padding:16px; display:flex; flex-direction:column; gap:12px; max-width:860px; width:100%; margin:0 auto; }
  .msg { max-width:88%; padding:11px 15px; border-radius:13px; word-break:break-word; }
  .msg.user { align-self:flex-end; background:#1e3a8a; color:#eff6ff; white-space:pre-wrap; }
  .msg.bot { align-self:flex-start; background:var(--panel); border:1px solid var(--border); }
  .msg.bot p { margin:0 0 8px 0; }
  .msg.bot p:last-child { margin-bottom:0; }
  .msg.bot ul, .msg.bot ol { margin:4px 0 8px 18px; padding:0; }
  .msg.bot code { background:#0b0e14; padding:1px 5px; border-radius:5px; font-size:13px; color:#cbd5e1; }
  .msg.bot a { color:#93c5fd; text-decoration:underline; }
  .msg.sys { align-self:center; font-size:12px; color:var(--muted); background:transparent; padding:4px 8px; }
  .card { align-self:flex-start; width:min(760px,100%); background:var(--panel2); border:1px solid #3b82f6; border-radius:13px; padding:15px; display:flex; flex-direction:column; gap:10px; }
  .card.today { border-color:var(--border); background:linear-gradient(180deg,#151d2c 0%,#121824 100%); }
  .card.receipt { border-color:#166534; background:#0f1c17; padding:11px 14px; }
  .card-title { font-size:12px; text-transform:uppercase; letter-spacing:0.06em; color:#93c5fd; font-weight:700; display:flex; justify-content:space-between; align-items:center; gap:8px; }
  .card.receipt .card-title { color:#86efac; }
  .card-body { white-space:pre-wrap; font-size:14px; }
  .card-actions { display:flex; gap:8px; flex-wrap:wrap; align-items:center; }
  .chip-row { display:flex; gap:6px; flex-wrap:wrap; margin-top:2px; }
  .chip { font-size:12px; padding:4px 10px; border-radius:999px; background:#0f172a; border:1px solid #334155; color:#cbd5e1; }
  .chip.btn { cursor:pointer; transition:border-color 0.15s; }
  .chip.btn:hover { border-color:var(--accent); color:#fff; }
  .sec-head { font-size:11px; font-weight:700; color:#93c5fd; margin-top:4px; text-transform:uppercase; letter-spacing:0.05em; }
  .sweep-list { margin:4px 0 0 18px; padding:0; font-size:14px; display:flex; flex-direction:column; gap:5px; }
  .card a { color:#93c5fd; text-decoration:underline; word-break:break-all; }
  .btn-ok { background:var(--ok); color:#052e16; border:none; padding:8px 14px; border-radius:8px; font-weight:700; cursor:pointer; }
  .btn-no { background:var(--bad); color:#fff; border:none; padding:8px 14px; border-radius:8px; font-weight:700; cursor:pointer; }
  .btn-alt { background:#1e293b; color:var(--text); border:1px solid var(--border); padding:7px 11px; border-radius:8px; cursor:pointer; font-size:13px; }
  .btn-alt:hover { border-color:#475569; }
  .btn-undo { background:transparent; color:#fde68a; border:1px solid #854d0e; padding:5px 11px; border-radius:7px; font-size:12px; font-weight:600; cursor:pointer; }
  .draft-field { width:100%; padding:8px 10px; border-radius:7px; border:1px solid var(--border); background:#0b0e14; color:var(--text); font:14px/1.45 inherit; }
  .meet-row { display:flex; justify-content:space-between; align-items:center; gap:10px; padding:8px 10px; background:#0f141e; border:1px solid var(--border); border-radius:9px; flex-wrap:wrap; }
  .trace { align-self:flex-start; max-width:88%; background:#101726; border:1px solid var(--border); border-radius:10px; padding:6px 12px; font-size:12px; color:#93c5fd; }
  .trace summary { cursor:pointer; list-style:none; display:flex; align-items:center; gap:6px; font-weight:600; }
  .trace ul { margin:6px 0 2px 16px; padding:0; color:var(--muted); }
  #main { display:flex; flex:1; min-height:0; }
  #chatCol { display:flex; flex:1; flex-direction:column; min-width:0; }
  #canvasPane { display:none; width:44%; min-width:300px; border-left:1px solid var(--border); background:#0f141e; flex-direction:column; }
  #canvasPane.open { display:flex; }
  #canvasHead { display:flex; justify-content:space-between; align-items:center; padding:8px 12px; border-bottom:1px solid var(--border); font-size:13px; font-weight:600; }
  #canvasFrame { flex:1; border:none; background:#fff; width:100%; }
  #visionBar { display:none; align-items:center; gap:10px; padding:8px 16px; background:#101726; border-top:1px solid var(--border); max-width:860px; width:100%; margin:0 auto; font-size:12px; color:#93c5fd; }
  #visionThumb { height:42px; border-radius:6px; border:1px solid var(--border); }
  form#composer { display:flex; gap:8px; padding:12px 16px; background:var(--panel); border-top:1px solid var(--border); max-width:860px; width:100%; margin:0 auto; }
  #input { flex:1; padding:10px 12px; border-radius:10px; border:1px solid var(--border); background:var(--bg); color:var(--text); font-size:15px; }
  #stopBtn, #micBtn, #visionBtn { background:#334155; color:#fff; border:none; border-radius:8px; padding:10px 12px; cursor:pointer; }
  #micBtn.live { background:#dc2626; }
  /* Modals: Command Palette, Connections Hub, Voice Orb */
  .overlay { display:none; position:fixed; inset:0; background:rgba(5,8,14,0.75); backdrop-filter:blur(6px); z-index:50; align-items:center; justify-content:center; padding:16px; }
  .overlay.open { display:flex; }
  .modal { width:min(520px,100%); background:var(--panel); border:1px solid var(--border); border-radius:16px; padding:18px; display:flex; flex-direction:column; gap:12px; max-height:85dvh; overflow-y:auto; }
  .cmd-item { display:flex; justify-content:space-between; align-items:center; padding:10px 12px; border-radius:9px; background:#0f141e; border:1px solid transparent; cursor:pointer; font-size:14px; }
  .cmd-item:hover, .cmd-item.sel { border-color:var(--accent); background:#172136; }
  .conn-grid { display:grid; grid-template-columns:repeat(auto-fill,minmax(210px,1fr)); gap:10px; }
  .conn-tile { padding:11px; border-radius:10px; background:#0f141e; border:1px solid var(--border); display:flex; flex-direction:column; gap:4px; }
  .orb-wrap { display:flex; flex-direction:column; align-items:center; gap:18px; padding:26px 18px; text-align:center; }
  .orb { width:112px; height:112px; border-radius:50%; background:radial-gradient(circle at 35% 35%,#93c5fd,#3b82f6 55%,#1d4ed8); box-shadow:0 0 42px rgba(91,140,255,0.65); animation:pulse 1.8s ease-in-out infinite; }
  @keyframes pulse { 0%,100%{transform:scale(1);box-shadow:0 0 36px rgba(91,140,255,0.55);} 50%{transform:scale(1.08);box-shadow:0 0 58px rgba(91,140,255,0.85);} }
  @media (max-width:820px){ #canvasPane.open{ position:fixed; inset:48px 0 0 0; width:100%; z-index:20; } }
</style>
</head>
<body>
<header>
  <h1><span class="dot"></span>Odysseus</h1>
  <div class="hdr-acts">
    <button id="todayBtn" class="btn-alt" style="display:none;padding:4px 10px;font-size:12px" type="button">Today</button>
    <button id="sweepBtn" class="btn-alt" style="display:none;padding:4px 10px;font-size:12px" type="button">Life Sweep</button>
    <button id="trustBtn" class="btn-alt" style="display:none;padding:4px 10px;font-size:12px" type="button">Trust Ladder</button>
    <button id="connBtn" class="btn-alt" style="display:none;padding:4px 10px;font-size:12px" type="button">Connections</button>
    <a id="scoutBtn" class="btn-alt" href="/app/scout" style="display:none;padding:4px 10px;font-size:12px;text-decoration:none">Scout</a>
    <button id="cmdBtn" class="btn-alt" style="display:none;padding:4px 9px;font-size:12px" type="button" title="Command Palette (Ctrl+K)">⌘K</button>
    <button id="canvasToggle" class="btn-alt" style="display:none;padding:4px 10px;font-size:12px" type="button">Canvas</button>
    <span id="conn" class="pill">connecting</span>
  </div>
</header>
<div id="login">
  <h2 style="margin:0;font-size:18px">Sign in to Odysseus</h2>
  <p style="margin:0;color:var(--muted);font-size:13px">Enter your access token (<code>ODYSSEUS_WEB_TOKEN</code>).</p>
  <input id="tok" type="password" placeholder="Access token" autocomplete="current-password">
  <button id="loginBtn" type="button">Sign in</button>
  <div id="loginErr" style="color:#fca5a5;font-size:13px"></div>
</div>
<div id="shell">
  <div id="bar"><span id="barText">Loading status...</span><span style="opacity:.7">Press Ctrl+K for commands</span></div>
  <div id="main">
    <div id="chatCol">
      <div id="feed"></div>
      <div id="visionBar">
        <img id="visionThumb" alt="Shared frame">
        <span style="flex:1">Screen / camera frame attached — add a question below and hit Send.</span>
        <button id="visionClear" class="btn-alt" type="button" style="padding:4px 9px;font-size:12px">Remove</button>
      </div>
      <form id="composer">
        <button id="micBtn" type="button" title="Live Voice Orb">Mic</button>
        <button id="visionBtn" type="button" title="Attach Screen / Camera Frame">Eye</button>
        <input id="input" placeholder="Message Odysseus... (or Ctrl+K)" autocomplete="off">
        <button id="stopBtn" type="button" title="Stop current task">Stop</button>
        <button id="sendBtn" type="submit">Send</button>
      </form>
    </div>
    <aside id="canvasPane">
      <div id="canvasHead"><span id="canvasTitle">Canvas</span><button id="canvasClose" class="btn-alt" style="padding:3px 8px;font-size:12px" type="button">Close</button></div>
      <iframe id="canvasFrame" sandbox="allow-scripts"></iframe>
    </aside>
  </div>
</div>

<!-- Command Palette Modal -->
<div id="cmdOverlay" class="overlay">
  <div class="modal">
    <input id="cmdSearch" class="draft-field" placeholder="Type a command... (Life Sweep, Trust Ladder, Connections, Voice, Today)" autocomplete="off">
    <div id="cmdList" style="display:flex;flex-direction:column;gap:6px"></div>
    <div style="display:flex;justify-content:flex-end"><button id="cmdClose" class="btn-alt" type="button">Esc to close</button></div>
  </div>
</div>

<!-- Connections Hub Modal -->
<div id="connOverlay" class="overlay">
  <div class="modal">
    <div class="card-title"><span>Connections &amp; Channels</span><button id="connClose" class="btn-alt" style="padding:3px 9px;font-size:12px" type="button">Close</button></div>
    <div id="connGrid" class="conn-grid"></div>
    <div id="compBox" style="display:none;background:#0b0e14;border:1px solid var(--border);border-radius:9px;padding:10px;font-size:12px;color:var(--muted)"></div>
  </div>
</div>

<!-- Duplex Voice Orb Overlay -->
<div id="voiceOverlay" class="overlay">
  <div class="modal orb-wrap">
    <div class="orb"></div>
    <div style="font-size:16px;font-weight:700" id="voiceTitle">Listening...</div>
    <div style="font-size:13px;color:var(--muted)" id="voiceModeBadge">Initializing voice session</div>
    <div style="font-size:14px;color:#cbd5e1;min-height:22px" id="voiceCaption">Speak naturally — Odysseus will answer aloud.</div>
    <div class="card-actions">
      <button id="voiceStopBtn" class="btn-no" type="button">End Voice Mode</button>
    </div>
  </div>
</div>

<script>
const $=id=>document.getElementById(id);
let ws=null, drafts={}, voiceMode=false, rec=null, pendingVisionB64='', activeTrace=null, traceStart=0, cachedToday=null;
const FLOOR_LABELS={
  money_and_virtual_cards:'Money & Virtual Cards',
  outbound_phone_calls:'Outbound Phone Calls',
  external_sends_to_new_people:'New External Recipients',
  tainted_untrusted_egress:'Untrusted Data Egress',
};
function escHtml(s){
  return String(s||'').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;');
}
function renderMd(raw){
  const lines=escHtml(raw).split('\n');
  let html='', inUl=false;
  const inline=t=>t
    .replace(/`([^`]+)`/g,'<code>$1</code>')
    .replace(/\*\*([^*]+)\*\*/g,'<strong>$1</strong>')
    .replace(/(^|\s)_([^_]+)_/g,'$1<em>$2</em>')
    .replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g,'<a href="$2" target="_blank" rel="noopener">$1</a>');
  for(const line of lines){
    const m=line.match(/^\s*[-*]\s+(.*)$/);
    if(m){
      if(!inUl){ html+='<ul>'; inUl=true; }
      html+='<li>'+inline(m[1])+'</li>';
    } else {
      if(inUl){ html+='</ul>'; inUl=false; }
      if(line.trim()) html+='<p>'+inline(line)+'</p>';
    }
  }
  if(inUl) html+='</ul>';
  return html || '<p></p>';
}
function fmtWhen(iso){
  try{
    const d=new Date(iso);
    if(!isNaN(d.getTime())) return d.toLocaleString(undefined,{month:'short',day:'numeric',hour:'numeric',minute:'2-digit'});
  }catch{}
  return String(iso||'');
}
function addMsg(cls, text){
  const el=document.createElement('div');
  el.className='msg '+cls;
  if(cls==='bot') el.innerHTML=renderMd(text);
  else el.textContent=text;
  $('feed').appendChild(el);
  $('feed').scrollTop=$('feed').scrollHeight;
  return el;
}
function showCanvas(title, html){
  $('canvasTitle').textContent=title||'Interactive Canvas';
  $('canvasFrame').srcdoc=html||'';
  $('canvasPane').classList.add('open');
  $('canvasToggle').style.display='inline-block';
}
$('canvasClose').onclick=()=>$('canvasPane').classList.remove('open');
$('canvasToggle').onclick=()=>$('canvasPane').classList.toggle('open');

function sendPrompt(text){
  if(!text || !ws || ws.readyState!==1) return;
  addMsg('user', text);
  ws.send(JSON.stringify({type:'message',text}));
}

function updateTrace(label, done){
  if(!done && label){
    if(!activeTrace){
      traceStart=Date.now();
      const det=document.createElement('details'); det.className='trace'; det.open=true;
      det.innerHTML='<summary>Working...</summary><ul></ul>';
      $('feed').appendChild(det);
      activeTrace={el:det, steps:[]};
    }
    activeTrace.steps.push(label);
    const li=document.createElement('li'); li.textContent=label;
    activeTrace.el.querySelector('ul').appendChild(li);
    activeTrace.el.querySelector('summary').textContent=`Working: ${label} (${activeTrace.steps.length} step${activeTrace.steps.length>1?'s':''})`;
    $('feed').scrollTop=$('feed').scrollHeight;
  } else if(done && activeTrace){
    const sec=((Date.now()-traceStart)/1000).toFixed(1);
    const n=activeTrace.steps.length;
    activeTrace.el.querySelector('summary').textContent=`Worked ${sec}s · ${n} step${n>1?'s':''} (click to inspect)`;
    activeTrace.el.open=false;
    activeTrace=null;
  }
}

function renderTodayCard(d){
  cachedToday=d;
  const existing=$('card-today-home');
  if(existing) existing.remove();
  const card=document.createElement('div'); card.className='card today'; card.id='card-today-home';
  const hr=new Date().getHours();
  const greet=hr<12?'Good morning':(hr<17?'Good afternoon':'Good evening');
  const t=(d.trust)||{tier:1,name:'Co-Pilot'};
  const head=document.createElement('div'); head.className='card-title';
  head.innerHTML=`<span>${greet} · Today at a Glance</span><span class="pill on">Tier ${t.tier} · ${escHtml(t.name)}</span>`;
  card.appendChild(head);

  const pending=(d.pending_meet_requests||[]);
  if(pending.length){
    const sh=document.createElement('div'); sh.className='sec-head'; sh.textContent=`Scheduling Requests (${pending.length})`;
    card.appendChild(sh);
    pending.slice(0,3).forEach(req=>{
      const row=document.createElement('div'); row.className='meet-row';
      const info=document.createElement('div');
      info.innerHTML=`<strong>${escHtml(req.requester_name)}</strong> (${escHtml(req.requester_email)})<br><span style="font-size:12px;color:var(--muted)">${escHtml(req.proposed_slot)} · ${escHtml(req.topic||'Meeting')}</span>`;
      const acts=document.createElement('div'); acts.className='card-actions';
      const decide=async ok=>{
        const r=await fetch('/app/api/meet/'+encodeURIComponent(req.id)+'/decide',{method:'POST',headers:{'Content-Type':'application/json'},credentials:'same-origin',body:JSON.stringify({approved:ok})});
        if(r.ok) acts.innerHTML='<span class="pill '+(ok?'on':'')+'">'+(ok?'Approved':'Declined')+'</span>';
      };
      const b1=document.createElement('button'); b1.className='btn-ok'; b1.style.padding='5px 10px'; b1.textContent='Accept'; b1.onclick=()=>decide(true);
      const b2=document.createElement('button'); b2.className='btn-no'; b2.style.padding='5px 10px'; b2.textContent='Decline'; b2.onclick=()=>decide(false);
      acts.append(b1,b2); row.append(info,acts); card.appendChild(row);
    });
  }

  const goals=(d.open_goals||[]);
  if(goals.length){
    const gh=document.createElement('div'); gh.className='sec-head'; gh.textContent=`Active Goals (${goals.length})`;
    const ul=document.createElement('ul'); ul.className='sweep-list';
    goals.slice(0,3).forEach(g=>{ const li=document.createElement('li'); li.textContent=`${g.title} (${g.status||'active'})`; ul.appendChild(li); });
    card.append(gh, ul);
  }

  const starters=document.createElement('div'); starters.className='chip-row';
  [
    {lbl:'Run 60s Life Sweep', fn:()=>$('sweepBtn').click()},
    {lbl:'Triage my inbox', fn:()=>sendPrompt('Triage my unread emails and highlight anything urgent.')},
    {lbl:'Prep my next meeting', fn:()=>sendPrompt('Brief me for my next upcoming meeting today.')},
    {lbl:'Connections Hub', fn:()=>openConnections()},
  ].forEach(st=>{
    const sp=document.createElement('button'); sp.type='button'; sp.className='chip btn'; sp.textContent=st.lbl; sp.onclick=st.fn;
    starters.appendChild(sp);
  });
  const sh2=document.createElement('div'); sh2.className='sec-head'; sh2.textContent='Quick Actions';
  card.append(sh2, starters);
  $('feed').prepend(card);
}

async function loadToday(){
  try{
    const r=await fetch('/app/api/today',{credentials:'same-origin'});
    if(!r.ok) return;
    const d=await r.json();
    renderTodayCard(d);
  }catch{}
}

function addReceiptCard(title, summary, bundleId, reversible){
  const card=document.createElement('div'); card.className='card receipt';
  const head=document.createElement('div'); head.className='card-title';
  head.innerHTML=`<span>Action Receipt · ${escHtml(title)}</span>`;
  const body=document.createElement('div'); body.className='card-body'; body.textContent=summary;
  card.append(head, body);
  if(bundleId && reversible){
    const acts=document.createElement('div'); acts.className='card-actions';
    const u=document.createElement('button'); u.className='btn-undo'; u.textContent='Undo (Saga Rollback)';
    u.onclick=async()=>{
      u.disabled=true; u.textContent='Rolling back...';
      const r=await fetch('/app/api/undo/'+encodeURIComponent(bundleId),{method:'POST',credentials:'same-origin'});
      const res=await r.json().catch(()=>({message:'Rollback finished'}));
      acts.innerHTML='<span class="pill warn">'+escHtml(res.message||'Rolled back')+'</span>';
    };
    acts.appendChild(u); card.appendChild(acts);
  }
  $('feed').appendChild(card); $('feed').scrollTop=$('feed').scrollHeight;
}

function addDraftCard(draftId, to, subject, bodyText){
  const card=document.createElement('div'); card.className='card';
  const head=document.createElement('div'); head.className='card-title'; head.textContent='Editable Draft · Review & Send';
  const toIn=document.createElement('input'); toIn.className='draft-field'; toIn.value=to||''; toIn.placeholder='To';
  const subIn=document.createElement('input'); subIn.className='draft-field'; subIn.value=subject||''; subIn.placeholder='Subject';
  const bodyIn=document.createElement('textarea'); bodyIn.className='draft-field'; bodyIn.rows=4; bodyIn.value=bodyText||'';
  const acts=document.createElement('div'); acts.className='card-actions';
  const sendB=document.createElement('button'); sendB.className='btn-ok'; sendB.textContent='Approve & Send';
  sendB.onclick=()=>{
    sendPrompt(`Send this exact approved email:\nTo: ${toIn.value}\nSubject: ${subIn.value}\n\n${bodyIn.value}`);
    acts.innerHTML='<span class="pill on">Sent for delivery</span>';
  };
  const discB=document.createElement('button'); discB.className='btn-alt'; discB.textContent='Discard';
  discB.onclick=()=>{ card.remove(); };
  acts.append(sendB, discB);
  card.append(head, toIn, subIn, bodyIn, acts);
  $('feed').appendChild(card); $('feed').scrollTop=$('feed').scrollHeight;
}

function addSlotPicker(title, slots){
  const card=document.createElement('div'); card.className='card';
  const head=document.createElement('div'); head.className='card-title'; head.textContent=title||'Pick a Time Slot';
  const row=document.createElement('div'); row.className='card-actions';
  (slots||[]).forEach(slot=>{
    const b=document.createElement('button'); b.className='btn-alt'; b.textContent=slot;
    b.onclick=()=>{ sendPrompt('Book this time slot: '+slot); row.innerHTML='<span class="pill on">Selected: '+escHtml(slot)+'</span>'; };
    row.appendChild(b);
  });
  card.append(head, row); $('feed').appendChild(card); $('feed').scrollTop=$('feed').scrollHeight;
}

function renderSweepCard(report){
  const existing=$('card-life-sweep');
  if(existing) existing.remove();
  const card=document.createElement('div'); card.className='card'; card.id='card-life-sweep';
  const title=document.createElement('div'); title.className='card-title'; title.textContent='60-Second Life Sweep';
  card.appendChild(title);
  const dropped=report.dropped_balls||[], clashes=report.calendar_clashes||[], subs=report.subscription_alerts||[];
  const addSection=(label, items)=>{
    if(!items.length) return;
    const h=document.createElement('div'); h.className='sec-head'; h.textContent=label+' ('+items.length+')';
    const ul=document.createElement('ul'); ul.className='sweep-list';
    items.forEach(txt=>{ const li=document.createElement('li'); li.textContent=txt; ul.appendChild(li); });
    card.append(h, ul);
  };
  addSection('Dropped balls', dropped.map(d=>`${d.who}: ${d.subject} (${d.age_hours}h waiting)`));
  addSection('Calendar clashes', clashes.map(c=>`${c.event_a} overlaps ${c.event_b} · ${fmtWhen(c.when)}`));
  addSection('Recurring charges', subs.map(s=>`${s.merchant}: $${Number(s.amount_usd).toFixed(2)} (${s.reason})`));
  if(!dropped.length && !clashes.length && !subs.length){
    const p=document.createElement('div'); p.className='card-body'; p.textContent='All clear — no urgent dropped balls, calendar clashes, or charge spikes found.';
    card.appendChild(p);
  }
  const b=report.proposed_bundle;
  if(b && (b.steps||[]).length){
    const bh=document.createElement('div'); bh.className='sec-head'; bh.textContent='Ready 1-Tap Action Bundle';
    const ul=document.createElement('ul'); ul.className='sweep-list';
    b.steps.forEach(st=>{ const li=document.createElement('li'); li.textContent=st.summary||st.description||st.tool; ul.appendChild(li); });
    const acts=document.createElement('div'); acts.className='card-actions';
    const runBtn=document.createElement('button'); runBtn.className='btn-ok';
    runBtn.textContent=`Approve & Run Bundle (${b.steps.length} steps)`;
    runBtn.onclick=()=>{
      if(ws&&ws.readyState===1){
        ws.send(JSON.stringify({type:'message',text:`Execute my proposed Action Bundle ${b.id}: ${b.title}`}));
        runBtn.disabled=true; runBtn.textContent='Sent to Odysseus...';
      }
    };
    acts.appendChild(runBtn);
    card.append(bh, ul, acts);
  }
  $('feed').appendChild(card); $('feed').scrollTop=$('feed').scrollHeight;
}

function renderTrustCard(state){
  const t=(state&&state.trust)||{tier:1,name:'Co-Pilot',tagline:'',hard_floors:[]};
  let card=$('card-trust-ladder');
  if(!card){ card=document.createElement('div'); card.className='card'; card.id='card-trust-ladder'; $('feed').appendChild(card); }
  card.innerHTML='';
  const head=document.createElement('div'); head.className='card-title'; head.textContent='Trust Ladder & Hard Floors';
  const body=document.createElement('div'); body.className='card-body';
  body.textContent=`Active: Tier ${t.tier} — ${t.name}\n${t.tagline}`;
  const flHead=document.createElement('div'); flHead.className='sec-head'; flHead.textContent='Always Protected (Hard Floors)';
  const chips=document.createElement('div'); chips.className='chip-row';
  (t.hard_floors||[]).forEach(k=>{
    const sp=document.createElement('span'); sp.className='chip'; sp.textContent=FLOOR_LABELS[k]||k; chips.appendChild(sp);
  });
  card.append(head, body, flHead, chips);
  if(state&&state.meet_url){
    const linkRow=document.createElement('div'); linkRow.style.fontSize='13px'; linkRow.style.color='var(--muted)';
    linkRow.append('Agent scheduling link: ');
    const a=document.createElement('a'); a.href=state.meet_url; a.target='_blank'; a.rel='noopener'; a.textContent=state.meet_url;
    linkRow.appendChild(a); card.appendChild(linkRow);
  }
  const acts=document.createElement('div'); acts.className='card-actions';
  [{n:1,lbl:'Tier 1 · Co-Pilot'},{n:2,lbl:'Tier 2 · Chief of Staff'},{n:3,lbl:'Tier 3 · Autonomous'}].forEach(({n,lbl})=>{
    const b=document.createElement('button'); b.className=(t.tier===n?'btn-ok':'btn-alt');
    b.textContent=lbl;
    b.onclick=async()=>{
      const r=await fetch('/app/api/trust',{method:'POST',headers:{'Content-Type':'application/json'},credentials:'same-origin',body:JSON.stringify({trust_tier:n})});
      if(r.ok){ const upd=await r.json(); renderTrustCard(upd.state); loadToday(); }
    };
    acts.appendChild(b);
  });
  card.appendChild(acts);
  $('feed').scrollTop=$('feed').scrollHeight;
}

async function openConnections(){
  const r=await fetch('/app/api/today',{credentials:'same-origin'});
  if(!r.ok) return;
  const d=await r.json();
  cachedToday=d;
  const grid=$('connGrid'); grid.innerHTML='';
  (d.connections||[]).forEach(c=>{
    const tile=document.createElement('div'); tile.className='conn-tile';
    const cls=c.connected?'pill on':'pill';
    tile.innerHTML=`<div style="display:flex;justify-content:space-between;align-items:center"><strong>${escHtml(c.name)}</strong><span class="${cls}">${c.connected?'Live':'Setup'}</span></div><div style="font-size:12px;color:var(--muted)">${escHtml(c.detail||'')}</div>`;
    grid.appendChild(tile);
  });
  if(d.companion_cmd){
    $('compBox').style.display='block';
    $('compBox').innerHTML=`<strong>Pair Mac / Windows Companion:</strong><br><code style="color:#cbd5e1;word-break:break-word">${escHtml(d.companion_cmd)}</code>`;
  }
  $('connOverlay').classList.add('open');
}
$('connBtn').onclick=openConnections;
$('connClose').onclick=()=>$('connOverlay').classList.remove('open');

const COMMANDS=[
  {name:'Today at a Glance', hint:'Home briefing', fn:()=>loadToday()},
  {name:'Run 60-Second Life Sweep', hint:'Dropped balls, clashes, subs', fn:()=>$('sweepBtn').click()},
  {name:'Open Trust Ladder & Hard Floors', hint:'Tier 1-3 autonomy', fn:()=>$('trustBtn').click()},
  {name:'Connections Hub', hint:'Gmail, Calendar, Companion, Cards', fn:()=>openConnections()},
  {name:'Start Live Voice Orb', hint:'Full-duplex voice', fn:()=>$('micBtn').click()},
  {name:'Attach Screen / Camera Frame', hint:'Visual co-pilot', fn:()=>$('visionBtn').click()},
  {name:'Copy Agent Scheduling Link', hint:'/meet/<handle>', fn:()=>{ if(cachedToday&&cachedToday.meet_url){ navigator.clipboard?.writeText(cachedToday.meet_url); addMsg('sys','Copied scheduling link: '+cachedToday.meet_url); } }},
];
function renderCmds(filter=''){
  const q=filter.trim().toLowerCase();
  const list=$('cmdList'); list.innerHTML='';
  COMMANDS.filter(c=>!q||c.name.toLowerCase().includes(q)||c.hint.toLowerCase().includes(q)).forEach((c,i)=>{
    const row=document.createElement('div'); row.className='cmd-item'+(i===0?' sel':'');
    row.innerHTML=`<span>${escHtml(c.name)}</span><span style="font-size:12px;color:var(--muted)">${escHtml(c.hint)}</span>`;
    row.onclick=()=>{ $('cmdOverlay').classList.remove('open'); c.fn(); };
    list.appendChild(row);
  });
}
function openCmdPalette(){ $('cmdOverlay').classList.add('open'); $('cmdSearch').value=''; renderCmds(); setTimeout(()=>$('cmdSearch').focus(),20); }
$('cmdBtn').onclick=openCmdPalette;
$('cmdClose').onclick=()=>$('cmdOverlay').classList.remove('open');
$('cmdSearch').oninput=e=>renderCmds(e.target.value);
$('cmdSearch').onkeydown=e=>{
  if(e.key==='Enter'){ const first=$('cmdList').querySelector('.cmd-item'); if(first) first.click(); }
};
window.addEventListener('keydown',e=>{
  if((e.ctrlKey||e.metaKey)&&e.key.toLowerCase()==='k'){ e.preventDefault(); if($('shell').style.display==='flex') openCmdPalette(); }
  if(e.key==='Escape'){ $('cmdOverlay').classList.remove('open'); $('connOverlay').classList.remove('open'); if(voiceMode) stopVoice(); }
});

$('todayBtn').onclick=loadToday;
$('sweepBtn').onclick=async()=>{
  try{
    const r=await fetch('/app/api/onboarding/sweep',{method:'POST',headers:{'Content-Type':'application/json'},credentials:'same-origin',body:'{}'});
    if(!r.ok){ addMsg('sys','Life Sweep is not enabled yet.'); return; }
    const d=await r.json();
    renderSweepCard(d.report||{});
  }catch{ addMsg('sys','Could not run Life Sweep.'); }
};
$('trustBtn').onclick=async()=>{
  try{
    const r=await fetch('/app/api/onboarding',{credentials:'same-origin'});
    if(!r.ok){ addMsg('sys','Trust Ladder is not enabled yet.'); return; }
    const d=await r.json();
    renderTrustCard(d.state||{});
  }catch{ addMsg('sys','Could not load Trust Ladder.'); }
};
function addTakeover(sid, url, reason, b64){
  const card=document.createElement('div'); card.className='card';
  const t=document.createElement('div'); t.className='card-title'; t.textContent='Live Browser Takeover ('+reason+')';
  const b=document.createElement('div'); b.className='card-body'; b.textContent='Paused on '+url+' (session '+sid+'). Complete verification directly, then click Resume.';
  card.append(t,b);
  if(b64){ const img=document.createElement('img'); img.src='data:image/png;base64,'+b64; img.style.maxWidth='100%'; img.style.borderRadius='8px'; card.appendChild(img); }
  const btn=document.createElement('button'); btn.className='btn-ok'; btn.textContent='I finished verification — Resume';
  btn.onclick=()=>{ if(ws&&ws.readyState===1) ws.send(JSON.stringify({type:'message',text:'I completed verification on browser session '+sid+'. Please continue.'})); btn.disabled=true; };
  card.appendChild(btn); $('feed').appendChild(card); $('feed').scrollTop=$('feed').scrollHeight;
}
function addCard(id, text, thread){
  const card=document.createElement('div'); card.className='card'; card.id='card-'+id;
  const t=document.createElement('div'); t.className='card-title'; t.textContent='Approval Required (Two-Lock Gate)';
  const b=document.createElement('div'); b.className='card-body'; b.textContent=text;
  const a=document.createElement('div'); a.className='card-actions';
  const sendDec=(ok,th)=>{
    if(ws && ws.readyState===1) ws.send(JSON.stringify({type:'decision',approval_id:id,approved:ok,thread:th}));
    a.innerHTML='<span class="pill">'+(ok?(th?'Approved (thread)':'Approved'):'Declined')+'</span>';
  };
  const b1=document.createElement('button'); b1.className='btn-ok'; b1.textContent='Approve'; b1.onclick=()=>sendDec(true,false);
  const b2=document.createElement('button'); b2.className='btn-no'; b2.textContent='Decline'; b2.onclick=()=>sendDec(false,false);
  a.append(b1,b2);
  if(thread){
    const b3=document.createElement('button'); b3.className='btn-alt'; b3.textContent='Approve Thread'; b3.onclick=()=>sendDec(true,true);
    a.append(b3);
  }
  card.append(t,b,a); $('feed').appendChild(card); $('feed').scrollTop=$('feed').scrollHeight;
}
async function refreshStatus(){
  try{
    const r=await fetch('/app/api/status',{credentials:'same-origin'});
    if(!r.ok) return false;
    const d=await r.json();
    $('barText').textContent=`Runtime: ${d.runtime} | Open goals: ${d.open_goals} | Devices: ${d.devices}`;
    if($('scoutBtn')) $('scoutBtn').style.display=d.sourcing_enabled?'inline-block':'none';
    return true;
  }catch{return false;}
}
function connect(){
  const proto=location.protocol==='https:'?'wss:':'ws:';
  ws=new WebSocket(proto+'//'+location.host+'/app/ws');
  ws.onopen=()=>{$('conn').textContent='live'; $('conn').className='pill on'; refreshStatus(); loadToday();};
  ws.onclose=()=>{$('conn').textContent='offline'; $('conn').className='pill'; setTimeout(connect,3000);};
  ws.onmessage=ev=>{
    const m=JSON.parse(ev.data);
    if(m.type==='draft'){
      if(!drafts[m.draft_id]) drafts[m.draft_id]=addMsg('bot','');
      drafts[m.draft_id].innerHTML=renderMd(m.text);
      $('feed').scrollTop=$('feed').scrollHeight;
    } else if(m.type==='step'){
      updateTrace(m.label, !!m.done);
    } else if(m.type==='message'){
      updateTrace('', true);
      Object.values(drafts).forEach(el=>el.remove()); drafts={};
      addMsg('bot', m.text); refreshStatus();
      if(voiceMode){
        $('voiceCaption').textContent=m.text.slice(0,260);
        if('speechSynthesis' in window){ try{ speechSynthesis.cancel(); speechSynthesis.speak(new SpeechSynthesisUtterance(m.text.slice(0,400))); }catch{} }
      }
    } else if(m.type==='ask'){
      addCard(m.approval_id, m.text, !!m.thread);
    } else if(m.type==='receipt'){
      addReceiptCard(m.title, m.summary, m.bundle_id, !!m.reversible);
    } else if(m.type==='draft_card'){
      addDraftCard(m.draft_id, m.to, m.subject, m.body);
    } else if(m.type==='slot_picker'){
      addSlotPicker(m.title, m.slots);
    } else if(m.type==='canvas'){
      showCanvas(m.title, m.html);
    } else if(m.type==='takeover'){
      addTakeover(m.session_id, m.url, m.reason, m.image_b64);
    } else if(m.type==='file'){
      addMsg('sys', `File ready: ${m.name} (${m.bytes} bytes)`);
    } else if(m.type==='notice'){
      addMsg('sys', m.text);
    }
  };
}
function stopVoice(){
  voiceMode=false;
  if(rec){ try{ rec.stop(); }catch{} rec=null; }
  if('speechSynthesis' in window){ try{ speechSynthesis.cancel(); }catch{} }
  $('micBtn').classList.remove('live'); $('micBtn').textContent='Mic';
  $('voiceOverlay').classList.remove('open');
}
$('voiceStopBtn').onclick=stopVoice;
$('micBtn').onclick=async()=>{
  if(voiceMode){ stopVoice(); return; }
  voiceMode=true; $('micBtn').classList.add('live'); $('micBtn').textContent='Live';
  $('voiceOverlay').classList.add('open');
  $('voiceCaption').textContent='Connecting voice session...';
  try{
    const r=await fetch('/app/api/voice/session',{method:'POST',credentials:'same-origin'});
    const d=r.ok ? await r.json() : {mode:'browser_speech'};
    $('voiceModeBadge').textContent=d.mode==='webrtc_realtime' ? 'WebRTC Realtime Audio Ready' : 'Live Speech-to-Speech Ready';
  }catch{ $('voiceModeBadge').textContent='Live Speech-to-Speech Ready'; }
  const SR=window.SpeechRecognition||window.webkitSpeechRecognition;
  if(!SR){ $('voiceTitle').textContent='Voice Mode'; $('voiceCaption').textContent='Browser microphone recognition is not supported here — type in chat anytime.'; return; }
  $('voiceTitle').textContent='Listening...';
  $('voiceCaption').textContent='Listening — speak naturally...';
  rec=new SR(); rec.lang='en-US'; rec.continuous=false; rec.interimResults=true;
  rec.onresult=e=>{
    const res=e.results[e.results.length-1];
    const said=res[0].transcript;
    $('voiceCaption').textContent=said;
    if(res.isFinal && said && ws && ws.readyState===1){ addMsg('user', said); ws.send(JSON.stringify({type:'message',text:said})); }
  };
  rec.onerror=()=>{ $('voiceTitle').textContent='Voice Mode'; $('voiceCaption').textContent='Microphone permission needed or unavailable.'; };
  rec.start();
};
$('visionClear').onclick=()=>{ pendingVisionB64=''; $('visionBar').style.display='none'; };
$('visionBtn').onclick=async()=>{
  try{
    const stream=await (navigator.mediaDevices.getDisplayMedia ? navigator.mediaDevices.getDisplayMedia({video:true}) : navigator.mediaDevices.getUserMedia({video:true}));
    const v=document.createElement('video'); v.srcObject=stream; await v.play();
    const c=document.createElement('canvas'); c.width=Math.min(1280,v.videoWidth||1280); c.height=Math.round(c.width*(v.videoHeight||720)/(v.videoWidth||1280));
    c.getContext('2d').drawImage(v,0,0,c.width,c.height);
    stream.getTracks().forEach(t=>t.stop());
    const dataUrl=c.toDataURL('image/png');
    pendingVisionB64=dataUrl.split(',')[1];
    $('visionThumb').src=dataUrl;
    $('visionBar').style.display='flex';
    $('input').focus();
  }catch(e){ addMsg('sys','Screen/camera capture cancelled or unavailable.'); }
};
async function boot(){
  if(await refreshStatus()){
    $('login').style.display='none'; $('shell').style.display='flex';
    ['todayBtn','sweepBtn','trustBtn','connBtn','cmdBtn'].forEach(id=>$(id).style.display='inline-block');
    connect();
  } else {
    $('login').style.display='flex'; $('shell').style.display='none';
    ['todayBtn','sweepBtn','trustBtn','connBtn','cmdBtn'].forEach(id=>$(id).style.display='none');
    $('conn').textContent='locked';
  }
}
$('loginBtn').onclick=async()=>{
  $('loginErr').textContent='';
  const r=await fetch('/app/auth',{method:'POST',headers:{'Content-Type':'application/json'},credentials:'same-origin',body:JSON.stringify({token:$('tok').value})});
  if(r.ok){ $('tok').value=''; boot(); } else { $('loginErr').textContent='Invalid token.'; }
};
$('composer').onsubmit=e=>{
  e.preventDefault();
  const txt=$('input').value.trim();
  if(!ws || ws.readyState!==1) return;
  if(pendingVisionB64){
    const prompt=txt||'Look at my screen/camera frame and help me with what is shown.';
    addMsg('user','[Shared live frame] '+prompt);
    ws.send(JSON.stringify({type:'vision_frame',image_b64:pendingVisionB64,prompt}));
    pendingVisionB64=''; $('visionBar').style.display='none'; $('input').value='';
    return;
  }
  if(!txt) return;
  sendPrompt(txt);
  $('input').value='';
};
$('stopBtn').onclick=()=>{ if(ws && ws.readyState===1) ws.send(JSON.stringify({type:'message',text:'/stop'})); };
boot();
</script>
</body>
</html>
"""


class WebChatSession:
    """Implements the Odysseus `Chat` + `ChannelAdapter` interface over active Web PWA WebSockets."""

    name = "web"
    supports_buttons = True
    supports_files = True

    def __init__(self, sockets: set[Any], journal: Journal):
        self._sockets = sockets
        self._journal = journal

    async def _broadcast(self, payload: dict[str, Any]) -> None:
        dead = []
        for ws in list(self._sockets):
            try:
                await ws.send_json(payload)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self._sockets.discard(ws)

    async def send(self, text: str) -> None:
        await self._broadcast({"type": "message", "text": str(text)})

    async def draft(self, draft_id: int, text: str) -> None:
        await self._broadcast({"type": "draft", "draft_id": int(draft_id), "text": str(text)})

    async def step(self, label: str, done: bool = False) -> None:
        await self._broadcast({"type": "step", "label": str(label)[:140], "done": bool(done)})

    async def receipt(self, title: str, summary: str, *, bundle_id: str = "", reversible: bool = False) -> None:
        await self._broadcast({
            "type": "receipt",
            "title": str(title)[:120],
            "summary": str(summary)[:400],
            "bundle_id": str(bundle_id)[:64],
            "reversible": bool(reversible),
        })

    async def draft_card(self, draft_id: str, *, to: str, subject: str, body: str) -> None:
        await self._broadcast({
            "type": "draft_card",
            "draft_id": str(draft_id)[:64],
            "to": str(to)[:200],
            "subject": str(subject)[:200],
            "body": str(body)[:4000],
        })

    async def slot_picker(self, title: str, slots: list[str]) -> None:
        await self._broadcast({
            "type": "slot_picker",
            "title": str(title)[:120],
            "slots": [str(s)[:80] for s in (slots or [])[:8]],
        })

    async def canvas(self, title: str, html: str) -> None:
        await self._broadcast({"type": "canvas", "title": str(title)[:120], "html": str(html)[:500_000]})

    async def takeover(self, session_id: str, url: str, reason: str, png_bytes: bytes = b"") -> None:
        await self._broadcast({
            "type": "takeover",
            "session_id": str(session_id),
            "url": str(url)[:400],
            "reason": str(reason)[:120],
            "image_b64": base64.b64encode(png_bytes).decode("ascii") if png_bytes else "",
        })

    async def ask(self, text: str, approval_id: str, thread: bool = False) -> None:
        await self._broadcast({"type": "ask", "approval_id": str(approval_id), "text": str(text), "thread": bool(thread)})

    async def send_file(self, name: str, data: bytes, caption: str = "") -> None:
        await self._broadcast({
            "type": "file",
            "name": name,
            "bytes": len(data),
            "caption": caption,
            "b64": base64.b64encode(data).decode("ascii") if len(data) <= 2 * 1024 * 1024 else "",
        })


class WebAppChannel:
    """Serves `/app` PWA, `/app/auth`, `/app/api/*`, `/meet/*`, `/saas/*`, and `/app/ws` behind Odysseus's Door."""

    def __init__(
        self,
        token: str,
        owner_id: int,
        conversation: Any,
        journal: Journal,
        *,
        status_provider: Callable[[], dict[str, Any]] | None = None,
        openai_api_key: str = "",
        xai_api_key: str = "",
        voice_token_minter: Callable[[str], Any] | None = None,
        onboarding: Any = None,
        saas: Any = None,
        bundles: Any = None,
        goals: Any = None,
        sourcing: Any = None,
        connections_provider: Callable[[], list[dict[str, Any]]] | None = None,
        public_url: str = "",
        clock: Callable[[], float] = time.time,
    ):
        self._token = str(token or "").strip()
        self._owner_id = int(owner_id)
        self._conversation = conversation
        self._journal = journal
        self._status_provider = status_provider
        self._openai_key = openai_api_key.strip()
        self._xai_key = xai_api_key.strip()
        self._voice_minter = voice_token_minter
        self._onboarding = onboarding
        self._saas = saas
        self._bundles = bundles
        self._goals = goals
        self._sourcing = sourcing
        self._connections_provider = connections_provider
        self._public_url = str(public_url or "").rstrip("/")
        self._clock = clock
        self._sessions: dict[str, float] = {}     # sha256(session_cookie) -> expires_at
        self._sockets: set[Any] = set()
        self._chat = WebChatSession(self._sockets, journal)
        self._tasks: set[asyncio.Task] = set()

    @property
    def offered(self) -> bool:
        return bool(self._token)

    def chat(self) -> WebChatSession:
        return self._chat

    def _hash(self, val: str) -> str:
        return hashlib.sha256(val.encode("utf-8")).hexdigest()

    def _issue_session(self) -> str:
        now = self._clock()
        self._sessions = {k: exp for k, exp in self._sessions.items() if exp > now}
        while len(self._sessions) >= MAX_SESSIONS:
            oldest = min(self._sessions, key=self._sessions.get)
            self._sessions.pop(oldest, None)
        sid = secrets.token_urlsafe(32)
        self._sessions[self._hash(sid)] = now + SESSION_TTL_S
        return sid

    def is_authenticated(self, request: Any) -> bool:
        if not self._token:
            return False
        auth = str(request.headers.get("Authorization") or "")
        if auth.startswith("Bearer "):
            if hmac.compare_digest(auth[7:].strip(), self._token):
                return True
        cookie = str(request.cookies.get(COOKIE_NAME) or "")
        if cookie:
            exp = self._sessions.get(self._hash(cookie), 0.0)
            if exp > self._clock():
                return True
        return False

    def attach(self, door: Any) -> Callable[[], None]:
        if door is None or not self.offered:
            return lambda: None
        unsub = [
            door.route("GET", "/app", self._handle_index),
            door.route("GET", "/app/manifest.json", self._handle_manifest),
            door.route("POST", "/app/auth", self._handle_auth),
            door.route("GET", "/app/api/status", self._handle_status),
            door.route("GET", "/app/api/today", self._handle_today),
            door.route("POST", "/app/api/undo/{bundle_id}", self._handle_undo),
            door.route("POST", "/app/api/voice/session", self._handle_voice_session),
            door.route("GET", "/app/ws", self._handle_ws),
        ]
        if self._onboarding is not None:
            unsub.extend([
                door.route("GET", "/app/api/onboarding", self._handle_onboarding_get),
                door.route("POST", "/app/api/onboarding/sweep", self._handle_onboarding_sweep),
                door.route("POST", "/app/api/trust", self._handle_trust_update),
                door.route("POST", "/app/api/meet/{req_id}/decide", self._handle_meet_decide),
                door.route("GET", "/meet/{handle}", self._handle_meet_page),
                door.route("POST", "/meet/{handle}/request", self._handle_meet_request),
            ])
        if self._saas is not None:
            unsub.extend([
                door.route("POST", "/saas/signup", self._handle_saas_signup),
                door.route("GET", "/app/api/billing", self._handle_billing),
                door.route("POST", "/webhooks/stripe", self._handle_stripe_webhook),
            ])
        if self._sourcing is not None:
            from ..scout_web import ScoutWeb
            unsub.extend(ScoutWeb(self._sourcing, auth_check=self.is_authenticated, journal=self._journal).attach(door))
        return lambda: [u() for u in unsub]

    async def _handle_index(self, request: Any) -> Any:
        from aiohttp import web
        return web.Response(text=WEB_HTML, content_type="text/html", headers=dict(SECURITY_HEADERS))

    async def _handle_manifest(self, request: Any) -> Any:
        from aiohttp import web
        return web.json_response(PWA_MANIFEST, headers={"Cache-Control": "no-store"})

    async def _handle_auth(self, request: Any) -> Any:
        from aiohttp import web
        if not self._token:
            return web.Response(status=403, text="web app disabled")
        try:
            body = await request.json()
        except Exception:
            return web.Response(status=400, text="invalid json")
        given = str((body or {}).get("token") or "").strip()
        if not given or not hmac.compare_digest(given, self._token):
            self._journal.write("web_app", action="auth", ok=False)
            return web.Response(status=401, text="unauthorized")
        sid = self._issue_session()
        resp = web.json_response({"ok": True}, headers={"Cache-Control": "no-store"})
        secure = str(request.headers.get("X-Forwarded-Proto") or request.scheme).lower() == "https"
        resp.set_cookie(COOKIE_NAME, sid, max_age=SESSION_TTL_S, httponly=True, samesite="Strict", secure=secure, path="/app")
        self._journal.write("web_app", action="auth", ok=True)
        return resp

    async def _handle_status(self, request: Any) -> Any:
        from aiohttp import web
        if not self.is_authenticated(request):
            return web.Response(status=401, text="unauthorized")
        info = self._status_provider() if self._status_provider is not None else {}
        return web.json_response(info, headers={"Cache-Control": "no-store"})

    async def _handle_today(self, request: Any) -> Any:
        from aiohttp import web
        if not self.is_authenticated(request):
            return web.Response(status=401, text="unauthorized")
        state = self._onboarding.get_state() if self._onboarding is not None else {"trust": {"tier": 1, "name": "Co-Pilot"}, "meet_url": ""}
        meet_reqs = [
            r for r in (self._onboarding.list_meet_requests(limit=15) if self._onboarding is not None else [])
            if r.get("status") == "pending"
        ]
        open_goals = self._goals.list(include_closed=False) if (self._goals is not None and hasattr(self._goals, "list")) else []
        recent_bundles = self._bundles.list_recent(limit=6) if (self._bundles is not None and hasattr(self._bundles, "list_recent")) else []
        connections = self._connections_provider() if self._connections_provider is not None else [
            {"name": "Web PWA & Voice", "connected": True, "detail": "Live WebSocket + Canvas"},
            {"name": "Federated A2A", "connected": True, "detail": "Ed25519 /.well-known/agent.json"},
            {"name": "Gmail & Calendar", "connected": False, "detail": "Not connected yet"},
            {"name": "Local Companion", "connected": False, "detail": "Mac / Windows desktop bridge"},
        ]
        base_url = self._public_url or "https://your-odysseus-domain"
        return web.json_response(
            {
                "trust": state.get("trust"),
                "meet_url": state.get("meet_url", ""),
                "pending_meet_requests": meet_reqs,
                "open_goals": open_goals,
                "recent_bundles": recent_bundles,
                "connections": connections,
                "companion_cmd": f"python -m odysseus.companion --url {base_url} --token $ODYSSEUS_COMPANION_TOKEN",
            },
            headers={"Cache-Control": "no-store"},
        )

    async def _handle_undo(self, request: Any) -> Any:
        from aiohttp import web
        if not self.is_authenticated(request):
            return web.Response(status=401, text="unauthorized")
        if self._bundles is None or not hasattr(self._bundles, "rollback"):
            return web.json_response({"ok": False, "message": "Action bundles are not enabled."}, status=404)
        bid = str(request.match_info.get("bundle_id") or "")
        ok, msg = await self._bundles.rollback(bid)
        return web.json_response({"ok": ok, "message": msg}, status=200 if ok else 400, headers={"Cache-Control": "no-store"})

    async def _handle_meet_decide(self, request: Any) -> Any:
        from aiohttp import web
        if not self.is_authenticated(request):
            return web.Response(status=401, text="unauthorized")
        rid = str(request.match_info.get("req_id") or "")
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "invalid json"}, status=400)
        try:
            updated = self._onboarding.decide_meet_request(rid, bool((body or {}).get("approved")))
        except KeyError as e:
            return web.json_response({"error": str(e)}, status=404)
        return web.json_response({"request": updated}, headers={"Cache-Control": "no-store"})

    async def _handle_voice_session(self, request: Any) -> Any:
        from aiohttp import web
        if not self.is_authenticated(request):
            return web.Response(status=401, text="unauthorized")
        if self._voice_minter is not None:
            minted = await self._voice_minter("openai" if self._openai_key else "xai")
            return web.json_response(minted, headers={"Cache-Control": "no-store"})
        if self._openai_key:
            try:
                import httpx
                async with httpx.AsyncClient(timeout=15.0) as client:
                    r = await client.post(
                        "https://api.openai.com/v1/realtime/sessions",
                        headers={"Authorization": f"Bearer {self._openai_key}", "Content-Type": "application/json"},
                        json={"model": "gpt-4o-realtime-preview", "voice": "verse"},
                    )
                    if r.status_code < 400:
                        data = r.json()
                        secret = (data.get("client_secret") or {}).get("value") or ""
                        if secret:
                            return web.json_response(
                                {"mode": "webrtc_realtime", "provider": "openai", "ephemeral_token": secret, "realtime_ready": True},
                                headers={"Cache-Control": "no-store"},
                            )
            except Exception as e:
                self._journal.write("web_app", action="voice_mint_fallback", error=type(e).__name__)
        return web.json_response(
            {"mode": "browser_speech", "ws_url": "/app/ws", "realtime_ready": True},
            headers={"Cache-Control": "no-store"},
        )

    async def _handle_onboarding_get(self, request: Any) -> Any:
        from aiohttp import web
        if not self.is_authenticated(request):
            return web.Response(status=401, text="unauthorized")
        state = self._onboarding.get_state()
        ledger = self._onboarding.activity_ledger(limit=25)
        meet_reqs = self._onboarding.list_meet_requests(limit=10)
        return web.json_response(
            {"state": state, "activity_ledger": ledger, "meet_requests": meet_reqs},
            headers={"Cache-Control": "no-store"},
        )

    async def _handle_onboarding_sweep(self, request: Any) -> Any:
        from aiohttp import web
        if not self.is_authenticated(request):
            return web.Response(status=401, text="unauthorized")
        try:
            body = await request.json()
        except Exception:
            body = {}
        signals = (body or {}).get("signals") if isinstance(body, dict) else None
        report = self._onboarding.run_life_sweep(signals=signals)
        return web.json_response(
            {"report": report.to_dict(), "chat_summary": report.format_chat()},
            headers={"Cache-Control": "no-store"},
        )

    async def _handle_trust_update(self, request: Any) -> Any:
        from aiohttp import web
        if not self.is_authenticated(request):
            return web.Response(status=401, text="unauthorized")
        try:
            body = await request.json()
        except Exception:
            return web.Response(status=400, text="invalid json")
        if not isinstance(body, dict):
            return web.Response(status=400, text="invalid payload")
        try:
            updated = self._onboarding.update_profile(
                display_name=body.get("display_name"),
                handle=body.get("handle"),
                trust_tier=body.get("trust_tier"),
                connected_apps=body.get("connected_apps"),
                approved_habits=body.get("approved_habits"),
                step=body.get("step"),
            )
        except ValueError as e:
            return web.json_response({"error": str(e)}, status=400)
        return web.json_response({"state": updated}, headers={"Cache-Control": "no-store"})

    async def _handle_meet_page(self, request: Any) -> Any:
        from aiohttp import web
        handle = str(request.match_info.get("handle") or "")
        page = self._onboarding.render_meet_html(handle)
        if page is None:
            return web.Response(status=404, text="not found")
        return web.Response(text=page, content_type="text/html", headers=dict(SECURITY_HEADERS))

    async def _handle_meet_request(self, request: Any) -> Any:
        from aiohttp import web
        handle = str(request.match_info.get("handle") or "")
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "invalid json"}, status=400)
        if not isinstance(body, dict):
            return web.json_response({"error": "invalid payload"}, status=400)
        try:
            res = self._onboarding.submit_meet_request(
                handle,
                requester_name=str(body.get("requester_name") or ""),
                requester_email=str(body.get("requester_email") or ""),
                proposed_slot=str(body.get("proposed_slot") or ""),
                topic=str(body.get("topic") or ""),
            )
        except KeyError:
            return web.json_response({"error": "unknown handle"}, status=404)
        except PermissionError as e:
            return web.json_response({"error": str(e)}, status=429)
        except ValueError as e:
            return web.json_response({"error": str(e)}, status=400)
        return web.json_response(res, status=201, headers={"Cache-Control": "no-store"})

    def _resolve_tenant_for_request(self, request: Any) -> str | None:
        if self.is_authenticated(request):
            return str(self._owner_id)
        if self._saas is not None:
            auth = str(request.headers.get("Authorization") or "")
            if auth.startswith("Bearer "):
                t = self._saas.authenticate_token(auth[7:].strip())
                if t is not None:
                    return str(t["tenant_id"])
        return None

    async def _handle_saas_signup(self, request: Any) -> Any:
        from aiohttp import web
        if self._saas is None or self._saas.mode != "managed":
            return web.json_response({"error": "managed signup is disabled on this self-hosted instance"}, status=403)
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "invalid json"}, status=400)
        if not isinstance(body, dict):
            return web.json_response({"error": "invalid payload"}, status=400)
        try:
            created = self._saas.signup(
                str(body.get("email") or ""),
                display_name=str(body.get("display_name") or ""),
                plan="free",
            )
        except ValueError as e:
            return web.json_response({"error": str(e)}, status=400)
        return web.json_response(created, status=201, headers={"Cache-Control": "no-store"})

    async def _handle_billing(self, request: Any) -> Any:
        from aiohttp import web
        tid = self._resolve_tenant_for_request(request)
        if tid is None:
            return web.Response(status=401, text="unauthorized")
        return web.json_response(self._saas.billing_summary(tid), headers={"Cache-Control": "no-store"})

    async def _handle_stripe_webhook(self, request: Any) -> Any:
        from aiohttp import web
        raw = await request.read()
        sig = str(request.headers.get("Stripe-Signature") or "")
        try:
            res = self._saas.handle_stripe_webhook(raw, sig)
        except PermissionError as e:
            return web.json_response({"error": str(e)}, status=401)
        except (ValueError, KeyError) as e:
            return web.json_response({"error": str(e)}, status=400)
        return web.json_response(res, headers={"Cache-Control": "no-store"})

    async def _handle_ws(self, request: Any) -> Any:
        from aiohttp import WSMsgType, web
        if not self.is_authenticated(request):
            return web.Response(status=401, text="unauthorized")
        ws = web.WebSocketResponse(heartbeat=30.0, max_msg_size=4 * 1024 * 1024)
        await ws.prepare(request)
        self._sockets.add(ws)
        self._journal.write("web_app", action="connect", clients=len(self._sockets))
        try:
            async for msg in ws:
                if msg.type != WSMsgType.TEXT:
                    continue
                try:
                    data = json.loads(msg.data)
                except ValueError:
                    continue
                if not isinstance(data, dict):
                    continue
                mtype = data.get("type")
                if mtype == "message":
                    text = str(data.get("text") or "").strip()
                    if text:
                        task = asyncio.create_task(self._conversation.handle(self._owner_id, text, self._chat))
                        self._tasks.add(task)
                        task.add_done_callback(self._tasks.discard)
                elif mtype == "vision_frame":
                    b64 = str(data.get("image_b64") or "")
                    prompt = str(data.get("prompt") or "Describe what is on screen and help me.").strip()[:1000]
                    if b64:
                        try:
                            raw_img = base64.b64decode(b64)
                        except Exception:
                            raw_img = b""
                        if raw_img and len(raw_img) <= 4 * 1024 * 1024:
                            task = asyncio.create_task(
                                self._conversation.handle(self._owner_id, prompt, self._chat, images=[("image/png", raw_img)])
                            )
                            self._tasks.add(task)
                            task.add_done_callback(self._tasks.discard)
                elif mtype == "decision":
                    aid = str(data.get("approval_id") or "")
                    approved = bool(data.get("approved"))
                    thread = bool(data.get("thread"))
                    if aid:
                        line = await self._conversation.handle_decision(self._owner_id, aid, approved, thread=thread)
                        if line:
                            await ws.send_json({"type": "notice", "text": line})
        finally:
            self._sockets.discard(ws)
            self._journal.write("web_app", action="disconnect", clients=len(self._sockets))
        return ws
