#!/usr/bin/env bash
# .env ni savol-javob bilan to'ldirish:  bash deploy/sozla.sh
# Enter bosilsa — joriy qiymat o'zgarmaydi. Maxfiy qiymatlar ekranda ko'rinmaydi.
set -euo pipefail
ENV=/opt/cliniccards_hisobot/.env
[ -f "$ENV" ] || { echo "$ENV topilmadi — avval: bash deploy/install.sh"; exit 1; }

get() { grep -m1 "^$1=" "$ENV" | cut -d= -f2- || true; }
put() {  # put KEY VALUE — qiymatdagi maxsus belgilar buzilmaydi
    K="$1" V="$2" python3 - "$ENV" <<'PY'
import os, sys
p = sys.argv[1]; k = os.environ["K"]; v = os.environ["V"]
lines = open(p).read().splitlines()
for i, l in enumerate(lines):
    if l.startswith(k + "="):
        lines[i] = f"{k}={v}"; break
else:
    lines.append(f"{k}={v}")
open(p, "w").write("\n".join(lines) + "\n")
PY
}
ask() {  # ask KEY "savol" [secret]
    local k=$1 q=$2 secret=${3:-} cur v
    cur=$(get "$k")
    if [ -n "$secret" ]; then
        [ -n "$cur" ] && q="$q [kiritilgan, Enter — o'zgarmaydi]"
        read -rsp "$q: " v; echo
    else
        read -rp "$q [${cur}]: " v
    fi
    v=$(printf '%s' "$v" | sed 's/^[[:space:]]*//; s/[[:space:]]*$//')
    [ -n "$v" ] && put "$k" "$v"
    return 0
}

echo "=== Sozlamalar (Enter — joriy qiymat qoladi) ==="
ask CLINICCARDS_TOKEN  "Cliniccards API kaliti" secret
ask HISOBOT_LOGIN      "Saytga kirish logini"
ask HISOBOT_PAROL      "Saytga kirish paroli" secret
ask TELEGRAM_BOT_TOKEN "Telegram bot tokeni (@BotFather)" secret
ask KLINIKA_NOMI       "Klinika nomi"
ask BOSHLANISH_SANA    "Boshlanish sanasi (YYYY-MM-DD)"
ask SKLAD_SOROV_VAQTI  "Sklad so'rovi vaqti (HH:MM)"
ask DAVOMAT_VAQTI      "Davomat vaqti (HH:MM)"

[ -n "$(get SESSION_SECRET)" ] || put SESSION_SECRET "$(python3 -c 'import secrets;print(secrets.token_hex(32))')"
chown hisobot:hisobot "$ENV"; chmod 600 "$ENV"

echo; echo "=== To'ldirilgan qatorlar ==="
for k in CLINICCARDS_TOKEN HISOBOT_LOGIN HISOBOT_PAROL TELEGRAM_BOT_TOKEN SESSION_SECRET DB_FAYL FOIZLAR_FAYL; do
    [ -n "$(get $k)" ] && echo "  ✓ $k" || echo "  ✗ $k — BO'SH"
done

echo
read -rp "Dasturni hozir ishga tushiraymi? Railway'dagi xizmat o'chirilgan bo'lishi kerak (ha/yo'q): " yn
if [ "$yn" = "ha" ]; then
    systemctl restart cliniccards-hisobot
    for i in $(seq 1 20); do curl -fs http://127.0.0.1:8095/health >/dev/null && break; sleep 1; done
    systemctl is-active cliniccards-hisobot || true
    curl -fsS http://127.0.0.1:8095/health && echo && echo ">>> Ishlayapti: https://hisobot.tishduxtir.com" \
      || journalctl -u cliniccards-hisobot -n 30 --no-pager
fi
