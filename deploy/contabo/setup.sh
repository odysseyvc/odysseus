#!/usr/bin/env bash
# Idempotent Contabo VPS bootstrap & deployment script for Odysseus (Ubuntu 22.04/24.04 / Debian 12).
# Usage (from repository root on your Contabo VPS):
#   bash deploy/contabo/setup.sh

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
COMPOSE_FILE="$REPO_ROOT/deploy/contabo/docker-compose.yml"
ENV_FILE="$REPO_ROOT/.env"

echo "==> [1/5] Checking Docker & Compose..."
if ! command -v docker >/dev/null 2>&1; then
    curl -fsSL https://get.docker.com | sh
    sudo systemctl enable --now docker
fi
if ! docker compose version >/dev/null 2>&1; then
    sudo apt-get update -y && sudo apt-get install -y docker-compose-plugin
fi

echo "==> [2/5] Hardening UFW firewall (allow 22, 80, 443 only)..."
if command -v ufw >/dev/null 2>&1; then
    sudo ufw default deny incoming
    sudo ufw default allow outgoing
    sudo ufw allow 22/tcp
    sudo ufw allow 80/tcp
    sudo ufw allow 443/tcp
    sudo ufw allow 443/udp
    sudo ufw --force enable
fi

echo "==> [3/5] Verifying .env permissions & domain config..."
if [ ! -f "$ENV_FILE" ]; then
    echo "ERROR: $ENV_FILE not found. Copy .env.example to .env and fill in your keys + ODYSSEUS_DOMAIN + ODYSSEUS_PUBLIC_URL."
    exit 1
fi
chmod 600 "$ENV_FILE"

set -a
# shellcheck disable=SC1090
source "$ENV_FILE"
set +a

if [ -z "${ODYSSEUS_DOMAIN:-}" ]; then
    echo "ERROR: Set ODYSSEUS_DOMAIN=bot.yourdomain.com in .env (and point its DNS A record to this Contabo VPS IP)."
    exit 1
fi
if [ -z "${ODYSSEUS_PUBLIC_URL:-}" ]; then
    echo "WARN: ODYSSEUS_PUBLIC_URL is unset; add ODYSSEUS_PUBLIC_URL=https://${ODYSSEUS_DOMAIN} to .env for live pages, OAuth callbacks, and webhooks."
fi

echo "==> [4/5] Building & starting Odysseus + Caddy TLS..."
docker compose --env-file "$ENV_FILE" -f "$COMPOSE_FILE" up -d --build --remove-orphans

echo "==> [5/5] Waiting for healthy status..."
for i in $(seq 1 30); do
    STATUS="$(docker inspect --format='{{.State.Health.Status}}' odysseus 2>/dev/null || echo starting)"
    if [ "$STATUS" = "healthy" ]; then
        echo "OK: Odysseus container is healthy!"
        break
    fi
    sleep 2
done

echo "==> Checking public HTTPS endpoint: https://${ODYSSEUS_DOMAIN}/health"
curl -fsS --max-time 15 "https://${ODYSSEUS_DOMAIN}/health" && echo "" || echo "WARN: HTTPS check pending DNS propagation or TLS issuance (check: docker logs odysseus-caddy)"
echo "==> Done! View logs with: docker compose -f deploy/contabo/docker-compose.yml logs -f"
