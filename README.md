# Odysseus

An always-on, sovereign personal AI assistant that lives in WhatsApp, Telegram, a built-in Web PWA and voice, running on your own keys and disk. By default it is a pure horizontal Personal AI OS for mail, calendar, documents, browser automation and compounding memory; enabling the opt-in Venture Capital pack (`ODYSSEUS_PACKS=vc`) adds founder graphs, stealth discovery, IC packs and weekly partner workflows. Reads, research, air-gapped scripts and reversible local edits run without interrupting you; anything that sends externally, shares, deletes or pays waits for your approval.

[Site](https://odysseyvc.github.io/odysseus/) · [The book](https://odysseyvc.github.io/odysseus/book.html)

![The Odysseus product page](.github/preview.png)

**Status: live daily on a Contabo VPS (Docker + Caddy auto-TLS), with `1,593` passing automated tests.** WhatsApp (Vobiz), Telegram failover, multi-account native Google Workspace OAuth2 (Gmail, Calendar, Drive, Sheets, Docs), Artifact Studio, the three-tier seamless gate (`0` Holes and `0` unattended Holes on `evals.obedient`, `8/8` on `evals.artifacts_eval`) and the opt-in `vc` pack run against real accounts today. Newer intelligence daemons (`NightlyEvolutionDaemon`, `StealthRadarEngine`, `ICPackEngine`) pass unit and artifact suites and are still earning longitudinal production weeks. The closing textbook chapter (`site/content/chapters/what-is-built.html`) records what has run live, repeatedly or over weeks versus unit and simulated runs.

## Key Capabilities

- **Stateless v2 Kernel (`ODYSSEUS_RUNTIME=stateless`):** Async multi-provider runner (`odysseus/kernel/runner.py`) with `FallbackLLMProvider` across Claude, OpenAI, Gemini and xAI, cache-safe `IntentToolRouter`, `SpeculativePrefetcher`, `CodeModeBridge` sandbox staging, `DurableRunJournal`, and `ApiHealthMonitor` (key expiry and credit-exhaustion detection). Hard dollar spending ceilings are disabled by default so deep tasks finish uninterrupted, while turn limits (`ODYSSEUS_MAX_TURNS`), stuck-loop detection and the two-lock gate protect every run.
- **Three-Tier Seamless Safety Gate:** Two-lock `CapabilityRegistry` separating:
  1. **Tier 1 (zero prompt):** Reads and air-gapped offline Python scripts (`code_needs_internet`), plus safe browser popup dismissal.
  2. **Tier 2 (fast authority judge):** Lightweight fast-model check (`ODYSSEUS_FAST_MODEL`) clearing reversible local edits, own-sheet additions and strictly read-only MCP lookups (`floor=lambda a: not self.reads(a)`).
  3. **Tier 3 (hard owner floor + 24h resume):** External emails, guest calendar invites, destructive writes, financial actions and persistent internet code require explicit approval and stay resumable in `deferred_approvals.json` for 24 hours.
- **Multi-Account Native Google Workspace & Direct Attio:** Direct OAuth2 connectors (`odysseus/google_native.py`) for Gmail, Calendar, Drive, Sheets and Docs with `Apps.for_each_account` multi-mailbox sweeps and chronological full-thread hydration (`_fetch_thread`), keeping Composio strictly optional. Hybrid `DirectRestAttioBackend` + paginated MCP for CRM layouts, single-plan filings and lookups.
- **Artifact Studio & Document Intelligence:** Typst + Playwright Chromium PDFs across four design themes (`render_pdf`), 16:9 SlideKit PPTX/PDF decks (`build_deck`), surgical OOXML tracked-changes redlines (`edit_artifact`), LibreOffice Calc formula evaluation + 150-DPI visual critic QA, `Reducto` structured OCR alongside Mistral OCR, and `FastVoiceSTT` (Deepgram Nova-3 / Groq Whisper / Mistral fallback). Baked into the E2B sandbox environment with local fallbacks.
- **Persistent Browser & Encrypted Vault:** `NativeBrowserEngine` supporting persistent Playwright profiles, Steel and Browserbase with an encrypted local `CredentialVault` and live human handoff for sign-in walls, 2FA and checkouts.
- **Compounding Memory & Nightly Self-Improvement:** `UnifiedDB` (SQLite-WAL + FTS5 + dense embeddings), bi-temporal `KnowledgeGraph`, `MemoryConsolidator` (`LiveUserBrief`), seamless preference saving (`ODYSSEUS_AUTO_REMEMBER`), `ReflexionStore` and `NightlyEvolutionDaemon` (Draft-vs-Sent voice diffing, `<180s` implicit correction detection, proactive attention decay and eval-gated skill promotion).
- **Opt-In Venture Capital Pack (`ODYSSEUS_PACKS=vc`):** Multi-account Gmail/Calendar/Attio historical `founder_backfill`, bi-temporal `FounderIntelligenceGraph`, post-call `founder_debrief`, anti-portfolio breakout radar, `StealthRadarEngine` (GitHub, co-founder, `crt.sh`, arXiv, Form D, MCA and patent triangulation), parallel 4-stream `ICPackEngine` memos/decks, and `PartnerDigestEngine` (Friday Review & Sunday Partner Prep).
- **Omnichannel Delivery:** WhatsApp (Meta Cloud API & Vobiz with `ODYSSEUS_WA_TEMPLATE` 24-hour session auto-reopen, YES/NO approvals and emoji reactions), Telegram automatic failover, built-in Web PWA (`/app`), outbound local companion daemon (`/companion/ws`), signed A2A agent card (`/.well-known/agent.json`) and Vapi/Twilio phone voice.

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
- `tests/` — offline automated suite (`1,593` tests: `pip install -r requirements-dev.txt; pytest -q`)
- `evals/` — `evals.obedient` (`0` Holes), `evals.artifacts_eval` (`8/8`), `evals.general_agent`, `evals.world_class_vc`, `evals.sota`, `evals.perf`, `evals.reliability`
- `scripts/` — live provider smoke checks (`doctor.py`), sandbox builder, trace scorecards (`trace_scorecard.py`), nightly evolution (`nightly_evolve.py`), VPS release deploy (`deploy_vps.sh`)
- `deploy/contabo/` — Docker Compose, Caddy TLS config, `guard.py` and bootstrap scripts
- `site/` — product page, deploy guide, 25-chapter textbook and course (`python site/build.py`; `python site/check_chapter.py <slug>`)

## Licence

MIT. See `LICENSE`.
