#!/usr/bin/env bash
# aaPanel nginx'iga domen ulash va Let's Encrypt sertifikati olish (terminal orqali).
#   bash deploy/aapanel-site.sh hisobot.tishduxtir.com
# Oldin DNS'da A yozuvi shu server IP'siga yo'naltirilgan bo'lishi kerak.
set -euo pipefail
D=${1:?domen kerak}
PORT=8095
NGINX=/www/server/nginx/sbin/nginx
VHOST=/www/server/panel/vhost/nginx/$D.conf
ACME=/www/wwwroot/$D-acme
[ -x "$NGINX" ] || { echo "aaPanel nginx topilmadi ($NGINX)"; exit 1; }

IP=$(curl -4 -s --max-time 5 ifconfig.me || true)
DNS=$(getent ahostsv4 "$D" | awk 'NR==1{print $1}' || true)
if [ "$DNS" != "$IP" ]; then
    echo "DNS hali tayyor emas: $D -> ${DNS:-topilmadi}, server IP: $IP"
    echo "A yozuvini qo'shing va bir necha daqiqadan keyin qayta urinib ko'ring."
    exit 1
fi

mkdir -p "$ACME"
command -v certbot >/dev/null || apt-get install -y -qq certbot

PROXY="    client_max_body_size 5m;
    location /.well-known/acme-challenge/ { root $ACME; }
    location ^~ /mcp/ {
        proxy_pass http://127.0.0.1:8096;
        proxy_http_version 1.1;
        proxy_set_header Host \$host;
        proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto \$scheme;
        proxy_set_header Connection \"\";
        proxy_buffering off;
        proxy_cache off;
        proxy_read_timeout 3600s;
        access_log off;
    }
    location / {
        proxy_pass http://127.0.0.1:$PORT;
        proxy_set_header Host \$host;
        proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto \$scheme;
        proxy_read_timeout 300s;
    }"

# 1) Faqat HTTP — sertifikat olish uchun
printf 'server {\n    listen 80;\n    server_name %s;\n%s\n}\n' "$D" "$PROXY" > "$VHOST"
$NGINX -t && $NGINX -s reload

certbot certonly --webroot -w "$ACME" -d "$D" --non-interactive --agree-tos \
    --register-unsafely-without-email --keep-until-expiring \
    --deploy-hook "$NGINX -s reload"

# 2) HTTPS + HTTP'dan yo'naltirish
cat > "$VHOST" <<C
server {
    listen 80;
    server_name $D;
    location /.well-known/acme-challenge/ { root $ACME; }
    location / { return 301 https://\$host\$request_uri; }
}
server {
    listen 443 ssl;
    http2 on;
    server_name $D;
    ssl_certificate     /etc/letsencrypt/live/$D/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/$D/privkey.pem;
$PROXY
}
C
$NGINX -t && $NGINX -s reload
echo ">>> Tayyor: https://$D"
