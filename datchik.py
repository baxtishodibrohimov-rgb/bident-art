"""Datchik: Cliniccards'dagi shubhali holatlarni o'zi sezadi va super adminga Telegram orqali xabar beradi.

Har safar Cliniccards nusxasi (mirror.db) yangilanganda (har soatda) tekshiradi:

1. akt_shifokor   — ish (akt) bir shifokor nomiga belgilangan, lekin o'sha kuni bemorni boshqa shifokor qabul qilgan.
2. tolov_shifokor — to'lov qilingan kuni bemorni bir shifokor qabul qilgan, to'lov esa boshqa shifokor nomidagi aktga.
3. ish_kamaydi    — bajarilgan ish o'chirildi, «bajarildi» belgisi olib tashlandi yoki narxi kamaydi.
4. akt_kamaydi    — akt summasi kamaydi yoki akt o'chirildi (masalan 10 000 000 → 6 000 000).
5. tolov_ozgardi  — kassaga tushgan to'lov o'chirildi yoki summasi kamaydi.
6. orqa_sana      — to'lov orqa sana bilan kiritildi: kiritilgan sana to'lov sanasidan 2 kundan ko'p keyin, yoki to'lov
                    sanasi shifokorga oylik berib bo'lingan davr ichida. Shifokor ulushi va qaysi oylik davriga tegishli
                    ekani yoziladi; dasturda «oylikka qo'shildi» deb belgilanadi (oldingi «eski_sana» o'rniga).
7. takror_xarajat — bir kunda bir kontragentga bir xil summali ikki (va ko'p) xarajat yozildi.

6–7: 31.07.2026 dan beri. Birinchi tekshiruvda topilgan eski holatlar faqat dasturda ko'rsatiladi (tarixiy),
Telegram'ga yuborilmaydi. Hech narsa o'zi o'zgartirilmaydi — faqat ogohlantiriladi.

Birinchi ishga tushganda faqat hozirgi holatni eslab qoladi (eski tarix bo'yicha signal bermaydi).
Har bir signal bir marta yuboriladi (signallar jadvali, UNIQUE(tur, kalit)).
"""
from __future__ import annotations

import json
import sqlite3
from collections import defaultdict

from db import DB, now
from mcp_server.oylik import ASOS_UZ as ASOS

DONE = ("DONE", "INVOICED")
TUR_UZ = {"akt_shifokor": "Akt boshqa shifokor nomida", "tolov_shifokor": "To'lov boshqa shifokor aktiga",
          "ish_kamaydi": "Bajarilgan ish kamaydi", "akt_kamaydi": "Akt summasi kamaydi",
          "tolov_ozgardi": "To'lov o'chirildi / kamaydi", "eski_sana": "To'lov eski sana bilan",
          "orqa_sana": "Orqa sana bilan to'lov", "takror_xarajat": "Takror xarajat",
          "kop_ozgarish": "Ko'p o'zgarish"}
EXTRA = ("shifokor_id", "shifokor", "ulush", "davr", "qoshimcha")
MAX_LOST = 25          # bir yo'la shundan ko'p yozuv yo'qolsa — bitta umumiy signal (ko'chirish o'zgargan bo'lishi mumkin)


def pul(v) -> str:
    return f"{round(float(v or 0)):,}".replace(",", " ")


def dmy(s) -> str:
    s = str(s or "")
    return f"{s[8:10]}.{s[5:7]}.{s[:4]}" if len(s) >= 10 else s


def _rows(conn, sql, args=()) -> list[dict]:
    return [dict(r) for r in conn.execute(sql, args)]


class Finder:
    def __init__(self, db: DB, conn: sqlite3.Connection):
        self.db, self.conn = db, conn
        self.found: list[dict] = []
        self.patients = {r["id"]: r for r in _rows(conn, "SELECT id, full_name, card FROM patients")}

    def who(self, pid) -> str:
        p = self.patients.get(pid)
        if not p:
            return f"bemor #{pid}"
        return p["full_name"] + (f" (karta {p['card']})" if p.get("card") else "")

    def add(self, tur, kalit, pid, sana, summa, xabar, **extra):
        self.found.append({"tur": tur, "kalit": str(kalit), "bemor_id": pid, "bemor": self.who(pid) if pid else "",
                           "sana": sana, "summa": summa, "xabar": xabar, **{k: extra.get(k) for k in EXTRA}})

    # --- holatni eslash ----------------------------------------------------------------
    def snapshot(self, tur: str) -> dict[str, tuple[float, dict]]:
        return {r["kalit"]: (r["qiymat"], json.loads(r["malumot"] or "{}"))
                for r in self.db.q("SELECT * FROM datchik_kuzatuv WHERE tur=?", (tur,))}

    def remember(self, tur: str, rows: dict[str, tuple[float, dict]]) -> None:
        with self.db.tx():
            self.db.conn.execute("DELETE FROM datchik_kuzatuv WHERE tur=?", (tur,))
            self.db.conn.executemany("INSERT INTO datchik_kuzatuv(tur, kalit, qiymat, malumot) VALUES(?,?,?,?)",
                                     [(tur, k, v, json.dumps(m, ensure_ascii=False)) for k, (v, m) in rows.items()])

    def compare(self, tur: str, cur: dict, first: bool, lost_text, less_text, signal: str) -> None:
        old = self.snapshot(tur)
        if not first:
            lost = [k for k in old if k not in cur]
            if len(lost) > MAX_LOST:
                self.add("kop_ozgarish", f"{tur}:{now()[:13]}", None, now()[:10], None,
                         f"⚠️ Cliniccards ma'lumotida bir yo'la {len(lost)} ta yozuv ({TUR_UZ.get(signal, tur)}) yo'qoldi. "
                         "Ko'chirish sozlamasi o'zgargan bo'lishi mumkin — Cliniccards'da tekshiring.")
            else:
                for k in lost:
                    v, m = old[k]
                    self.add(signal, f"{k}:yoq", m.get("patient_id"), m.get("date"), v, lost_text(k, v, m))
            for k, (v, m) in cur.items():
                if k in old and v < (old[k][0] or 0) - 0.5:
                    self.add(signal, f"{k}:{round(v)}", m.get("patient_id"), m.get("date"), old[k][0] - v,
                             less_text(k, old[k][0], v, m))
        self.remember(tur, cur)

    # --- tekshiruvlar --------------------------------------------------------------------
    def work(self, first: bool) -> None:
        items = _rows(self.conn, f"""SELECT id, patient_id, name, price_with_discount AS price, done_by, done_by_doctor_id,
                                     marked_done_date, status FROM plan_items WHERE status IN {DONE}""")
        status = {r["id"]: r["status"] for r in _rows(self.conn, "SELECT id, status FROM plan_items")}
        cur = {r["id"]: (r["price"] or 0, {"patient_id": r["patient_id"], "name": r["name"], "doctor": r["done_by"],
                                           "date": (r["marked_done_date"] or "")[:10]}) for r in items}

        def lost(k, v, m):
            st = status.get(k)
            what = "«bajarildi» belgisi olib tashlandi" if st else "o'chirildi"
            return (f"⚠️ Bajarilgan ish {what}\nBemor: {self.who(m.get('patient_id'))}\n"
                    f"Ish: {m.get('name')} — {pul(v)} so'm ({dmy(m.get('date'))}, {m.get('doctor') or 'shifokor yo‘q'})")

        def less(k, a, b, m):
            return (f"⚠️ Bajarilgan ish narxi kamaydi\nBemor: {self.who(m.get('patient_id'))}\n"
                    f"Ish: {m.get('name')} ({dmy(m.get('date'))}): {pul(a)} → {pul(b)} so'm (−{pul(a - b)})")
        self.compare("ish", cur, first, lost, less, "ish_kamaydi")

    def acts(self, first: bool) -> None:
        cur = {r["id"]: (r["amount"] or 0, {"patient_id": r["patient_id"], "date": (r["date"] or "")[:10],
                                            "no": r["serial_number"], "issuer": r["issuer"]})
               for r in _rows(self.conn, "SELECT id, patient_id, date, amount, serial_number, issuer FROM invoices")}

        def name(m):
            return f"akt{(' №' + str(m['no'])) if m.get('no') else ''} ({dmy(m.get('date'))})"

        def lost(k, v, m):
            return f"⚠️ Akt o'chirildi\nBemor: {self.who(m.get('patient_id'))}\n{name(m)}: {pul(v)} so'm"

        def less(k, a, b, m):
            return (f"⚠️ Akt summasi kamaydi\nBemor: {self.who(m.get('patient_id'))}\n"
                    f"{name(m)}: {pul(a)} → {pul(b)} so'm (−{pul(a - b)})")
        self.compare("akt", cur, first, lost, less, "akt_kamaydi")

    def payments(self, first: bool) -> None:
        pays = _rows(self.conn, "SELECT id, patient_id, date, amount, date_created, cash_desk, created_by FROM payments")
        cur = {r["id"]: (r["amount"] or 0, {"patient_id": r["patient_id"], "date": (r["date"] or "")[:10],
                                            "desk": r["cash_desk"]}) for r in pays}

        def lost(k, v, m):
            return (f"⚠️ Kassaga tushgan to'lov o'chirildi\nBemor: {self.who(m.get('patient_id'))}\n"
                    f"{dmy(m.get('date'))}: {pul(v)} so'm{(' · ' + m['desk']) if m.get('desk') else ''}")

        def less(k, a, b, m):
            return (f"⚠️ To'lov summasi kamaydi\nBemor: {self.who(m.get('patient_id'))}\n"
                    f"{dmy(m.get('date'))}: {pul(a)} → {pul(b)} so'm")
        self.compare("tolov", cur, first, lost, less, "tolov_ozgardi")

    def late(self) -> None:
        """Orqa sana bilan kiritilgan to'lovlar (mcp_server.oylik.late_payments — «Shifokor oyligi» bilan bir xil hisob)."""
        from mcp_server.oylik import late_payments
        for x in late_payments(self.conn):
            doc = x["doctor"] or "shifokor aniqlanmagan"
            lines = [f"🕓 Orqa sana bilan to'lov: {self.who(x['patient_id'])}, {pul(x['amount'])} so'm, "
                     f"sana {dmy(x['day'])}, kiritildi {dmy(x['made'])} ({x['late']} kun keyin"
                     f"{', kiritdi: ' + x['created_by'] if x.get('created_by') else ''})."]
            lines.append(f"«Платёж принял»: {x['pay_doctor'] or '— (bo‘sh)'}"
                         + ("" if x["asos"] == "tolov" else f"; to'lov {doc} hisobiga ({ASOS.get(x['asos'], x['asos'])})")
                         + (f" · ulush {x['percent']:g}% = {pul(x['ulush'])} so'm." if x["doctor_id"] else "."))
            davr = f"{dmy(x['davr_dan'])[:5]}–{dmy(x['davr_gacha'])[:5]}" if x["davr_dan"] else ""
            if x["oylik_berilgan"]:
                lines.append(f"{davr} oyligi {dmy(x['oylik_berilgan'])[:5]} da berilgan. "
                             f"{doc}ga qo'shimcha {pul(x['qoshimcha'])} so'm berish kerak (keyingi oylikka).")
            elif davr:
                lines.append(f"Oylik davri {davr} — hali berilmagan, ulush shu davr oyligida hisoblanadi.")
            else:
                lines.append("Bu sana uchun berilgan oylik davri yo'q — ulush oddiy oylikda hisoblanadi.")
            self.add("orqa_sana", x["id"], x["patient_id"], x["day"], x["amount"], "\n".join(lines),
                     shifokor_id=x["doctor_id"], shifokor=x["doctor"], ulush=x["ulush"],
                     davr=f"{x['davr_dan']}|{x['davr_gacha']}" if x["davr_dan"] else None, qoshimcha=x["qoshimcha"])

    def duplicates(self, since_day: str) -> None:
        """Takror xarajat: bir kunda bir kontragentga bir xil summa ikki va ko'p marta (kassa harakati)."""
        groups = defaultdict(list)
        for r in _rows(self.conn, """SELECT * FROM cash_flow WHERE type='SPENDING' AND substr(date,1,10) >= ?
                                     ORDER BY date, id""", (since_day,)):
            who = (r.get("supplier") or r.get("member") or "").strip()
            if not who or not r.get("amount"):
                continue
            groups[(r["date"][:10], who.lower(), round(abs(r["amount"]), 2), r.get("currency") or "")].append(r)
        for (day, _, amt, cur), rows in groups.items():
            if len(rows) < 2:
                continue
            who = (rows[0].get("supplier") or rows[0].get("member")).strip()
            val = f"{pul(amt)} {'so‘m' if cur in ('', 'UZS', 'SUM') else cur}"
            det = "; ".join(f"{r.get('cash_desk') or 'kassa ?'}"
                            f"{' · ' + (r.get('category') or '') if r.get('category') else ''}"
                            f"{' · ' + r['comment'] if r.get('comment') else ''}" for r in rows[:5])
            self.add("takror_xarajat", f"{day}|{who.lower()}|{amt}|{cur}|{len(rows)}", None, day, amt * len(rows),
                     f"⚠️ Takror xarajat: {dmy(day)}, {who} — {val} × {len(rows)} marta.\n{det}\n"
                     "Cliniccards'da tekshiring: ikkalasi ham to'g'rimi?")

    def doctors(self, since_day: str) -> None:
        from mcp_server.oylik import SKIP_VISITS
        marks = ",".join("?" * len(SKIP_VISITS))
        visits = defaultdict(dict)
        for v in _rows(self.conn, f"""SELECT patient_id, substr(start,1,10) AS day, doctor_id, doctor FROM visits
                                      WHERE substr(start,1,10) >= ? AND status NOT IN ({marks}) AND doctor_id IS NOT NULL""",
                       (since_day, *SKIP_VISITS)):
            visits[(v["patient_id"], v["day"])][v["doctor_id"]] = v["doctor"]
        groups = defaultdict(list)
        for i in _rows(self.conn, f"""SELECT id, patient_id, name, price_with_discount AS price, done_by_doctor_id, done_by,
                                      substr(marked_done_date,1,10) AS day, invoice_id FROM plan_items
                                      WHERE status IN {DONE} AND substr(marked_done_date,1,10) >= ?
                                      AND done_by_doctor_id IS NOT NULL""", (since_day,)):
            seen = visits.get((i["patient_id"], i["day"]))
            if seen and i["done_by_doctor_id"] not in seen:
                groups[(i["patient_id"], i["day"], i["done_by_doctor_id"])].append(i)
        for (pid, day, doc), items in groups.items():
            seen = visits[(pid, day)]
            total = sum(x["price"] or 0 for x in items)
            names = ", ".join(f"{x['name']} ({pul(x['price'])})" for x in items[:5]) + (" …" if len(items) > 5 else "")
            self.add("akt_shifokor", f"{pid}:{day}:{doc}", pid, day, total,
                     f"⚠️ Akt boshqa shifokor nomida\nBemor: {self.who(pid)}\n{dmy(day)}: ish {items[0]['done_by']} nomiga "
                     f"belgilangan, lekin o'sha kuni bemorni {', '.join(seen.values())} qabul qilgan.\n"
                     f"Ishlar: {names} — jami {pul(total)} so'm. Cliniccards'da tekshiring.")
        # to'lov: o'sha kuni qabul qilgan shifokor ≠ to'lov bog'langan akt shifokori
        act_docs = defaultdict(dict)
        for r in _rows(self.conn, """SELECT invoice_id, done_by_doctor_id, done_by FROM plan_items
                                    WHERE invoice_id IS NOT NULL AND done_by_doctor_id IS NOT NULL"""):
            act_docs[r["invoice_id"]][r["done_by_doctor_id"]] = r["done_by"]
        for p in _rows(self.conn, """SELECT id, patient_id, substr(date,1,10) AS day, amount, invoice_id FROM payments
                                    WHERE invoice_id IS NOT NULL AND substr(date,1,10) >= ?""", (since_day,)):
            seen, docs = visits.get((p["patient_id"], p["day"])), act_docs.get(p["invoice_id"])
            if seen and docs and not set(seen) & set(docs):
                self.add("tolov_shifokor", p["id"], p["patient_id"], p["day"], p["amount"],
                         f"⚠️ To'lov boshqa shifokor aktiga\nBemor: {self.who(p['patient_id'])}\n"
                         f"{dmy(p['day'])}: {pul(p['amount'])} so'm. O'sha kuni bemorni {', '.join(seen.values())} qabul qilgan, "
                         f"akt esa {', '.join(docs.values())} nomida. Cliniccards'da tekshiring.")


def check(db: DB, conn: sqlite3.Connection) -> list[dict]:
    """Bitta tekshiruv: yangi signallarni bazaga yozadi va Telegram'ga yuboriladiganlarini qaytaradi."""
    from mcp_server.oylik import ORQA_BOSHI
    first = db.meta("datchik_boshi") is None
    if first:
        db.set_meta("datchik_boshi", now())
    since = db.meta("datchik_boshi")
    history = db.meta("orqa_sana_boshi") is None   # orqa sana / takror xarajat: birinchi marta — eski holatlar ro'yxati
    f = Finder(db, conn)
    f.work(first)
    f.acts(first)
    f.payments(first)
    f.late()
    f.duplicates(ORQA_BOSHI)
    f.doctors(since[:10])
    new = []
    for s in f.found:
        old = history and s["tur"] in ("orqa_sana", "takror_xarajat")
        with db.lock:
            c = db.conn.execute("""INSERT OR IGNORE INTO signallar(vaqt, tur, kalit, bemor_id, bemor, sana, summa, xabar,
                                   shifokor_id, shifokor, ulush, davr, qoshimcha, tarixiy) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                                (now(), s["tur"], s["kalit"], s["bemor_id"], s["bemor"], s["sana"], s["summa"], s["xabar"],
                                 s["shifokor_id"], s["shifokor"], s["ulush"], s["davr"], s["qoshimcha"], int(old)))
            if c.rowcount == 1 and not old:   # yangi signal — Telegram'ga (eski holatlar faqat dasturda)
                new.append({**s, "id": c.lastrowid})
    if history:
        db.set_meta("orqa_sana_boshi", now())
    return new


def run_if_synced(db: DB, bot=None) -> int:
    """Cliniccards nusxasi yangilangan bo'lsa — tekshiradi va yangi signallarni super adminlarga yuboradi."""
    import ichki
    conn = ichki.mirror()
    if not conn:
        return 0
    try:
        row = conn.execute("SELECT value FROM meta WHERE key='synced_at'").fetchone()
        stamp = row[0] if row else ""
        if not stamp or stamp == db.meta("datchik_synced"):
            return 0
        new = check(db, conn)
        db.set_meta("datchik_synced", stamp)
    finally:
        conn.close()
    if bot:
        for s in new:
            n = bot.to_supers(s["xabar"])
            db.run("UPDATE signallar SET yuborildi=? WHERE id=?", (n, s["id"]))
    return len(new)
