"""Barmoq izi bo'yicha xodimga shaxsiy xabarlar (bot orqali).

- Kelganda: «Siz bugun soat HH:MM da keldingiz» (barmoq.notify ichidan).
- Ketgandan keyin: Cliniccards nusxasi navbatdagi (soatlik) yangilanganda — kunlik xulosa: kelgan/ketgan vaqti,
  ko'rgan bemorlari, kassaga tushirgani, topgan summasi; «Qaysi bemorlarni ko'rdim» tugmasi.
Hech narsa yozmaydi (faqat xulosalar jadvali — kimga yuborilgani). Pul yozuvlariga tegmaydi.
"""
from __future__ import annotations

from datetime import datetime, timedelta

from db import DB, now


def som(v) -> str:
    return f"{int(round(v or 0)):,}".replace(",", " ")


def chat_of(db: DB, serial: str, user_id: str):
    u = db.one("SELECT person_id FROM qurilma_users WHERE serial=? AND user_id=?", (serial, user_id))
    if not u or not u["person_id"]:
        return None
    p = db.one("SELECT chat_id FROM people WHERE id=?", (u["person_id"],))
    return p["chat_id"] if p and p["chat_id"] else None


def doctor_of(conn, u, links: dict | None = None) -> str | None:
    """Barmoq izi xodimi → Cliniccards shifokor id (kontragent → oylik bog'lanishi, bo'lmasa ism)."""
    if conn is None:
        return None
    from mcp_server import oylik
    nm = oylik.names(conn)
    if u["kontragent"]:
        k = oylik.norm(u["kontragent"])
        try:
            for r in oylik._rows(conn, "SELECT doctor_id, supplier FROM doctor_links"):
                if oylik.norm(r["supplier"]) == k:
                    return r["doctor_id"]
        except Exception:
            pass
        try:
            for did, v in oylik.salary_links(conn, nm, links).items():
                if any(oylik.norm(s) == k for s in v["names"]):
                    return did
        except Exception:
            pass
    for did, name in nm.items():
        if not did.startswith("ism:") and oylik.same_person(u["name"] or "", name):
            return did
    return None


def doctor_day(conn, did: str, kun: str) -> dict:
    """Shifokorning kuni: ko'rgan bemorlari (qabul yoki to'lov), kassaga tushgan («Платёж принял» qoidasi), ulush."""
    from mcp_server import oylik
    pct, default = oylik.percent_of(conn)
    p = pct.get(did, default)
    pays = [x for x in oylik.attribute(conn, kun, kun) if x["doctor_id"] == did]
    marks = ",".join("?" * len(oylik.SKIP_VISITS))
    seen = {}
    for v in oylik._rows(conn, f"""SELECT v.patient_id, pt.full_name FROM visits v LEFT JOIN patients pt ON pt.id=v.patient_id
                                   WHERE v.doctor_id=? AND substr(v.start,1,10)=? AND v.status NOT IN ({marks})""",
                         (did, kun, *oylik.SKIP_VISITS)):
        seen.setdefault(v["patient_id"], {"ism": v["full_name"] or f"bemor #{v['patient_id']}", "kassa": 0.0})
    for x in pays:
        seen.setdefault(x["patient_id"], {"ism": x.get("patient") or f"bemor #{x['patient_id']}", "kassa": 0.0})["kassa"] += x["amount"] or 0
    kassa = sum(x["amount"] or 0 for x in pays)
    for s in seen.values():
        s["ulush"] = round(s["kassa"] * p / 100)
    return {"foiz": p, "bemorlar": seen, "kassa": kassa, "topgan": round(kassa * p / 100)}


def punches(db: DB, serial: str, user_id: str, kun: str) -> list[dict]:
    return db.q("""SELECT real_vaqt, tur FROM qurilma_loglari WHERE serial=? AND user_id=? AND tur IS NOT NULL
                   AND substr(real_vaqt,1,10)=? ORDER BY real_vaqt""", (serial, user_id, kun))


def summary(db: DB, u, kun: str, conn=None, links=None) -> tuple[str, str | None]:
    """(matn, shifokor_id)."""
    import barmoq
    iz = punches(db, u["serial"], u["user_id"], kun)
    keldi = next((x["real_vaqt"][11:16] for x in iz if x["tur"] == "keldi"), iz[0]["real_vaqt"][11:16] if iz else "—")
    ketdi = iz[-1]["real_vaqt"][11:16] if iz else "—"
    ism = u["name"] or u["kontragent"] or ""
    lines = [f"Hurmatli {ism}, siz bugun soat {keldi} da keldingiz va {ketdi} da ketdingiz."]
    did = None
    if u["oylik_turi"] == "foiz" or u["guruh"] == "Shifokor":
        did = doctor_of(conn, u, links)
        if did:
            d = doctor_day(conn, did, kun)
            lines += [f"Jami ko'rgan bemorlaringiz: {len(d['bemorlar'])}",
                      f"Bugun kassaga tushirganingiz: {som(d['kassa'])} so'm",
                      f"Topgan summangiz: {som(d['topgan'])} so'm ({d['foiz']:g}%)"]
    elif u["oylik_turi"] == "fiks" and u["fiks_oylik"]:
        y, m = int(kun[:4]), int(kun[5:7])
        kunlik = u["fiks_oylik"] / barmoq.work_days(y, m)
        f = db.one("SELECT COALESCE(sum(summa),0) s FROM davomat_shtraf WHERE serial=? AND user_id=? AND kun=?",
                   (u["serial"], u["user_id"], kun))["s"]
        lines.append(f"Bugungi topgan summangiz: {som(kunlik)} so'm")
        if f:
            lines.append(f"Kechikish jarimasi: {som(f)} so'm")
    return "\n".join(lines), did


def due(db: DB, before: str) -> list:
    """Xulosa yuborilishi kerak bo'lganlar: bugun/kecha oxirgi izi «ketdi», shu vaqtgacha, hali yuborilmagan."""
    t = datetime.fromisoformat(before)
    days = (t.date().isoformat(), (t.date() - timedelta(days=1)).isoformat())
    out = []
    for r in db.q(f"""SELECT serial, user_id, substr(real_vaqt,1,10) kun, max(real_vaqt) oxirgi FROM qurilma_loglari
                     WHERE tur IS NOT NULL AND substr(real_vaqt,1,10) IN (?,?) GROUP BY serial, user_id, kun""", days):
        last = db.one("SELECT tur FROM qurilma_loglari WHERE serial=? AND user_id=? AND real_vaqt=? AND tur IS NOT NULL",
                      (r["serial"], r["user_id"], r["oxirgi"]))
        if not last or last["tur"] != "ketdi" or r["oxirgi"] > before:
            continue
        if db.one("SELECT 1 FROM xulosalar WHERE serial=? AND user_id=? AND kun=? AND ketdi=?",
                  (r["serial"], r["user_id"], r["kun"], r["oxirgi"])):
            continue
        out.append(r)
    return out


def send_due(db: DB, bot, conn=None, links=None, at: str | None = None) -> int:
    """Nusxa yangilangandan keyin chaqiriladi. at — shu vaqtgacha ketganlar (standart: hozir − 5 daqiqa)."""
    before = at or (datetime.fromisoformat(now()) - timedelta(minutes=5)).strftime("%Y-%m-%d %H:%M:%S")
    n = 0
    for r in due(db, before):
        u = db.one("SELECT * FROM qurilma_users WHERE serial=? AND user_id=?", (r["serial"], r["user_id"]))
        chat = chat_of(db, r["serial"], r["user_id"])
        if not u or not chat or bot is None:
            db.run("INSERT INTO xulosalar(serial, user_id, kun, ketdi, vaqt, yuborildi) VALUES(?,?,?,?,?,0)",
                   (r["serial"], r["user_id"], r["kun"], r["oxirgi"], now()))
            continue
        text, did = summary(db, u, r["kun"], conn, links)
        xid = db.run("INSERT INTO xulosalar(serial, user_id, kun, ketdi, doctor_id, vaqt, yuborildi) VALUES(?,?,?,?,?,?,1)",
                     (r["serial"], r["user_id"], r["kun"], r["oxirgi"], did, now()))
        markup = None
        if did:
            from bot import kb
            markup = kb([("👥 Qaysi bemorlarni ko'rdim", f"bm:{xid}")])
        bot.send(chat, text, markup)
        n += 1
    return n


def patients_text(db: DB, xid: int, chat_id, conn) -> str:
    x = db.one("SELECT * FROM xulosalar WHERE id=?", (xid,))
    if not x or not x["doctor_id"] or chat_of(db, x["serial"], x["user_id"]) != chat_id:
        return "Ma'lumot topilmadi."
    if conn is None:
        return "Cliniccards ma'lumoti hozir mavjud emas."
    d = doctor_day(conn, x["doctor_id"], x["kun"])
    if not d["bemorlar"]:
        return f"{x['kun'][8:10]}.{x['kun'][5:7]}: ko'rgan bemorlaringiz topilmadi."
    rows = sorted(d["bemorlar"].values(), key=lambda s: -s["kassa"])
    lines = [f"👥 {x['kun'][8:10]}.{x['kun'][5:7]}.{x['kun'][:4]} — ko'rgan bemorlaringiz ({len(rows)}):"]
    for i, s in enumerate(rows, 1):
        lines.append(f"{i}. {s['ism']}" + (f" — kassa {som(s['kassa'])}, sizga {som(s['ulush'])} so'm" if s["kassa"] else " — to'lov yo'q"))
    lines.append(f"Jami: kassa {som(d['kassa'])}, topganingiz {som(d['topgan'])} so'm")
    return "\n".join(lines)


def run_if_synced(db: DB, bot) -> int:
    """Cliniccards nusxasi yangilangan bo'lsa — ketganlarga kunlik xulosa."""
    import ichki
    if bot is None:
        return 0
    conn = ichki.mirror()
    if conn is None:
        return 0
    try:
        row = conn.execute("SELECT value FROM meta WHERE key='synced_at'").fetchone()
        stamp = row[0] if row else ""
        if not stamp or stamp == db.meta("xulosa_synced"):
            return 0
        db.set_meta("xulosa_synced", stamp)
        return send_due(db, bot, conn, None)
    finally:
        conn.close()
