#!/usr/bin/env bash
# Dasturdagi «Dasturni yangilash» tugmasi uchun (root xizmati bident-yangilash ishga tushiradi).
# Belgilangan buyruqlarni bajaradi: git pull, install.sh, (o'rnatilgan bo'lsa) mcp-install.sh. Natija — yangilash.log.
# Hammasi bitta funksiya ichida: git pull shu faylni o'zgartirsa ham, bash uni oldindan to'liq o'qib bo'lgan bo'ladi.
main() {
    set -uo pipefail
    local SRC DATA LOG
    SRC=$(cd "$(dirname "$0")/.." && pwd)
    DATA=/var/lib/cliniccards_hisobot
    LOG=$DATA/yangilash.log
    rm -f "$DATA/yangilash.request"
    [ -f "$LOG" ] && tail -n 400 "$LOG" > "$LOG.tmp" && mv "$LOG.tmp" "$LOG"
    exec >>"$LOG" 2>&1
    echo "=== $(date '+%d.%m.%Y %H:%M') BOSHLANDI ==="
    if cd "$SRC" && git pull --ff-only \
        && bash deploy/install.sh \
        && { [ ! -d /opt/bident_mcp ] || bash deploy/mcp-install.sh; }; then
        echo "=== $(date '+%d.%m.%Y %H:%M') MUVAFFAQIYATLI ==="
    else
        echo "=== $(date '+%d.%m.%Y %H:%M') XATO — yuqoridagi yozuvlarga qarang ==="
    fi
    chmod 644 "$LOG"
    exit 0
}
main "$@"
