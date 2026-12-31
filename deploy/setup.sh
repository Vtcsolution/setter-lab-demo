#!/usr/bin/env bash
# First install on the server, run once as root:  bash /var/www/setter-demo/deploy/setup.sh
# Makes .env (copying the voice keys from the Finance Car demo on this server when they are there), the service, nginx and https.
set -euo pipefail
APP=/var/www/setter-demo
PORT=8460
DOMAIN=setter-demo.greatodeal.tech
cd "$APP"

if ! systemctl is-active --quiet setter-demo && ss -ltn | grep -q ":$PORT "; then
  echo "Port $PORT is already used by something else. Stop here and tell Claude."; exit 1
fi

python3 -m venv .venv
.venv/bin/pip install -q -r requirements.txt

if [ ! -f .env ]; then
  cp .env.example .env
  FC=/var/www/financecar-demo/.env
  if [ -f "$FC" ]; then
    for K in ANTHROPIC_API_KEY RETELL_API_KEY ULTRAVOX_API_KEY OPENAI_API_KEY ELEVENLABS_API_KEY VAPI_PUBLIC_KEY VAPI_API_KEY DEEPGRAM_API_KEY; do
      LINE=$(grep -E "^$K=." "$FC" | head -1 || true)
      [ -n "$LINE" ] && sed -i "s|^$K=.*|$(printf '%s' "$LINE" | sed 's/[|&]/\\&/g')|" .env && echo "Copied $K from the Finance Car demo."
    done
  fi
fi
mkdir -p data
chown -R www-data:www-data data .env && chmod 600 .env

.venv/bin/python -m pytest -q -p no:cacheprovider

cp deploy/setter-demo.service /etc/systemd/system/setter-demo.service
systemctl daemon-reload
systemctl enable -q setter-demo
systemctl restart setter-demo

cp deploy/nginx.conf /etc/nginx/sites-available/setter-demo.conf
ln -sf /etc/nginx/sites-available/setter-demo.conf /etc/nginx/sites-enabled/setter-demo.conf
nginx -t && systemctl reload nginx
certbot --nginx -d "$DOMAIN" --non-interactive --redirect || echo "https was not set up yet: point $DOMAIN to this server, then run: certbot --nginx -d $DOMAIN"

sleep 3
curl -fsS "http://127.0.0.1:$PORT/health" && echo " - running at https://$DOMAIN/lab"
