"""Xodim oyligi ↔ Cliniccards kontragenti: dastur hisoblagan oylik va shu kontragentga yozilgan oylik solishtiruvi.

Summa: fiks — barmoq izi bo'yicha (barmoq.fixed_salary); foiz — shifokor ulushi («Платёж принял», oylik.compute).
Faqat o'qiydi va ogohlantiradi — Cliniccards'ga va pul yozuvlariga hech narsa yozilmaydi.
"""
from __future__ import annotations

from datetime import date, timedelta

from db import DB, now

FARQ = 1000   # Cliniccards'da yozilgan oylik va hisob farqi shundan ko'p bo'lsa — ogohlantirish


def default_period(today: date | None = None) -> tuple[str, str]:
    """Haftalik: shu kungacha 7 kun (bugun ham kiradi)."""
    t = today or date.today()
    return (t - timedelta(days=6)).isoformat(), t.isoformat()


def cc_written(conn, kontragent: str | None, a: str, b: str) -> float | None:
    """Cliniccards'da shu kontragentga shu davr uchun yozilgan oylik (period_from shu davrda; davrsiz bo'lsa — sanasi)."""
    if conn is None or not kontragent:
        return None
    try:
        r = conn.execute("""SELECT COALESCE(SUM(amount),0) FROM spendings WHERE trim(supplier)=trim(?) AND (
                              (period_from IS NOT NULL AND period_from<>'' AND substr(period_from,1,10) BETWEEN ? AND ?)
                              OR ((period_from IS NULL OR period_from='') AND substr(date,1,10) BETWEEN ? AND ?))""",
                         (kontragent, a, b, a, b)).fetchone()
        return float(r[0] or 0)
    except Exception:
        return None


def check(r: dict) -> str:
    """Ogohlantirish matni (bo'lmasa '')."""
    if r["turi"] == "foiz" and not r["summa"]:
        return "Shifokor topilmadi — hisob yo'q, summani tekshiring."
    if r.get("cc") is None:
        return "" if r.get("kontragent") else "Kontragent tanlanmagan — Cliniccards bilan solishtirib bo'lmaydi."
    if not r["cc"]:
        return f"Cliniccards'da «{r['kontragent']}» ga bu davr uchun oylik hali yozilmagan."
    farq = r["summa"] - r["cc"]
    if abs(farq) > FARQ:
        return (f"Mos emas: hisob {som(r['summa'])}, Cliniccards'da {som(r['cc'])} yozilgan — farq {som(abs(farq))} so'm "
                + ("(kam yozilgan)." if farq > 0 else "(ko'p yozilgan)."))
    return ""


def _doctor_amounts(conn, a: str, b: str, links) -> dict:
    """{doctor_id: (ism, ulush, oylik kontragentlari)}"""
    if conn is None:
        return {}
    from mcp_server import oylik
    try:
        res = oylik.compute(conn, a, b, links=links or None)
    except Exception:
        return {}
    return {d["id"]: (d["name"], d["ulush"], d.get("oylik_kontragenti") or [], d["tushum"], d["percent"]) for d in res["doctors"]}


def rows(db: DB, a: str, b: str, conn=None, links=None) -> list[dict]:
    """Oylik turi belgilangan xodimlar va shu davr uchun hisoblangan summa."""
    import barmoq
    from mcp_server.oylik import norm, same_person
    docs = None
    out = []
    for u in barmoq.ordered_users(db):
        if u["oylik_turi"] not in ("fiks", "foiz"):
            continue
        p = db.one("SELECT id, name, chat_id FROM people WHERE id=?", (u["person_id"],)) if u["person_id"] else None
        r = {"serial": u["serial"], "user_id": u["user_id"], "ism": u["name"] or u["kontragent"] or "", "turi": u["oylik_turi"],
             "person": p, "summa": 0, "izoh": ""}
        if u["oylik_turi"] == "fiks":
            h = barmoq.fixed_salary(db, u["serial"], u["user_id"], a, b)
            r["summa"] = int(h["jami"])
            r["izoh"] = f"{h['kelgan']} kun keldi" + (f", kechikish shtrafi −{h['shtraf']:,.0f}".replace(",", " ") if h["shtraf"] else "")
        else:
            if docs is None:
                docs = _doctor_amounts(conn, a, b, links)
            hit = None
            for did, (name, ulush, sups, tushum, pct) in docs.items():
                if (u["kontragent"] and any(norm(s) == norm(u["kontragent"]) for s in sups)) or same_person(u["name"], name):
                    hit = (ulush, tushum, pct)
                    break
            if hit:
                r["summa"] = int(round(hit[0]))
                r["izoh"] = f"tushum {hit[1]:,.0f} × {hit[2]:g}%".replace(",", " ")
            else:
                r["izoh"] = "shifokor topilmadi — summani qo'lda yozing"
        r["kontragent"] = u["kontragent"]
        r["cc"] = cc_written(conn, u["kontragent"], a, b)
        r["ogoh"] = check(r)
        out.append(r)
    return out


def som(v) -> str:
    return f"{int(round(v)):,}".replace(",", " ")


def dmy(s: str) -> str:
    return f"{s[8:10]}.{s[5:7]}.{s[:4]}"

