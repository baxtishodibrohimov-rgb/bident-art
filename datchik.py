"""Datchik — to'lov nazorati: Cliniccards'dagi shubhali holatlarni o'zi sezadi va super adminga Telegram orqali yuboradi.

Har soatlik sinxronizatsiyadan keyin (mirror.db yangilanganda) ishlaydi. Hech narsani o'zgartirmaydi — faqat xabar beradi.
Vaqtlar Toshkent vaqtida: payments.date va date_created UTC'da (+5 soat qo'shiladi), visits.start — mahalliy.

To'lov nazorati (faqat 20.12.2026 dan keyin kiritilgan yoki o'zgargan yozuvlar — DATCHIK_BOSHI):
1. boshqa_bemor    — to'lov ≥ 500 000 so'm, «Платёж принял» shifokori bemorning kuratoridan farq qiladi.
2. ikki_marta      — bitta bemorga bitta kunda bir xil summali ikki to'lov, yoki bir xil xizmat nomi bilan ikki akt.
3. qabulsiz        — to'lov kuni bemorning hech qaysi shifokorda qabuli yo'q.
4. tolov_ozgardi   — oldingi sinxronizatsiyada bor to'lov yo'qoldi, yoki summasi, sanasi yoki shifokori o'zgardi (eski → yangi).
5. oylik_haftasi   — to'lov sanasi shifokorga «Shifokor oyligi» schyoti (period_from–period_to) yozilgan haftaga tushadi,
                     lekin to'lov schyot yozilgandan keyin kiritilgan; shifokor ulushi (Sozlamalardagi foiz) ko'rsatiladi.
6. orqa_sana       — to'lov kiritilgan sana to'lov sanasidan 2 kundan ko'p keyin (5-band bo'lmasa).
7. tolov_shifokor  — akt va to'lov shifokori mos emas: to'lov bog'langan akt boshqa shifokor nomida.
Qo'shimcha: akt_shifokor (akt boshqa shifokor nomida, o'sha kuni boshqa shifokor qabul qilgan), ish_kamaydi, akt_kamaydi,
takror_xarajat (bir kunda bir kontragentga bir xil xarajat).

5, 6 va takror_xarajat bo'yicha 31.07.2026 dan 20.12.2026 gacha bo'lgan eski holatlar dasturda ro'yxat bo'lib turadi
(tarixiy), Telegram'ga yuborilmaydi. Har hodisaga bitta signal (signallar jadvali, UNIQUE(tur, kalit)).
dry_run() — tanlangan davr bo'yicha sinov: hech narsa yozmaydi va yubormaydi.
"""
from __future__ import annotations

import json
import os
import sqlite3
from collections import defaultdict

from db import DB, now
from mcp_server import oylik
from mcp_server.oylik import ASOS_UZ as ASOS

DONE = ("DONE", "INVOICED")
TUR_UZ = {"boshqa_bemor": "Boshqa shifokorning bemori", "ikki_marta": "Ikki marta yozilgan",
          "qabulsiz": "Qabulsiz to'lov", "tolov_ozgardi": "To'lov o'chirildi / o'zgardi",
          "oylik_haftasi": "Oylik berilgan haftaga to'lov", "orqa_sana": "Orqa sana bilan to'lov",
          "tolov_shifokor": "Akt va to'lov shifokori mos emas", "akt_shifokor": "Akt boshqa shifokor nomida",
          "ish_kamaydi": "Bajarilgan ish kamaydi", "akt_kamaydi": "Akt summasi kamaydi",
          "takror_xarajat": "Takror xarajat", "eski_sana": "To'lov eski sana bilan", "kop_ozgarish": "Ko'p o'zgarish"}
TOLOV_NAZORATI = ("boshqa_bemor", "ikki_marta", "qabulsiz", "tolov_ozgardi", "oylik_haftasi", "orqa_sana", "tolov_shifokor")
HISTORY = ("oylik_haftasi", "orqa_sana", "takror_xarajat")   # eski holatlar dasturda ro'yxat bo'lib turadi
EXTRA = ("shifokor_id", "shifokor", "ulush", "davr", "qoshimcha")
MAX_LOST = 25          # bir yo'la shundan ko'p yozuv yo'qolsa — bitta umumiy signal (ko'chirish o'zgargan bo'lishi mumkin)
KATTA_TOLOV = 500_000  # 1-signal: shundan katta to'lov


def cutoff() -> str:
    """Shu sanadan (Toshkent vaqti) keyin kiritilgan yozuvlar tekshiriladi."""
    return (os.environ.get("DATCHIK_BOSHI") or "2026-12-20").strip()


def pul(v) -> str:
    return f"{round(float(v or 0)):,}".replace(",", " ")


def dmy(s) -> str:
    s = str(s or "")
    return f"{s[8:10]}.{s[5:7]}.{s[:4]}" if len(s) >= 10 else s


def dmyt(s) -> str:
    """'2026-09-17 12:17:29' → '17.09.2026 12:17'."""
    s = str(s or "")
    return dmy(s) + (f" {s[11:16]}" if len(s) >= 16 else "")


def _rows(conn, sql, args=()) -> list[dict]:
    return [dict(r) for r in conn.execute(sql, args)]


class Finder:
    def __init__(self, db: DB | None, conn: sqlite3.Connection, rng: tuple[str, str] | None = None):
        """rng — sinov (dry_run): faqat shu kunlar (to'lov kuni) tekshiriladi, 20.12 chegarasi qo'llanmaydi."""
        self.db, self.conn, self.rng = db, conn, rng
        self.cut = cutoff()
        self.found: list[dict] = []
        self.patients = {r["id"]: r for r in _rows(conn, "SELECT id, full_name, card, curator_id, curator FROM patients")}
        who = ", doctor_id, doctor" if oylik._has_col(conn, "payments", "doctor") else ", NULL AS doctor_id, NULL AS doctor"
        self.pays = _rows(conn, f"""SELECT id, patient_id, {oylik.local_sql('date')} AS date,
                                    {oylik.local_sql('date_created')} AS made, amount, cash_desk, created_by,
                                    invoice_id{who} FROM payments ORDER BY date, id""")
        for p in self.pays:
            p["day"] = (p["date"] or "")[:10]
        self._act_docs = None

    # --- umumiy ----------------------------------------------------------------------
    def who(self, pid) -> str:
        p = self.patients.get(pid)
        if not p:
            return f"bemor #{pid}"
        return p["full_name"] + (f" (karta {p['card']})" if p.get("card") else "")

    def act_docs(self) -> dict[str, dict]:
        """Akt (invoice) → {shifokor_id: ism} (akt qatorlarini bajargan shifokorlar)."""
        if self._act_docs is None:
            self._act_docs = defaultdict(dict)
            for r in _rows(self.conn, """SELECT invoice_id, done_by_doctor_id, done_by FROM plan_items
                                         WHERE invoice_id IS NOT NULL AND done_by_doctor_id IS NOT NULL"""):
                self._act_docs[r["invoice_id"]][r["done_by_doctor_id"]] = r["done_by"]
        return self._act_docs

    def status(self, day: str, made: str | None = None) -> str | None:
        """Yozuvni tekshirish kerakmi: 'new' — signal (Telegram), 'old' — eski holat (faqat ro'yxat), None — yo'q."""
        if self.rng:
            return "new" if self.rng[0] <= (day or "") <= self.rng[1] else None
        if ((made or day) or "")[:10] >= self.cut:
            return "new"
        return "old" if (day or "") >= oylik.ORQA_BOSHI else None

    def add(self, tur, kalit, pid, sana, summa, xabar, old=False, **extra):
        self.found.append({"tur": tur, "kalit": str(kalit), "bemor_id": pid, "bemor": self.who(pid) if pid else "",
                           "sana": sana, "summa": summa, "xabar": xabar, "tarixiy": int(bool(old)),
                           **{k: extra.get(k) for k in EXTRA}})

    def card(self, tur: str, p: dict, *lines: str) -> str:
        """Telegram xabari: signal turi, bemor, sana-vaqt, summa, «Платёж принял», akt shifokori, kurator, kim kiritgani."""
        pt = self.patients.get(p.get("patient_id")) or {}
        acts = self.act_docs().get(p.get("invoice_id")) or {}
        made = p.get("made") or ""
        out = [f"🚨 {TUR_UZ.get(tur, tur)}",
               f"Bemor: {self.who(p.get('patient_id'))}",
               f"Sana: {dmyt(p.get('date'))}" + (f" (kiritildi {dmyt(made)})" if made[:16] != (p.get("date") or "")[:16] else ""),
               f"Summa: {pul(p.get('amount'))} so'm",
               f"«Платёж принял»: {p.get('doctor') or '—'}",
               f"Akt shifokori: {', '.join(acts.values()) if acts else '—'}",
               f"Kurator: {pt.get('curator') or '—'}",
               f"Kiritdi: {p.get('created_by') or '—'}"]
        return "\n".join(out + [x for x in lines if x])

    # --- holatni eslash ----------------------------------------------------------------
    def snapshot(self, tur: str) -> dict[str, tuple[float, dict]]:
        return {r["kalit"]: (r["qiymat"], json.loads(r["malumot"] or "{}"))
                for r in self.db.q("SELECT * FROM datchik_kuzatuv WHERE tur=?", (tur,))}

    def remember(self, tur: str, rows: dict[str, tuple[float, dict]]) -> None:
        with self.db.tx():
            self.db.conn.execute("DELETE FROM datchik_kuzatuv WHERE tur=?", (tur,))
            self.db.conn.executemany("INSERT INTO datchik_kuzatuv(tur, kalit, qiymat, malumot) VALUES(?,?,?,?)",
                                     [(tur, k, v, json.dumps(m, ensure_ascii=False)) for k, (v, m) in rows.items()])

    def too_many(self, tur: str, n: int, signal: str) -> bool:
        if n <= MAX_LOST:
            return False
        self.add("kop_ozgarish", f"{tur}:{now()[:13]}", None, now()[:10], None,
                 f"⚠️ Cliniccards ma'lumotida bir yo'la {n} ta yozuv ({TUR_UZ.get(signal, tur)}) yo'qoldi. "
                 "Ko'chirish sozlamasi o'zgargan bo'lishi mumkin — Cliniccards'da tekshiring.")
        return True

    def compare(self, tur: str, cur: dict, first: bool, lost_text, less_text, signal: str) -> None:
        old = self.snapshot(tur)
        if not first:
            lost = [k for k in old if k not in cur]
            if not self.too_many(tur, len(lost), signal):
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

    # 4. o'chirilgan yoki o'zgartirilgan to'lov
    def changed(self, first: bool) -> None:
        cur = {p["id"]: (p["amount"] or 0, {"v": 2, "patient_id": p["patient_id"], "date": (p["date"] or "")[:16],
                                            "doctor": p.get("doctor") or "", "desk": p["cash_desk"],
                                            "made": (p["made"] or "")[:16], "created_by": p["created_by"],
                                            "invoice_id": p["invoice_id"]}) for p in self.pays}
        old = self.snapshot("tolov")
        if not first:
            lost = [k for k in old if k not in cur]
            if not self.too_many("tolov", len(lost), "tolov_ozgardi"):
                for k in lost:
                    v, m = old[k]
                    p = {**m, "amount": v}
                    self.add("tolov_ozgardi", f"{k}:yoq", m.get("patient_id"), (m.get("date") or "")[:10], v,
                             self.card("tolov_ozgardi", p, "❌ To'lov o'chirildi (Cliniccards'da endi yo'q)."))
            for k, (v, m) in cur.items():
                if k not in old:
                    continue
                ov, om = old[k]
                diff = []
                if abs(v - (ov or 0)) > 0.5:
                    diff.append(f"Summa: {pul(ov)} → {pul(v)} so'm")
                if om.get("v") == 2:          # eski nusxada sana UTC kun, shifokor yo'q edi — solishtirilmaydi
                    if (om.get("date") or "") != m["date"]:
                        diff.append(f"Sana: {dmyt(om.get('date'))} → {dmyt(m['date'])}")
                    if (om.get("doctor") or "") != m["doctor"]:
                        diff.append(f"«Платёж принял»: {om.get('doctor') or '—'} → {m['doctor'] or '—'}")
                if diff:
                    p = next(x for x in self.pays if x["id"] == k)
                    self.add("tolov_ozgardi", f"{k}:{round(v)}|{m['date']}|{m['doctor']}", m["patient_id"],
                             m["date"][:10], v, self.card("tolov_ozgardi", p, "✏️ To'lov o'zgartirildi:", *diff))
        self.remember("tolov", cur)

    # 1. boshqa shifokorning bemori
    def other_patient(self) -> None:
        for p in self.pays:
            st = self.status(p["day"], p["made"])
            if st != "new" or (p["amount"] or 0) < KATTA_TOLOV or not p.get("doctor"):
                continue
            pt = self.patients.get(p["patient_id"]) or {}
            if not pt.get("curator"):
                continue
            same = (p.get("doctor_id") and p["doctor_id"] == pt.get("curator_id")) or \
                oylik.norm(p["doctor"]) == oylik.norm(pt["curator"]) or oylik.same_person(p["doctor"], pt["curator"])
            if not same:
                self.add("boshqa_bemor", p["id"], p["patient_id"], p["day"], p["amount"],
                         self.card("boshqa_bemor", p, f"To'lovni {p['doctor']} qabul qilgan, bemorning kuratori esa "
                                                      f"{pt['curator']}."))

    # 2. ikki marta yozilgan
    def twice(self) -> None:
        groups = defaultdict(list)
        for p in self.pays:
            if p["amount"]:
                groups[(p["patient_id"], p["day"], round(p["amount"], 2))].append(p)
        for (pid, day, amt), rows in groups.items():
            if len(rows) < 2 or not any(self.status(day, r["made"]) == "new" for r in rows):
                continue
            times = ", ".join(f"{dmyt(r['date'])[11:]} (kiritdi {r['created_by'] or '—'})" for r in rows)
            self.add("ikki_marta", f"tolov|{pid}|{day}|{amt}|{len(rows)}", pid, day, amt * len(rows),
                     self.card("ikki_marta", rows[-1], f"Bir kunda bir xil summa {len(rows)} marta: {times}."))
        acts = defaultdict(dict)
        for r in _rows(self.conn, """SELECT i.id, i.patient_id, substr(i.date,1,10) AS day, i.serial_number, i.issuer,
                                            it.name, it.price, it.quantity
                                     FROM invoice_items it JOIN invoices i ON i.id = it.invoice_id
                                     WHERE coalesce(it.name,'') <> ''"""):
            acts[(r["patient_id"], r["day"], oylik.norm(r["name"]))].setdefault(r["id"], r)
        for (pid, day, _), by in acts.items():
            if len(by) < 2 or self.status(day, day) != "new":
                continue
            rows = list(by.values())
            pt = self.patients.get(pid) or {}
            docs = {d for r in rows for d in (self.act_docs().get(r["id"]) or {}).values()} or {r["issuer"] for r in rows if r["issuer"]}
            total = sum((r["price"] or 0) * (r["quantity"] or 1) for r in rows)
            nums = ", ".join(f"№{r['serial_number']}" if r["serial_number"] else f"#{r['id']}" for r in rows)
            self.add("ikki_marta", f"akt|{pid}|{day}|{oylik.norm(rows[0]['name'])}|{len(rows)}", pid, day, total,
                     "\n".join([f"🚨 {TUR_UZ['ikki_marta']}", f"Bemor: {self.who(pid)}", f"Sana: {dmy(day)}",
                                f"Xizmat: {rows[0]['name']} — {len(rows)} ta aktda ({nums})",
                                f"Summa: {pul(total)} so'm", f"Akt shifokori: {', '.join(sorted(docs)) or '—'}",
                                f"Kurator: {pt.get('curator') or '—'}"]))

    # 3. qabulsiz to'lov
    def no_visit(self) -> None:
        marks = ",".join("?" * len(oylik.SKIP_VISITS))
        seen = {(r["patient_id"], r["day"]) for r in _rows(
            self.conn, f"SELECT DISTINCT patient_id, substr(start,1,10) AS day FROM visits WHERE status NOT IN ({marks})",
            oylik.SKIP_VISITS)}
        for p in self.pays:
            if self.status(p["day"], p["made"]) == "new" and (p["patient_id"], p["day"]) not in seen:
                self.add("qabulsiz", p["id"], p["patient_id"], p["day"], p["amount"],
                         self.card("qabulsiz", p, f"{dmy(p['day'])} kuni bemorning hech qaysi shifokorda qabuli yo'q."))

    # 5–6. oylik berilgan haftaga to'lov va orqa sana bilan to'lov
    def late(self) -> None:
        pays = {p["id"]: p for p in self.pays}
        for x in oylik.late_payments(self.conn):
            st = self.status(x["day"], x["made_at"])
            if not st:
                continue
            p = pays.get(x["id"]) or {**x, "date": x["date"], "made": x["made_at"]}
            doc = x["doctor"] or "shifokor aniqlanmagan"
            davr = f"{dmy(x['davr_dan'])[:5]}–{dmy(x['davr_gacha'])[:5]}" if x["davr_dan"] else ""
            lines = [f"Kiritildi {x['late']} kun keyin."]
            if x["asos"] != "tolov":
                lines.append(f"To'lov {doc} hisobiga ({ASOS.get(x['asos'], x['asos'])}).")
            if x["tur"] == "oylik_haftasi":
                lines.append(f"{davr} oyligi {dmy(x['oylik_berilgan'])[:5]} da yozilgan, to'lov undan keyin kiritilgan.")
                lines.append(f"{doc} ulushi {x['percent']:g}% = {pul(x['ulush'])} so'm — keyingi oylikka qo'shish kerak.")
            elif davr:
                lines.append(f"Oylik davri {davr} — hali yozilmagan, ulush ({x['percent']:g}% = {pul(x['ulush'])} so'm) "
                             "shu davr oyligida hisoblanadi.")
            elif x["doctor_id"]:
                lines.append(f"Ulush {x['percent']:g}% = {pul(x['ulush'])} so'm (oddiy oylikda hisoblanadi).")
            self.add(x["tur"], x["id"], x["patient_id"], x["day"], x["amount"], self.card(x["tur"], p, *lines),
                     old=st == "old", shifokor_id=x["doctor_id"], shifokor=x["doctor"], ulush=x["ulush"],
                     davr=f"{x['davr_dan']}|{x['davr_gacha']}" if x["davr_dan"] else None, qoshimcha=x["qoshimcha"])

    # 7. akt va to'lov shifokori mos emas
    def act_vs_payment(self, visits: dict) -> None:
        for p in self.pays:
            if not p["invoice_id"] or self.status(p["day"], p["made"]) != "new":
                continue
            docs = self.act_docs().get(p["invoice_id"])
            if not docs:
                continue
            if p.get("doctor"):
                ok = (p.get("doctor_id") in docs) or any(oylik.same_person(p["doctor"], n) or oylik.norm(p["doctor"]) == oylik.norm(n)
                                                         for n in docs.values())
                why = f"To'lovni {p['doctor']} qabul qilgan, akt esa {', '.join(docs.values())} nomida."
            else:
                seen = visits.get((p["patient_id"], p["day"]))
                ok = not seen or bool(set(seen) & set(docs))
                why = f"O'sha kuni bemorni {', '.join((seen or {}).values())} qabul qilgan, akt esa {', '.join(docs.values())} nomida."
            if not ok:
                self.add("tolov_shifokor", p["id"], p["patient_id"], p["day"], p["amount"], self.card("tolov_shifokor", p, why))

    def duplicates(self) -> None:
        """Takror xarajat: bir kunda bir kontragentga bir xil summa ikki va ko'p marta (kassa harakati)."""
        groups = defaultdict(list)
        for r in _rows(self.conn, """SELECT * FROM cash_flow WHERE type='SPENDING' AND substr(date,1,10) >= ?
                                     ORDER BY date, id""", (oylik.ORQA_BOSHI,)):
            who = (r.get("supplier") or r.get("member") or "").strip()
            if not who or not r.get("amount"):
                continue
            groups[(r["date"][:10], who.lower(), round(abs(r["amount"]), 2), r.get("currency") or "")].append(r)
        for (day, _, amt, cur), rows in groups.items():
            st = self.status(day, day)
            if len(rows) < 2 or not st:
                continue
            who = (rows[0].get("supplier") or rows[0].get("member")).strip()
            val = f"{pul(amt)} {'so‘m' if cur in ('', 'UZS', 'SUM') else cur}"
            det = "; ".join(f"{r.get('cash_desk') or 'kassa ?'}"
                            f"{' · ' + (r.get('category') or '') if r.get('category') else ''}"
                            f"{' · ' + r['comment'] if r.get('comment') else ''}" for r in rows[:5])
            self.add("takror_xarajat", f"{day}|{who.lower()}|{amt}|{cur}|{len(rows)}", None, day, amt * len(rows),
                     f"⚠️ Takror xarajat: {dmy(day)}, {who} — {val} × {len(rows)} marta.\n{det}\n"
                     "Cliniccards'da tekshiring: ikkalasi ham to'g'rimi?", old=st == "old")

    def visits_by_day(self, since_day: str) -> dict:
        marks = ",".join("?" * len(oylik.SKIP_VISITS))
        visits = defaultdict(dict)
        for v in _rows(self.conn, f"""SELECT patient_id, substr(start,1,10) AS day, doctor_id, doctor FROM visits
                                      WHERE substr(start,1,10) >= ? AND status NOT IN ({marks}) AND doctor_id IS NOT NULL""",
                       (since_day, *oylik.SKIP_VISITS)):
            visits[(v["patient_id"], v["day"])][v["doctor_id"]] = v["doctor"]
        return visits

    def doctors(self, since_day: str, visits: dict) -> None:
        """Akt boshqa shifokor nomida: ish bir shifokorga belgilangan, o'sha kuni bemorni boshqa shifokor qabul qilgan."""
        groups = defaultdict(list)
        for i in _rows(self.conn, f"""SELECT id, patient_id, name, price_with_discount AS price, done_by_doctor_id, done_by,
                                      substr(marked_done_date,1,10) AS day, invoice_id FROM plan_items
                                      WHERE status IN {DONE} AND substr(marked_done_date,1,10) >= ?
                                      AND done_by_doctor_id IS NOT NULL""", (since_day,)):
            if self.rng and not (self.rng[0] <= i["day"] <= self.rng[1]):
                continue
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


def check(db: DB, conn: sqlite3.Connection) -> list[dict]:
    """Bitta tekshiruv: yangi signallarni bazaga yozadi va Telegram'ga yuboriladiganlarini qaytaradi."""
    first = db.meta("datchik_boshi") is None
    if first:
        db.set_meta("datchik_boshi", now())
    since = db.meta("datchik_boshi")[:10]
    f = Finder(db, conn)
    f.work(first)
    f.acts(first)
    f.changed(first)
    f.other_patient()
    f.twice()
    f.no_visit()
    f.late()
    visits = f.visits_by_day(min(since, f.cut, oylik.ORQA_BOSHI))
    f.act_vs_payment(visits)
    f.duplicates()
    f.doctors(since, visits)
    new = []
    for s in f.found:
        with db.lock:
            c = db.conn.execute("""INSERT OR IGNORE INTO signallar(vaqt, tur, kalit, bemor_id, bemor, sana, summa, xabar,
                                   shifokor_id, shifokor, ulush, davr, qoshimcha, tarixiy) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                                (now(), s["tur"], s["kalit"], s["bemor_id"], s["bemor"], s["sana"], s["summa"], s["xabar"],
                                 s["shifokor_id"], s["shifokor"], s["ulush"], s["davr"], s["qoshimcha"], s["tarixiy"]))
            if c.rowcount == 1 and not s["tarixiy"]:   # yangi signal — Telegram'ga (eski holatlar faqat dasturda)
                new.append({**s, "id": c.lastrowid})
    return new


def dry_run(conn: sqlite3.Connection, dan: str, gacha: str) -> dict:
    """Sinov: dan–gacha (to'lov kuni) bo'yicha signallar qancha bo'lardi. Hech narsa yozmaydi, Telegram'ga yubormaydi.
    4-signal (o'chirilgan / o'zgartirilgan to'lov) sinxronizatsiyalarni solishtiradi — tarix bo'yicha sinab bo'lmaydi."""
    f = Finder(None, conn, (dan, gacha))
    f.other_patient()
    f.twice()
    f.no_visit()
    f.late()
    visits = f.visits_by_day(dan)
    f.act_vs_payment(visits)
    f.duplicates()
    f.doctors(dan, visits)
    counts = {k: 0 for k in TUR_UZ if k not in ("eski_sana", "kop_ozgarish", "ish_kamaydi", "akt_kamaydi")}
    for s in f.found:
        counts[s["tur"]] = counts.get(s["tur"], 0) + 1
    return {"dan": dan, "gacha": gacha, "counts": counts, "rows": f.found}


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
