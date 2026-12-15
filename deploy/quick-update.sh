#!/usr/bin/env bash
# Tez yangilash: git pull + collectstatic + gunicorn restart
# Contabo VNC / SSH:
#   curl -fsSL https://raw.githubusercontent.com/fayzullo1231/tezpos_site/main/deploy/quick-update.sh | bash
set -euo pipefail

APP_DIR="${APP_DIR:-/opt/tezpos_site}"
BRANCH="${BRANCH:-main}"

cd "$APP_DIR"
git fetch origin
git checkout "$BRANCH"
git pull --ff-only origin "$BRANCH"

# shellcheck disable=SC1091
source .venv/bin/activate
pip install -q -r requirements.txt
python manage.py migrate --noinput
python manage.py collectstatic --noinput

systemctl restart tezpos-site
systemctl --no-pager is-active tezpos-site

# Nginx: cabinet AJAX timeout (Excel kunlik 504)
if [[ -f deploy/nginx-tez-pos.uz.conf ]] && [[ -d /etc/nginx/sites-available ]]; then
  cp -f deploy/nginx-tez-pos.uz.conf /etc/nginx/sites-available/tez-pos.uz
  if nginx -t 2>/dev/null; then
    systemctl reload nginx || true
  fi
fi

# Yolg‘on «Telegram topilmadi» — qayta qidirish
python manage.py reset_telegram_misses || true

if [ -f deploy/tezpos-debt-listener.service ]; then
  cp deploy/tezpos-debt-listener.service /etc/systemd/system/
  systemctl daemon-reload
  systemctl enable tezpos-debt-listener >/dev/null 2>&1 || true
  systemctl restart tezpos-debt-listener
  sleep 2
  systemctl --no-pager is-active tezpos-debt-listener || true
  echo "--- telegram_diag ---"
  python manage.py telegram_diag || true
  echo "--- listener log ---"
  journalctl -u tezpos-debt-listener -n 40 --no-pager || true
  echo "--- :18765 ---"
  ss -lntp 2>/dev/null | grep 18765 || netstat -lntp 2>/dev/null | grep 18765 || true
fi
if [ -f deploy/tezpos-debt-telegram.service ] && [ -f deploy/tezpos-debt-telegram.timer ]; then
  cp deploy/tezpos-debt-telegram.service /etc/systemd/system/
  cp deploy/tezpos-debt-telegram.timer /etc/systemd/system/
  systemctl daemon-reload
  systemctl enable --now tezpos-debt-telegram.timer >/dev/null 2>&1 || true
  systemctl --no-pager is-active tezpos-debt-telegram.timer || true
fi
git rev-parse --short HEAD
echo "OK: yangilandi"
