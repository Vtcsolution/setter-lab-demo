#!/usr/bin/env bash
# Update the demo on the server:  bash /var/www/setter-demo/deploy/update.sh
set -euo pipefail
cd /var/www/setter-demo
git pull --ff-only
.venv/bin/pip install -q -r requirements.txt
.venv/bin/python -m pytest -q -p no:cacheprovider
mkdir -p data && chown -R www-data:www-data data
systemctl restart setter-demo
sleep 3
curl -fsS http://127.0.0.1:8460/health && echo " - running"
