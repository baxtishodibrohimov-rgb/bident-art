"""Datchik: Cliniccards'dagi shubhali holatlarni o'zi sezadi va super adminga Telegram orqali xabar beradi.

Har safar Cliniccards nusxasi (mirror.db) yangilanganda (har soatda) tekshiradi:

1. akt_shifokor   — ish (akt) bir shifokor nomiga belgilangan, lekin o'sha kuni bemorni boshqa shifokor qabul qilgan.
2. tolov_shifokor — to'lov qilingan kuni bemorni bir shifokor qabul qilgan, to'lov esa boshqa shifokor nomidagi aktga.
3. ish_kamaydi    — bajarilgan ish o'chirildi, «bajarildi» belgisi olib tashlandi yoki narxi kamaydi.
4. akt_kamaydi    — akt summasi kamaydi yoki akt o'chirildi (masalan 10 000 000 → 6 000 000).
5. tolov_ozgardi  — kassaga tushgan to'lov o'chirildi yoki summasi kamaydi.
6. eski_sana      — to'lov kiritilgan kundan oldingi sana bilan kiritildi.

Birinchi ishga tushganda faqat hozirgi holatni eslab qoladi (eski tarix bo'yicha signal bermaydi).
Har bir signal bir marta yuboriladi (signallar jadvali, UNIQUE(tur, kalit)).
"""
from __future__ import annotations

import json
import os
import sqlite3
from collections import defaultdict
from datetime import date

from db import DB, now

DONE = ("DONE", "INVOICED")
TUR_UZ = {"akt_shifokor": "Akt boshqa shifokor nomida", "tolov_shifokor": "To'lov boshqa shifokor aktiga",
          "ish_kamaydi": "Bajarilgan ish kamaydi", "akt_kamaydi": "Akt summasi kamaydi",
          "tolov_ozgardi": "To'lov o'chirildi / kamaydi", "eski_sana": "To'lov eski sana bilan",
          "kop_ozgarish": "Ko'p o'zgarish"}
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

    def add(self, tur, kalit, pid, sana, summa, xabar):
        self.found.append({"tur": tur, "kalit": str(kalit), "bemor_id": pid, "bemor": self.who(pid) if pid else "",
                           "sana": sana, "summa": summa, "xabar": xabar})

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

    def payments(self, first: bool, since: str, old_days: int) -> None:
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
        for r in pays:
            made, paid = (r["date_created"] or "")[:10], (r["date"] or "")[:10]
            if not made or not paid or (r["date_created"] or "") < since:
                continue
            try:
                late = (date.fromisoformat(made) - date.fromisoformat(paid)).days
            except ValueError:
                continue
            if late >= old_days:
                self.add("eski_sana", r["id"], r["patient_id"], paid, r["amount"],
                         f"⚠️ To'lov eski sana bilan kiritildi\nBemor: {self.who(r['patient_id'])}\n"
                         f"Summa: {pul(r['amount'])} so'm · to'lov sanasi {dmy(paid)}, kiritilgan {dmy(made)} "
                         f"({late} kun keyin){(' · kiritdi: ' + r['created_by']) if r.get('created_by') else ''}")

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
    """Bitta tekshiruv: yangi signallarni bazaga yozadi va ularni qaytaradi (hali yuborilmagan)."""
    first = db.meta("datchik_boshi") is None
    if first:
        db.set_meta("datchik_boshi", now())
    since = db.meta("datchik_boshi")
    old_days = int(os.environ.get("DATCHIK_ESKI_SANA_KUN", "1") or 1)
    f = Finder(db, conn)
    f.work(first)
    f.acts(first)
    f.payments(first, since, old_days)
    f.doctors(since[:10])
    new = []
    for s in f.found:
        with db.lock:
            c = db.conn.execute("""INSERT OR IGNORE INTO signallar(vaqt, tur, kalit, bemor_id, bemor, sana, summa, xabar)
                                   VALUES(?,?,?,?,?,?,?,?)""",
                                (now(), s["tur"], s["kalit"], s["bemor_id"], s["bemor"], s["sana"], s["summa"], s["xabar"]))
            if c.rowcount == 1:          # yangi (avval yuborilmagan) signal
                new.append({**s, "id": c.lastrowid})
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
