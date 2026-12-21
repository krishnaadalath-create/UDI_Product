#!/usr/bin/env bash
# Build and start the Compose stack with throw-away secrets, run scripts/smoke.py against it, tear it down. Usable locally and in CI. Needs docker compose and python3 with httpx.
set -euo pipefail
cd "$(dirname "$0")/.."
export WEB_PORT=${WEB_PORT:-18080}
ADMIN_EMAIL="owner@example.com"
ADMIN_PW="$(python3 -c 'import secrets;print("pw-"+secrets.token_urlsafe(18))')"   # not derived from the e-mail name, 12+ characters
cat > .env <<ENV
POSTGRES_PASSWORD=$(python3 -c 'import secrets;print(secrets.token_urlsafe(24))')
UDI_JWT_SECRET=$(python3 -c 'import secrets;print(secrets.token_urlsafe(48))')
UDI_SECRETS_KEY=$(python3 -c 'import base64,os;print(base64.urlsafe_b64encode(os.urandom(32)).decode())')
UDI_ORG_CODE=acme
UDI_ORG_NAME=Acme
UDI_ADMIN_EMAIL=$ADMIN_EMAIL
UDI_ADMIN_PASSWORD=$ADMIN_PW
UDI_PUBLIC_URL=http://localhost:$WEB_PORT
WEB_PORT=$WEB_PORT
ENV
cleanup() { status=$?; if [ $status -ne 0 ]; then docker compose logs --no-color --tail=80 || true; fi; docker compose down -v --remove-orphans || true; rm -f .env; exit $status; }
trap cleanup EXIT
docker compose up -d --build
python3 scripts/smoke.py --base "http://localhost:$WEB_PORT" --email "$ADMIN_EMAIL" --password "$ADMIN_PW" --out-dir /tmp --expect-web
