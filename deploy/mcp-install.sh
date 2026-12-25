#!/usr/bin/env bash
# Bident art — Claude uchun FAQAT O'QIYDIGAN MCP serverni o'rnatish/yangilash. root sifatida:
#   cd /root/bident-art && git pull && bash deploy/install.sh && bash deploy/mcp-install.sh
# Mavjud dasturga (cliniccards-hisobot, 8095) va boshqa loyihalarga tegmaydi:
#   - alohida foydalanuvchi `bidentmcp`, alohida papka /opt/bident_mcp, alohida port 127.0.0.1:8096;
#   - nginx'da faqat hisobot.tishduxtir.com saytiga `location ^~ /mcp/` qo'shiladi (nusxa olinadi,
#     `nginx -t` o'tmasa nusxa qaytariladi).
# Kalit faqat /opt/bident_mcp/.env da (root, 600) — GitHub'ga tushmaydi.
set -euo pipefail
if [ "${1:-}" = "--manzil" ]; then
    echo "https://${MCP_DOMEN:-hisobot.tishduxtir.com}/mcp/$(sed -n 's/^MCP_KALIT=//p' /opt/bident_mcp/.env)"; exit 0
fi
SRC=$(cd "$(dirname "$0")/.." && pwd)
APP=/opt/cliniccards_hisobot          # asosiy dastur (mirror shu yerdan ishlaydi — install.sh ko'chirgan)
M=/opt/bident_mcp
DATA=/var/lib/bident_mcp
DOMEN=${MCP_DOMEN:-hisobot.tishduxtir.com}
NGINX=/www/server/nginx/sbin/nginx
VHOST=/www/server/panel/vhost/nginx/$DOMEN.conf

[ -f "$APP/mcp_server/mirror.py" ] || { echo "Avval: bash deploy/install.sh"; exit 1; }
grep -q '^CLINICCARDS_TOKEN=.\+' "$APP/.env" || { echo "$APP/.env da CLINICCARDS_TOKEN yo'q (bash deploy/sozla.sh)"; exit 1; }

# 1) Foydalanuvchi, papkalar, kod, venv
id bidentmcp >/dev/null 2>&1 || useradd -r -M -d "$M" -s /usr/sbin/nologin bidentmcp
mkdir -p "$M/app" "$DATA"
install -m 644 "$SRC/mcp_server/server.py" "$M/app/server.py"
install -m 644 "$SRC/mcp_server/oylik.py" "$M/app/oylik.py"
[ -d "$M/.venv" ] || python3 -m venv "$M/.venv"
"$M/.venv/bin/pip" install -q --upgrade pip
"$M/.venv/bin/pip" install -q -r "$SRC/mcp_server/requirements.txt"
chown -R root:root "$M"; chmod 755 "$M" "$M/app"
# ma'lumot: hisobot yozadi, bidentmcp faqat o'qiydi (setgid — yangi fayllar bidentmcp guruhida)
chown hisobot:bidentmcp "$DATA"; chmod 2750 "$DATA"

# 2) Maxfiy kalit (bir marta yaratiladi; almashtirish uchun: rm $M/.env va qayta ishga tushiring)
if ! grep -q '^MCP_KALIT=.\{32,\}' "$M/.env" 2>/dev/null; then
    umask 077
    printf 'MCP_KALIT=%s\nMCP_DOMEN=%s\n' "$(python3 -c 'import secrets;print(secrets.token_urlsafe(32))')" "$DOMEN" > "$M/.env"
    echo ">>> Yangi maxfiy kalit yaratildi"
    YANGI_KALIT=1
fi
# Ichki kalit: Claude'ning ikki yozish amali (tushum tasdig'i, qabul holati) asosiy dasturga shu kalit bilan,
# faqat 127.0.0.1 orqali boradi. Ikkala .env da bir xil bo'ladi; ekranga chiqarilmaydi.
ICHKI=$(sed -n 's/^ICHKI_KALIT=//p' "$APP/.env" | head -1)
if [ "${#ICHKI}" -lt 32 ]; then
    ICHKI=$(python3 -c 'import secrets;print(secrets.token_urlsafe(32))')
    sed -i '/^ICHKI_KALIT=/d' "$APP/.env"; echo "ICHKI_KALIT=$ICHKI" >> "$APP/.env"
    ICHKI_YANGI=1
fi
sed -i '/^ICHKI_KALIT=/d' "$M/.env"; echo "ICHKI_KALIT=$ICHKI" >> "$M/.env"
chown root:root "$M/.env"; chmod 600 "$M/.env"
[ -n "${ICHKI_YANGI:-}" ] && systemctl restart cliniccards-hisobot

# 3) systemd
cp "$SRC/deploy/bident-mcp.service" "$SRC/deploy/bident-mirror.service" "$SRC/deploy/bident-mirror.timer" /etc/systemd/system/
systemctl daemon-reload

# Ma'lumotni hozir yangilash: birinchi marta yoki kod yangilanib jadvallar o'zgargan bo'lsa — to'liq (bir necha daqiqa),
# aks holda tez yangilash. Taymer ishlab turgan bo'lsa, tugashini kutadi.
echo ">>> Cliniccards'dan ma'lumot olinmoqda (yangi jadvallar bo'lsa 5-15 daqiqa)..."
systemctl start bident-mirror.service || { journalctl -u bident-mirror -n 20 --no-pager; echo "!!! Ma'lumot olinmadi"; exit 1; }
journalctl -u bident-mirror -n 3 --no-pager -o cat | grep -E "yangilandi|XATO" || true
systemctl enable --now bident-mirror.timer >/dev/null
systemctl enable bident-mcp >/dev/null
systemctl restart bident-mcp
for i in $(seq 1 20); do ss -ltn | grep -q '127.0.0.1:8096 ' && break; sleep 1; done

# 4) nginx: /mcp/ → 127.0.0.1:8096 (faqat 443 blokiga, bir marta)
if [ -f "$VHOST" ] && ! grep -q 'location \^~ /mcp/' "$VHOST"; then
    cp -a "$VHOST" "$VHOST.mcp-oldin"
    python3 - "$VHOST" <<'PY'
import sys
p = sys.argv[1]
s = open(p).read()
block = """    location ^~ /mcp/ {
        client_max_body_size 4m;
        proxy_pass http://127.0.0.1:8096;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_set_header Connection "";
        proxy_buffering off;
        proxy_cache off;
        proxy_read_timeout 3600s;
        access_log off;
    }
"""
i = s.find("listen 443")
j = s.find("    location / {\n", i)
if i < 0 or j < 0:
    sys.exit("443 blokida 'location / {' topilmadi — qo'lda qo'shing")
open(p, "w").write(s[:j] + block + s[j:])
PY
    if $NGINX -t 2>/dev/null; then
        $NGINX -s reload && echo ">>> nginx: /mcp/ qo'shildi"
    else
        cp -a "$VHOST.mcp-oldin" "$VHOST"; $NGINX -t; echo "!!! nginx xato — eski holat qaytarildi"; exit 1
    fi
elif [ ! -f "$VHOST" ]; then
    echo "!!! $VHOST topilmadi — avval: bash deploy/aapanel-site.sh"
elif ! grep -A2 'location \^~ /mcp/' "$VHOST" | grep -q client_max_body_size; then
    # rasm faylini (base64) qabul qilish uchun: /mcp/ ga 4 MB gacha so'rov (faqat shu blok)
    cp -a "$VHOST" "$VHOST.mcp-oldin"
    sed -i 's|^\(\s*\)location \^~ /mcp/ {|&\n\1    client_max_body_size 4m;|' "$VHOST"
    if $NGINX -t 2>/dev/null; then
        $NGINX -s reload && echo ">>> nginx: /mcp/ ga 4 MB gacha rasm"
    else
        cp -a "$VHOST.mcp-oldin" "$VHOST"; echo "!!! nginx xato — eski holat qaytarildi"
    fi
fi

# 5) Tekshiruv
systemctl --no-pager --lines=3 status bident-mcp || true
KALIT=$(sed -n 's/^MCP_KALIT=//p' "$M/.env")
URL="https://$DOMEN/mcp/$KALIT"
code=$(curl -s -o /dev/null -w '%{http_code}' -X POST "$URL" -H 'Content-Type: application/json' \
       -H 'Accept: application/json, text/event-stream' \
       -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26","capabilities":{},"clientInfo":{"name":"tekshir","version":"1"}}}' || true)
bad=$(curl -s -o /dev/null -w '%{http_code}' -X POST "https://$DOMEN/mcp/notogri-kalit" || true)
echo "Tekshiruv: to'g'ri kalit → $code (200 bo'lishi kerak), noto'g'ri kalit → $bad (404 bo'lishi kerak)"
echo
if [ "${YANGI_KALIT:-0}" = 1 ]; then
    echo "================ Claude connector manzili (MAXFIY — hech kimga, chatga ham yubormang) ================"
    echo "$URL"
    echo "======================================================================================================="
else
    echo ">>> Connector manzili o'zgarmadi — Claude'dagi connector'ga tegish shart emas."
    echo "    (Manzilni ko'rish kerak bo'lsa: bash $SRC/deploy/mcp-install.sh --manzil)"
fi
echo "Ma'lumot holati: journalctl -u bident-mirror -n 5 --no-pager"
