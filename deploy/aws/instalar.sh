#!/usr/bin/env bash
# Instala o Observa SP em /srv/observa e /var/www/observa. Requer o .env já em /tmp/observa.env.
set -euo pipefail
sudo mkdir -p /srv/observa/backend /srv/observa/dados /var/www/observa
sudo chown -R ubuntu:ubuntu /srv/observa
tar -xzf /tmp/backend.tgz -C /srv/observa/backend
cp /tmp/wsgi.py /tmp/coletor_servidor.py /srv/observa/backend/
install -m 600 /tmp/observa.env /srv/observa/backend/.env
sudo tar -xzf /tmp/frontend.tgz -C /var/www/observa
# Mesma origem: a API fica atrás do nginx em /backend/.
echo "export const API_BASE = new URL('/backend/', location.href).href;" | sudo tee /var/www/observa/js/comum/config.mjs >/dev/null

if [ ! -f /swapfile ]; then
  sudo fallocate -l 1G /swapfile && sudo chmod 600 /swapfile && sudo mkswap /swapfile >/dev/null && sudo swapon /swapfile
  echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab >/dev/null
fi
sudo apt-get update -qq
sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq python3-venv python3-dev build-essential >/dev/null
[ -d /srv/observa/venv ] || python3 -m venv /srv/observa/venv
/srv/observa/venv/bin/pip install -q --upgrade pip
grep -v '^pytest' /srv/observa/backend/requirements.txt > /tmp/req-servidor.txt
/srv/observa/venv/bin/pip install -q --no-cache-dir -r /tmp/req-servidor.txt gunicorn

sudo cp /tmp/observa-api.service /tmp/observa-coletor.service /etc/systemd/system/
sudo cp /tmp/observa.nginx /etc/nginx/sites-available/observa
sudo ln -sf /etc/nginx/sites-available/observa /etc/nginx/sites-enabled/observa
sudo systemctl daemon-reload
sudo systemctl enable --now observa-coletor
sleep 5
sudo systemctl enable --now observa-api
sudo nginx -t && sudo systemctl reload nginx
echo "INSTALADO"
