#!/usr/bin/env bash
# Виконується на сервері від root: ставить бота з /tmp/meawbot як службу, що сама запускається.
# У /tmp/meawbot мають бути bot.py, storage.py, texts.py, requirements.txt, а вперше ще .env і meawbot.db.
set -euo pipefail

SRC=/tmp/meawbot
APP=/opt/meawbot

apt-get update -q
apt-get install -y -q python3-venv
id meawbot >/dev/null 2>&1 || useradd --system --home "$APP" --shell /usr/sbin/nologin meawbot
systemctl stop meawbot 2>/dev/null || true
install -d -o meawbot -g meawbot -m 700 "$APP"
install -o meawbot -g meawbot -m 600 "$SRC"/{bot.py,storage.py,texts.py,requirements.txt} "$APP/"
# Під час оновлення токен і база на сервері лишаються як є.
for file in .env meawbot.db; do
  if [ -f "$SRC/$file" ] && [ ! -f "$APP/$file" ]; then
    install -o meawbot -g meawbot -m 600 "$SRC/$file" "$APP/"
  fi
done
rm -rf "$SRC"
[ -d "$APP/.venv" ] || python3 -m venv "$APP/.venv"
"$APP/.venv/bin/pip" install -q -r "$APP/requirements.txt"

cat > /etc/systemd/system/meawbot.service <<'UNIT'
[Unit]
Description=MeawBot
Wants=network-online.target
After=network-online.target

[Service]
User=meawbot
WorkingDirectory=/opt/meawbot
ExecStart=/opt/meawbot/.venv/bin/python bot.py
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable --now meawbot
sleep 15
systemctl --no-pager status meawbot
