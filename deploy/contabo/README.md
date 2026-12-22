# Deploying Odysseus on a Contabo VPS

This stack runs **Odysseus** (with `deploy/guard.py`, `restic` backups, and persistent `/data` storage) behind **Caddy** for automatic Let's Encrypt HTTPS and WebSocket proxying (`/companion/ws`, `/phone/webhook`, `/whatsapp`, `/linq`, `/vobiz`, `/p/<id>`, `/callback`).

## 1. Point DNS to Your Contabo VPS
Create an **A record** at your DNS provider pointing your chosen subdomain (for example, `bot.yourdomain.com`) to your Contabo VPS public IPv4 address.
*(No custom domain? You can use `<YOUR_IP>.nip.io` for instant free Let's Encrypt TLS.)*

## 2. Clone & Configure `.env` on the Contabo VPS
```bash
ssh root@YOUR_CONTABO_IP
git clone https://github.com/odysseyvc/odysseus.git /opt/odysseus
cd /opt/odysseus
cp .env.example .env
chmod 600 .env
nano .env
```

Add at minimum your core keys plus your Contabo domain:
```env
ODYSSEUS_DOMAIN=bot.yourdomain.com
ODYSSEUS_PUBLIC_URL=https://bot.yourdomain.com
ODYSSEUS_PORT=8080

# Core
TELEGRAM_BOT_TOKEN=...
OWNER_TELEGRAM_ID=...
ANTHROPIC_API_KEY=...
EXA_API_KEY=...

# Odysseus v2 Product & Runtime Settings
ODYSSEUS_RUNTIME=stateless          # zero-subprocess async multi-model runtime (1,000+ tenants)
ODYSSEUS_TOOL_ROUTING=on            # intent-scoped tool routing + dynamic find_capability
ODYSSEUS_FAST_MODEL=claude-sonnet-5-5  # optional fast model for short chat/follow-ups (<3s); auto-escalates to main model on Turn 2+ / deep work
ODYSSEUS_NOTIFY_ON=whatsapp         # WhatsApp-first proactive briefs & alerts (falls back to Telegram if 24h window closed)
ODYSSEUS_WA_TEMPLATE=assistant_update  # approved Meta template to re-open closed 24h WhatsApp windows
# ODYSSEUS_WEB_TOKEN=...            # leave unset for pure WhatsApp/Telegram-first mode (web app disabled)
ODYSSEUS_MODE=selfhost              # selfhost (BYOK sovereign) or managed (multi-tenant SaaS + Stripe metering)
# STRIPE_SECRET_KEY=...             # optional (managed mode billing)
# STRIPE_WEBHOOK_SECRET=...         # optional (verified /webhooks/stripe credit top-ups)
# ODYSSEUS_PACKS=                   # empty = pure horizontal personal AI OS (or e.g. vc,reading)

# Optional SOTA capabilities (each switches on automatically when set):
# E2B_API_KEY=...
# GOOGLE_CLIENT_ID=...
# GOOGLE_CLIENT_SECRET=...
# ATTIO_API_KEY=...
# REDUCTO_API_KEY=...
# COMPOSIO_API_KEY=...
# BROWSER_USE_API_KEY=...
# VOBIZ_META_TOKEN=...
# XAI_API_KEY=...
# GEMINI_API_KEY=...
# OPENAI_API_KEY=...
# VAPI_API_KEY=...
# VAPI_PHONE_NUMBER_ID=...
# VAPI_WEBHOOK_SECRET=...
# TWILIO_ACCOUNT_SID=...
# TWILIO_AUTH_TOKEN=...
# TWILIO_FROM_NUMBER=...
# OWNER_PHONE=...
# STRIPE_ISSUING_KEY=...
# STRIPE_CARDHOLDER_ID=...
# PRIVACY_API_KEY=...
# PLAID_CLIENT_ID=...
# PLAID_SECRET=...
# PLAID_ACCESS_TOKEN=...
# ODYSSEUS_COMPANION_TOKEN=...
```

## 3. Bootstrap & Launch (One Command)
```bash
bash deploy/contabo/setup.sh
```
This installs Docker if needed, configures `ufw` (allowing only SSH 22 and HTTPS/HTTP 80/443), enforces `chmod 600 .env`, builds the image, starts Odysseus + Caddy with automatic TLS, and verifies `https://bot.yourdomain.com/health`.

## 4. Verify Provider Readiness & Product Surfaces
```bash
docker exec -it odysseus python scripts/doctor.py --live
```
Once healthy, your live surfaces and operator checks are available at:
- **Health & Operator Status:** `https://bot.yourdomain.com/health` and `/status` via chat
- **Native Web PWA & Mission Control v2 (Chat + Shadow Drafts + Micro-Apps + Receipts/Watchers + Live Voice + Companion Installer):** `https://bot.yourdomain.com/app`
- **Multi-Tenant Beta Controls (`ODYSSEUS_MODE=managed`):** Per-plan rate and resource quotas (`max_watchers`, `max_taught_demos`, `max_task_graphs`), hashed token rotation, fail-closed tenant suspension/reactivation, and secret-free isolation audit snapshots across all 7 stateful kernel engines (`odysseus/kernel/saas.py`).
- **Personal Agent Scheduling Link (Humans + A2A):** `https://bot.yourdomain.com/meet/<your-handle>`
- **Federated A2A Agent Card (Ed25519 Signed):** `https://bot.yourdomain.com/.well-known/agent.json`

## 5. Connect Your Local Mac / Windows Companion Daemon
On your laptop (Mac or Windows):
```bash
python -m odysseus.companion --url https://bot.yourdomain.com --token "$ODYSSEUS_COMPANION_TOKEN"
```
This opens an encrypted outbound WebSocket to `/companion/ws` with zero inbound ports required on your laptop.

## 6. Updating Later (Zero-Friction)
```bash
cd /opt/odysseus && git pull && docker compose --env-file .env -f deploy/contabo/docker-compose.yml up -d --build
```
Your persistent data (`memory`, `goals.json`, `custom_tools/`, `pages_out/`, `schedule.db`, `journal.jsonl`) lives on the `odysseus_data` Docker volume and survives every rebuild.
