"""«Oylik berildi»: har xodimga Telegram bot orqali oylik xabari, xodim botda tasdiqlaydi.

Summa: fiks — barmoq izi bo'yicha (barmoq.fixed_salary); foiz — shifokor ulushi («Платёж принял», oylik.compute).
Admin summani yuborishdan oldin o'zgartirishi mumkin. Cliniccards'ga va pul yozuvlariga hech narsa yozilmaydi —
faqat shu jadval (oylik_xabarlari).
"""
from __future__ import annotations

from datetime import date, timedelta

from db import DB, now

def default_period(today: date | None = None) -> tuple[str, str]:
    """Oxirgi to'liq hafta (juma–payshanba emas, oddiy: 7 kun, kechagacha)."""
    t = today or date.today()
    return (t - timedelta(days=7)).isoformat(), (t - timedelta(days=1)).isoformat()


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
        r["oxirgi"] = db.one("SELECT * FROM oylik_xabarlari WHERE serial=? AND user_id=? AND dan=? AND gacha=? ORDER BY id DESC LIMIT 1",
                             (u["serial"], u["user_id"], a, b))
        out.append(r)
    return out


def som(v) -> str:
    return f"{int(v):,}".replace(",", " ")


def dmy(s: str) -> str:
    return f"{s[8:10]}.{s[5:7]}.{s[:4]}"


def text(x) -> str:
    return (f"💵 {x['ism']}, oylikingiz berildi.\n"
            f"Davr: {dmy(x['dan'])} – {dmy(x['gacha'])}\n"
            f"Summa: {som(x['summa'])} so'm" + (f"\n({x['izoh']})" if x["izoh"] else "") +
            "\n\nOylikni olganingizni tasdiqlang:")


def send(db: DB, bot, serial: str, user_id: str, ism: str, a: str, b: str, summa: int, izoh: str, kim: str) -> dict:
    """Bitta xodimga xabar. Telegram ulanmagan bo'lsa — 'yuborilmadi'."""
    import barmoq
    u = db.one("SELECT * FROM qurilma_users WHERE serial=? AND user_id=?", (serial, user_id))
    p = db.one("SELECT * FROM people WHERE id=?", (u["person_id"],)) if u and u["person_id"] else None
    xid = db.run("""INSERT INTO oylik_xabarlari(serial, user_id, ism, person_id, dan, gacha, summa, izoh, holat, kim)
                    VALUES(?,?,?,?,?,?,?,?,?,?)""", (serial, user_id, ism, p["id"] if p else None, a, b, int(summa), izoh,
                                                       "kutilmoqda", kim))
    x = db.one("SELECT * FROM oylik_xabarlari WHERE id=?", (xid,))
    if not p or not p["chat_id"] or bot is None:
        db.run("UPDATE oylik_xabarlari SET holat='yuborilmadi' WHERE id=?", (xid,))
        return {"id": xid, "ok": False}
    from bot import kb
    bot.send(p["chat_id"], text(x), kb([("✅ Oldim, tasdiqlayman", f"ol:ok:{xid}")], [("❌ Summada xato bor", f"ol:no:{xid}")]))
    db.run("UPDATE oylik_xabarlari SET yuborildi=? WHERE id=?", (now(), xid))
    return {"id": xid, "ok": True}


def answer(db: DB, xid: int, chat_id, ok: bool) -> tuple[str, dict | None]:
    x = db.one("""SELECT o.* FROM oylik_xabarlari o JOIN people p ON p.id=o.person_id WHERE o.id=? AND p.chat_id=?""",
               (xid, chat_id))
    if not x:
        return "Bu xabar topilmadi.", None
    if x["holat"] in ("tasdiqladi", "etiroz"):
        return "Javobingiz allaqachon yozilgan.", None
    db.run("UPDATE oylik_xabarlari SET holat=?, javob_vaqti=? WHERE id=?", ("tasdiqladi" if ok else "etiroz", now(), xid))
    return ("Rahmat! Oylik olinganini tasdiqladingiz ✅" if ok else
            "Yozib oldim. Administrator siz bilan bog'lanadi."), dict(x)
