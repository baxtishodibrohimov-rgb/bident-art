"""Moliya: oylik oladigan kontragentlar uchun «dan–gacha: berish kerak» (faqat ko'rsatadi, hech narsa yozmaydi).

Hisob 27.12.2026 dan boshlanadi (oldingi davrlar — nol). Cliniccards'da shu kontragentga davri (dan–gacha) bilan oylik
yozilsa va summa dastur hisobiga to'g'ri kelsa (±1 000 so'm), o'sha davr yopiladi va tarixda qoladi; ochiq davr — oxirgi
yopilgan davrdan keyingi kundan bugungacha. Summa: fiks — barmoq izi bo'yicha kunlik oylik; foiz — shifokor ulushi; Ishxona va Investor — umumiy kassa
tushumining foizi (Xodimlar → Ulushlar: klinika ulushi, investor ulushi).
"""
from __future__ import annotations

from datetime import date, timedelta

BOSHI = "2026-12-27"
FARQ = 1000


def _next(d: str) -> str:
    return (date.fromisoformat(d) + timedelta(days=1)).isoformat()


def _owed(db, u, a: str, b: str, conn, links, cache: dict) -> int:
    import oylik_xabar
    k = (a, b)
    if k not in cache:
        cache[k] = {(r["serial"], r["user_id"]): r for r in oylik_xabar.rows(db, a, b, conn, links)}
    r = cache[k].get((u["serial"], u["user_id"]))
    return int(r["summa"]) if r else 0


def holat(db, conn, links=None, today: str | None = None, shares=None) -> dict[str, dict]:
    """{kontragent nomi: {"dan", "gacha", "kerak", "yopilgan": [...], "mos_emas": [...], "turi"}}
    shares — [(kontragent, foiz)]: Ishxona (klinika ulushi) va Investor — umumiy kassa tushumining foizi."""
    today = today or date.today().isoformat()
    if conn is None or today < BOSHI:
        return {}
    cache: dict = {}
    out = {}
    for u in db.q("""SELECT * FROM qurilma_users WHERE oylik_turi IN ('fiks','foiz') AND COALESCE(trim(kontragent),'')<>''"""):
        k = u["kontragent"].strip()
        out[k] = _periods(conn, k, lambda a, b, u=u: _owed(db, u, a, b, conn, links, cache), today, u["oylik_turi"])
    for k, pct in shares or ():
        k = (k or "").strip()
        if k and pct and k not in out:
            out[k] = _periods(conn, k, lambda a, b, pct=pct: round(kassa(conn, a, b) * pct / 100), today, "ulush")
            out[k]["foiz"] = pct
    return out


def kassa(conn, a: str, b: str) -> float:
    """Umumiy kassa tushumi: bemorlardan olingan to'lovlar (Toshkent kuni bo'yicha) a..b."""
    from mcp_server import oylik
    try:
        r = conn.execute(f"SELECT SUM(amount) FROM payments WHERE substr({oylik.local_sql('date')},1,10) BETWEEN ? AND ?",
                         (a, b)).fetchone()
    except Exception:
        return 0.0
    return float(r[0] or 0)


def _periods(conn, k: str, owed, today: str, turi: str) -> dict:
    try:
        recs = conn.execute("""SELECT COALESCE(NULLIF(substr(period_from,1,10),''), substr(date,1,10)) a,
                                      COALESCE(NULLIF(substr(period_to,1,10),''), substr(date,1,10)) b, SUM(amount) s
                               FROM spendings WHERE trim(supplier)=? GROUP BY 1, 2 HAVING a >= ? ORDER BY b, a""",
                            (k, BOSHI)).fetchall()
    except Exception:
        recs = []
    cur, yop, mos = BOSHI, [], []
    for a, b, s in recs:
        a = max(a, cur)
        kerak = owed(a, b)
        item = {"dan": a, "gacha": b, "kerak": kerak, "yozilgan": float(s or 0)}
        if abs(kerak - float(s or 0)) <= FARQ:
            yop.append(item)
            cur = max(cur, _next(b))
        else:
            mos.append(item)
    o = {"turi": turi, "yopilgan": yop, "mos_emas": mos, "dan": cur, "gacha": today, "kerak": 0}
    if cur <= today:
        o["kerak"] = owed(cur, today)
    return o
