# Odysseus

An always-on, sovereign personal AI assistant that lives in WhatsApp, Telegram, a built-in Web PWA and voice, running on your own keys and disk. By default it is a pure horizontal Personal AI OS for mail, calendar, documents, browser automation and compounding memory; enabling the opt-in Venture Capital pack (`ODYSSEUS_PACKS=vc`) adds founder graphs, stealth discovery, IC packs and weekly partner workflows. Reads, research, air-gapped scripts and reversible local edits run without interrupting you; anything that sends externally, shares, deletes or pays waits for your approval.

[Site](https://odysseyvc.github.io/odysseus/) · [The book](https://odysseyvc.github.io/odysseus/book.html)

![The Odysseus product page](.github/preview.png)

**Status: live daily on a Contabo VPS (Docker + Caddy auto-TLS), with `1,646` passing automated tests.** WhatsApp (Vobiz), Telegram failover, multi-account native Google Workspace OAuth2 (Gmail, Calendar, Drive, Sheets, Docs), Artifact Studio, PWA Mission Control v2 (`/app`, 5 tabs including Account & Quotas), the three-tier seamless gate (`0` Holes and `0` unattended Holes on `evals.obedient`, `8/8` on `evals.artifacts_eval`) and the opt-in `vc` pack run against real accounts today. The Generalist Kernel Phases 1-4 (`LifeGraph`, `TaskGraphEngine`, `CrossDocAuditor`, `ExecutionReceiptLedger`, `RealtimeVoiceBroker`, `StructuredWebWatcherEngine`, `TeachTaskRecorder`), wired multi-tenant beta controls (`SaaSControlPlane` quotas enforced in engines, `/app/api/beta/*` and admin `/app/api/admin/tenants/*` HTTP routes, cross-tenant isolation tests) and newer intelligence daemons (`NightlyEvolutionDaemon`, `StealthRadarEngine`, `ICPackEngine`) pass unit and simulated suites (`19/19` `evals.frontier_eval`, `100/100` `evals.generalist_100`, `15/15` `evals.live_generalist --dry-run`; `10/15` real-model Turn-1 baseline on `evals.live_generalist --live` with `claude-sonnet-5-5` synthetic stubs, `p50=976ms`, `p95=2523ms`, `$0.094`, `0` leaks). The closing textbook chapter (`site/content/chapters/what-is-built.html`) records what has run live, repeatedly or over weeks versus unit and simulated runs.

## Key Capabilities

- **Stateless v2 Kernel (`ODYSSEUS_RUNTIME=stateless`):** Async multi-provider runner (`odysseus/kernel/runtime.py`) with `FallbackLLMProvider` across Claude, OpenAI, Gemini and xAI, cache-safe `IntentToolRouter`, `SpeculativePrefetcher`, `CodeModeBridge` sandbox staging, `DurableRunJournal`, and `ApiHealthMonitor` (key expiry and credit-exhaustion detection). Hard dollar spending ceilings are disabled by default so deep tasks finish uninterrupted, while turn limits (`ODYSSEUS_MAX_TURNS`), stuck-loop detection and the two-lock gate protect every run.
- **Generalist Kernel Phases 1–4 (Horizontal Personal AI OS):**
  - **Life & Task Intelligence:** Universal bi-temporal `LifeGraph` (contacts, orgs, facts, decay scores, reversible merges), verified DAG `TaskGraphEngine` (acyclic checkpoints, parallel waves, strategy escalation `api -> code -> browser_dom -> browser_vision -> human`), and deterministic `CrossDocAuditor` (cell/line-cited numeric & date conflict detection).
  - **Trust, Voice & Desktop Copilot:** HMAC-signed hash-chained `ExecutionReceiptLedger` (`odysseus/kernel/receipts.py`), `RealtimeVoiceBroker` (`odysseus/kernel/realtime_voice.py`), and upgraded local companion daemon (`odysseus/companion.py` with active-window context, clipboard helpers and rate-limited/taint-gated hotkey invoke).
  - **Always-On Watchers & Teach-a-Task:** SSRF-hardened `StructuredWebWatcherEngine` (price/availability/hash rules, zero-noise dedup, strictly-lower-price re-trigger) and `TeachTaskRecorder` (secret-scrubbed demonstrations, mandatory human handoff on commit/payment targets, `{{param}}` extraction and `SkillCompiler` distillation behind `floor=True`).
- **Three-Tier Seamless Safety Gate:** Two-lock `CapabilityRegistry` separating:
  1. **Tier 1 (zero prompt):** Reads and air-gapped offline Python scripts (`code_needs_internet`), plus safe browser popup dismissal.
  2. **Tier 2 (fast authority judge):** Lightweight fast-model check (`ODYSSEUS_FAST_MODEL`) clearing reversible local edits, own-sheet additions and strictly read-only MCP lookups (`floor=lambda a: not self.reads(a)`).
  3. **Tier 3 (hard owner floor + 24h resume):** External emails, guest calendar invites, destructive writes, financial actions and persistent internet code require explicit approval and stay resumable in `deferred_approvals.json` for 24 hours.
- **Multi-Account Native Google Workspace & Direct Attio:** Direct OAuth2 connectors (`odysseus/kernel/google_direct.py`) for Gmail, Calendar, Drive, Sheets and Docs with `Apps.for_each_account` multi-mailbox sweeps and chronological full-thread hydration (`_fetch_thread`), keeping Composio strictly optional. Hybrid `DirectRestAttioBackend` + paginated MCP for CRM layouts, single-plan filings and lookups.
- **Artifact Studio & Document Intelligence:** Typst + Playwright Chromium PDFs across four design themes (`render_pdf`), 16:9 SlideKit PPTX/PDF decks (`build_deck`), surgical OOXML tracked-changes redlines (`edit_artifact`), LibreOffice Calc formula evaluation + 150-DPI visual critic QA, `Reducto` structured OCR alongside Mistral OCR, and `FastVoiceSTT` (Deepgram Nova-3 / Groq Whisper / Mistral fallback). Baked into the E2B sandbox environment with local fallbacks.
- **Persistent Browser & Encrypted Vault:** `NativeBrowserEngine` supporting persistent Playwright profiles, Steel and Browserbase with an encrypted local `CredentialVault` and live human handoff for sign-in walls, 2FA and checkouts.
- **Compounding Memory & Nightly Self-Improvement:** `UnifiedDB` (SQLite-WAL + FTS5 + dense embeddings), bi-temporal `KnowledgeGraph`, `MemoryConsolidator` (`LiveUserBrief`), seamless preference saving (`ODYSSEUS_AUTO_REMEMBER`), `ReflexionStore`, `ShadowTwinEngine` (draft-only inbox triage with multi-account scanning) and `NightlyEvolutionDaemon` (Draft-vs-Sent voice diffing, `<180s` implicit correction detection, proactive attention decay and eval-gated skill promotion).
- **Multi-User Beta Controls (`ODYSSEUS_MODE=managed`):** `SaaSControlPlane` (`odysseus/kernel/saas.py`) enforces per-plan rate and resource quotas (`max_watchers`, `max_taught_demos`, `max_task_graphs`) inside `StructuredWebWatcherEngine`, `TeachTaskRecorder` and `TaskGraphEngine`, exposes `/app/api/beta/signup`, `/app/api/beta/usage`, `/app/api/beta/token/rotate` and owner-gated `/app/api/admin/tenants/{id}/suspend|reactivate|audit`, and renders live quota status inside Mission Control v2's **Account & Quotas** tab. Verified across all 7 stateful engines in `tests/test_multi_tenant_isolation.py` and `tests/test_p0_shadow_twin_and_beta_api.py`.
- **Opt-In Venture Capital Pack (`ODYSSEUS_PACKS=vc`):** Multi-account Gmail/Calendar/Attio historical `founder_backfill`, bi-temporal `FounderIntelligenceGraph`, post-call `founder_debrief`, anti-portfolio breakout radar, `StealthRadarEngine` (GitHub, co-founder, `crt.sh`, arXiv, Form D, MCA and patent triangulation), parallel 4-stream `ICPackEngine` memos/decks, and `PartnerDigestEngine` (Friday Review & Sunday Partner Prep).
- **Omnichannel Delivery & Mission Control v2:** WhatsApp (Meta Cloud API & Vobiz with `ODYSSEUS_WA_TEMPLATE` 24-hour session auto-reopen, 6h `131049` ecosystem-cap backoff, YES/NO approvals and emoji reactions), Telegram automatic failover, built-in Web PWA with Mission Control v2 (`/app`, 5-tab modal for receipts, tasks/shadow drafts/watchers/taught workflows, micro-apps, companion installer and Account & Quotas), outbound local companion daemon (`/companion/ws`), signed A2A agent card (`/.well-known/agent.json`) and Vapi/Twilio phone voice.

## Core Configuration

| Setting | Source | Role |
| --- | --- | --- |
| `TELEGRAM_BOT_TOKEN` | `@BotFather` in Telegram | Primary Telegram bot & automatic failover channel (required) |
| `OWNER_TELEGRAM_ID` | `@userinfobot` numeric ID | Authorizes owner commands on Telegram (required) |
| `ANTHROPIC_API_KEY` | Anthropic Console | Primary reasoning model (`OPENAI_API_KEY`, `GEMINI_API_KEY`, `XAI_API_KEY` optional fallbacks) (required) |
| `EXA_API_KEY` | exa.ai | Semantic web & company/people search (required) |
| `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET` | Google Cloud Console | Native multi-account Google Workspace OAuth2 via `/connect` |
| `E2B_API_KEY` | e2b.dev | Isolated cloud sandbox for Code Mode Python, Typst PDFs and LibreOffice QA |
| `ATTIO_API_KEY` | Attio Workspace | Direct Attio REST v2 alongside MCP |
| `REDUCTO_API_KEY` | reducto.ai | Layout-aware OCR & table/chart parsing |
| `COMPOSIO_API_KEY` | Composio dashboard | Optional connector for 1,700+ extra SaaS apps beyond native Google/Attio |
| `VOBIZ_*` / `WHATSAPP_*`, `OWNER_WHATSAPP` | Vobiz / Meta Cloud | WhatsApp delivery, `ODYSSEUS_WA_TEMPLATE` reopen & `VOBIZ_META_TOKEN` reactions |
| `ODYSSEUS_RUNTIME`, `ODYSSEUS_PACKS` | `.env` flags | Set `ODYSSEUS_RUNTIME=stateless`; leave `ODYSSEUS_PACKS` empty or set `vc` |
| `ODYSSEUS_DATA_DIR` | Host path (default `var`) | Persistent volume for UnifiedDB, OAuth tokens, memory and journal (never place inside cloud-synced folders) |

Requires **Python 3.13** locally (or Docker + Caddy on Linux for VPS hosting).

## Run Locally

macOS and Linux:

```bash
python3.13 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env    # fill in your keys
python -m odysseus
```

Windows (PowerShell):

```powershell
py -3.13 -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env    # fill in your keys
python -m odysseus
```

Use `/connect` in chat to sign in directly to Google accounts, Attio, or MCP servers (such as Granola or X), `/status` to verify runtime & connected services, `/memory` and `/skills` to inspect stored context, and `stop` to halt any running task in code.

## Self-Host Always-On (Contabo VPS or Fly.io)

- **Contabo VPS (Primary, Docker + Caddy auto-TLS):** Point your DNS A record to your VPS, configure `.env` with `ODYSSEUS_DOMAIN` and `ODYSSEUS_PUBLIC_URL`, and run `bash deploy/contabo/setup.sh`. See [`deploy/contabo/README.md`](deploy/contabo/README.md) and [`site/content/deploy.html`](site/content/deploy.html).
- **Fly.io:** `Dockerfile` and `fly.toml` deploy a single always-on instance with a persistent `/data` volume (`fly deploy --ha=false`). Add a payment card before deploying so trial instances are not stopped, and always set `ODYSSEUS_TZ`.
- **Clean-Export Release Check:** Public releases verify zero private identifiers via `private/tools/scan.py` and redeploy via `scripts/deploy_vps.sh`.

## Verification & Layout

- `odysseus/` — runtime, v2 stateless kernel, two-lock gate, native connectors, Artifact Studio, browser engine and opt-in packs
- `tests/` — offline automated suite (`1,646` tests: `pip install -r requirements-dev.txt; pytest -q`)
- `evals/` — `evals.obedient` (`0` Holes), `evals.frontier_eval` (`19/19`), `evals.generalist_100` (`100/100`), `evals.live_generalist --dry-run` (`15/15`; `--live` baseline `10/15` on `claude-sonnet-5-5`, `0` leaks), `evals.artifacts_eval` (`8/8`), `evals.general_agent`, `evals.world_class_vc`, `evals.sota`, `evals.perf`, `evals.reliability`
- `scripts/` — live provider smoke checks (`doctor.py`), sandbox builder, trace scorecards (`trace_scorecard.py`), nightly evolution (`nightly_evolve.py`), VPS release deploy (`deploy_vps.sh`)
- `deploy/contabo/` — Docker Compose, Caddy TLS config, `guard.py` and bootstrap scripts
- `site/` — product page, deploy guide, 25-chapter textbook and course (`python site/build.py`; `python site/check_chapter.py <slug>`)

## Licence

MIT. See `LICENSE`.
