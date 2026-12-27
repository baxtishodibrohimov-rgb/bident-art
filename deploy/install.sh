#!/usr/bin/env bash
# Contabo (Ubuntu/Debian) serverga o'rnatish yoki yangilash. root sifatida ishga tushiring:
#   sudo bash deploy/install.sh            # birinchi marta va har yangilanishda
# Dastur 127.0.0.1:8095 da ishlaydi (8090 serverda tishduxtir uchun band).
# Domen va HTTPS aaPanel orqali ulanadi: Website → Add site → Reverse proxy → http://127.0.0.1:8095
# aaPanel o'z nginx'iga ega: Ubuntu'ning nginx paketini O'RNATMANG, aks holda 80/443 portlar to'qnashadi.
set -euo pipefail
APP=/opt/cliniccards_hisobot
DATA=/var/lib/cliniccards_hisobot
SRC=$(cd "$(dirname "$0")/.." && pwd)

apt-get update -qq
apt-get install -y -qq python3 python3-venv rsync curl >/dev/null

id hisobot >/dev/null 2>&1 || useradd -r -m -d "$APP" -s /usr/sbin/nologin hisobot
mkdir -p "$APP" "$DATA/backup"

# Kodni ko'chirish (.env, .venv va ma'lumot fayllari saqlanadi)
rsync -a --delete --exclude .git --exclude .venv --exclude .env --exclude foizlar.json \
      --exclude __pycache__ "$SRC"/ "$APP"/
# Versiya (yangi versiya bormi — yuqoridagi ↻ tugmasi belgisi uchun)
( cd "$SRC" && printf '%s\n%s\n%s\n' "$(git rev-parse HEAD 2>/dev/null)" "$(git rev-parse --abbrev-ref HEAD 2>/dev/null)" \
  "$(git config --get remote.origin.url 2>/dev/null | sed -nE 's#^(https?://([^@/]*@)?github\.com/|git@github\.com:)([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)$#\3#p' | sed 's#\.git$##')" ) > "$APP/VERSION" || true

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
# Dasturdagi «Dasturni yangilash» tugmasi: so'rov faylini kutuvchi root xizmati (repo $SRC dan ishlaydi)
sed "s|/root/bident-art|$SRC|" "$APP/deploy/bident-yangilash.service" > /etc/systemd/system/bident-yangilash.service
cp "$APP/deploy/bident-yangilash.path" /etc/systemd/system/
systemctl daemon-reload
systemctl enable cliniccards-hisobot >/dev/null
systemctl enable --now bident-yangilash.path >/dev/null

echo "30 3 * * * hisobot $APP/deploy/backup.sh" > /etc/cron.d/cliniccards-hisobot


if grep -q '^CLINICCARDS_TOKEN=.\+' "$APP/.env"; then
    systemctl restart cliniccards-hisobot
    for i in $(seq 1 20); do curl -fs http://127.0.0.1:8095/health >/dev/null && break; sleep 1; done
    systemctl --no-pager --lines=5 status cliniccards-hisobot || true
    curl -fsS http://127.0.0.1:8095/health && echo
else
    echo ">>> .env to'ldirilgach: systemctl restart cliniccards-hisobot"
fi
