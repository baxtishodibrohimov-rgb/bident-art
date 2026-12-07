#!/usr/bin/env bash
# Contabo (Ubuntu/Debian) serverga o'rnatish yoki yangilash. root sifatida ishga tushiring:
#   sudo bash deploy/install.sh            # birinchi marta va har yangilanishda
#   sudo bash deploy/install.sh DOMEN      # nginx sozlamasini ham yozadi
set -euo pipefail
APP=/opt/cliniccards_hisobot
DATA=/var/lib/cliniccards_hisobot
SRC=$(cd "$(dirname "$0")/.." && pwd)
DOMAIN=${1:-}

apt-get update -qq
apt-get install -y -qq python3 python3-venv rsync nginx curl >/dev/null

id hisobot >/dev/null 2>&1 || useradd -r -m -d "$APP" -s /usr/sbin/nologin hisobot
mkdir -p "$APP" "$DATA/backup"

# Kodni ko'chirish (.env, .venv va ma'lumot fayllari saqlanadi)
rsync -a --delete --exclude .git --exclude .venv --exclude .env --exclude foizlar.json \
      --exclude __pycache__ "$SRC"/ "$APP"/

[ -d "$APP/.venv" ] || python3 -m venv "$APP/.venv"
"$APP/.venv/bin/pip" install -q --upgrade pip
"$APP/.venv/bin/pip" install -q -r "$APP/requirements.txt"

if [ ! -f "$APP/.env" ]; then
    cp "$APP/.env.example" "$APP/.env"
    sed -i "s|^DB_FAYL=.*|DB_FAYL=$DATA/hisobot.db|; s|^FOIZLAR_FAYL=.*|FOIZLAR_FAYL=$DATA/foizlar.json|" "$APP/.env"
    echo ">>> $APP/.env yaratildi — tokenlar va parolni yozing: nano $APP/.env"
fi
chown -R hisobot:hisobot "$APP" "$DATA"
chmod 600 "$APP/.env"
chmod 700 "$DATA"
chmod +x "$APP/deploy/backup.sh"

cp "$APP/deploy/cliniccards-hisobot.service" /etc/systemd/system/
systemctl daemon-reload
systemctl enable cliniccards-hisobot >/dev/null

echo "30 3 * * * hisobot $APP/deploy/backup.sh" > /etc/cron.d/cliniccards-hisobot

if [ -n "$DOMAIN" ]; then
    sed "s/DOMEN/$DOMAIN/g" "$APP/deploy/nginx.conf" > /etc/nginx/sites-available/cliniccards-hisobot
    ln -sf /etc/nginx/sites-available/cliniccards-hisobot /etc/nginx/sites-enabled/cliniccards-hisobot
    nginx -t && systemctl reload nginx
    echo ">>> HTTPS uchun: apt install -y certbot python3-certbot-nginx && certbot --nginx -d $DOMAIN"
fi

if grep -q '^CLINICCARDS_TOKEN=.\+' "$APP/.env"; then
    systemctl restart cliniccards-hisobot
    sleep 3
    systemctl --no-pager --lines=5 status cliniccards-hisobot || true
    curl -fsS http://127.0.0.1:8090/health && echo
else
    echo ">>> .env to'ldirilgach: systemctl restart cliniccards-hisobot"
fi
