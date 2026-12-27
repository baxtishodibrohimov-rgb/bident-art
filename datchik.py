"""Datchik — to'lov nazorati: Cliniccards'dagi shubhali holatlarni o'zi sezadi va super adminga Telegram orqali yuboradi.

Har soatlik sinxronizatsiyadan keyin (mirror.db yangilanganda) ishlaydi. Hech narsani o'zgartirmaydi — faqat xabar beradi.
Vaqtlar Toshkent vaqtida: payments.date va date_created UTC'da (+5 soat), visits.start — mahalliy.
Foizlar — Sozlamalardagi shifokor foizi (Abdulatif 25%, Ahrorxon 20%).

To'lov nazorati:
1. oylik_haftasi  — Yopilgan haftaga to'lov: to'lov sanasi «Shifokor oyligi» schyoti (period_from–period_to) yozilgan
                    haftaga tushadi (qaysi shifokorniki bo'lsa ham), to'lov esa oylik yozilgandan keyin kiritilgan; ulush farqi.
2. tolov_shifokor — Akt va to'lov shifokori boshqa: «Платёж принял» ≠ akt shifokori (invoices.issuer); to'lov aktga
                    bog'lanmagan bo'lsa — bemorning to'lanmagan aktlari.
3. ikki_marta     — bitta bemorga bitta kunda bir xil summali ikki to'lov, yoki bir xil xizmatli ikki akt.
4. qabulsiz       — to'lov kuni bemorning hech qaysi shifokorda qabuli yo'q.
5. tolov_ozgardi  — oldingi sinxronizatsiyada bor to'lov yo'qoldi yoki summasi, sanasi, shifokori o'zgardi (eski → yangi).
6. akt_kamaydi    — akt summasi kamaydi (chegirma) yoki akt o'chirildi; aktga to'lov qilingan bo'lsa — alohida aytiladi.
7. oylik_xato     — «Shifokor oyligi» schyoti shu davrda ishlab topilgan ulushdan (to'lovlar × foiz) 1 000 so'mdan ko'p farq qiladi.
8. katta_qarz     — har dushanba ertalab bitta ro'yxat: qarz 1 000 000 dan katta, 30 kundan beri to'lov yo'q (Sozlamalarda).
Qo'shimcha: boshqa_bemor («Платёж принял» ≠ kurator), orqa_sana (2 kundan ko'p kechikib kiritilgan), akt_shifokor,
ish_kamaydi, takror_xarajat, kop_ozgarish (bir yo'la ko'p yozuv yo'qolsa — bitta umumiy xabar).

Faqat 20.12.2026 dan keyin kiritilgan yoki o'zgargan yozuvlar Telegram'ga boradi (DATCHIK_BOSHI). Oxirgi 6 oydagi eski
holatlar o'sha ro'yxatda «eski» belgisi bilan turadi (tarixiy), Telegram'ga yuborilmaydi. Har hodisaga bitta signal
(signallar jadvali, UNIQUE(tur, kalit)). dry_run() — tanlangan davr bo'yicha sinov: hech narsa yozmaydi va yubormaydi.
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
TUR_UZ = {  # to'lov nazorati (1–8) va qo'shimcha signallar — dasturda va Telegram'da shu nomlar bilan
    "oylik_haftasi": "1. Yopilgan haftaga to'lov", "tolov_shifokor": "2. Akt va to'lov shifokori boshqa",
    "ikki_marta": "3. Ikki marta yozilgan", "qabulsiz": "4. Qabulsiz to'lov",
    "tolov_ozgardi": "5. To'lov o'chirildi / o'zgardi", "akt_kamaydi": "6. Akt summasi o'zgartirildi",
    "oylik_xato": "7. Oylik noto'g'ri yozildi", "katta_qarz": "8. Katta qarz",
    "boshqa_bemor": "Boshqa shifokorning bemori", "orqa_sana": "Orqa sana bilan to'lov",
    "akt_shifokor": "Akt boshqa shifokor nomida", "ish_kamaydi": "Bajarilgan ish kamaydi",
    "takror_xarajat": "Takror xarajat", "oylik_fiks": "9. Fiks oylik farqi", "kop_ozgarish": "Ko'p o'zgarish", "eski_sana": "To'lov eski sana bilan",
    "tolov_qoida": "10. To'lov boshqa odam nomiga yozildi"}
OYLIK_FARQ = 1000      # oylik schyoti va ishlab topilgan ulush farqi shundan ko'p bo'lsa — signal
TOLOV_NAZORATI = ("tolov_qoida", "oylik_haftasi", "ikki_marta", "tolov_ozgardi", "akt_kamaydi",
                  "oylik_xato", "katta_qarz", "oylik_fiks")
# 27.12.2026 dan chiqmaydi (o'rniga «To'lov boshqa odam nomiga yozildi»); eski yozuvlari tarixda qoladi
OLIB_TASHLANGAN = ("boshqa_bemor", "tolov_shifokor", "qabulsiz")
EXTRA = ("shifokor_id", "shifokor", "ulush", "davr", "qoshimcha")
MAX_LOST = 25          # bir yo'la shundan ko'p yozuv yo'qolsa — bitta umumiy signal (ko'chirish o'zgargan bo'lishi mumkin)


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
        self.tarix = oylik.tarix_boshi()
        self.found: list[dict] = []
        self.patients = {r["id"]: r for r in _rows(conn, "SELECT id, full_name, card, curator_id, curator FROM patients")}
        who = ", doctor_id, doctor" if oylik._has_col(conn, "payments", "doctor") else ", NULL AS doctor_id, NULL AS doctor"
        self.pays = _rows(conn, f"""SELECT id, patient_id, {oylik.local_sql('date')} AS date,
                                    {oylik.local_sql('date_created')} AS made, amount, cash_desk, created_by,
                                    invoice_id{who} FROM payments ORDER BY date, id""")
        for p in self.pays:
            p["day"] = (p["date"] or "")[:10]
        self._act_docs = None
        self.invoices = {r["id"]: r for r in _rows(conn, """SELECT id, patient_id, substr(date,1,10) AS day, amount, issuer_id,
                                                            issuer, serial_number FROM invoices""")}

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
        return "old" if (day or "") >= self.tarix else None

    def add(self, tur, kalit, pid, sana, summa, xabar, old=False, **extra):
        self.found.append({"tur": tur, "kalit": str(kalit), "bemor_id": pid, "bemor": self.who(pid) if pid else "",
                           "sana": sana, "summa": summa, "xabar": xabar, "tarixiy": int(bool(old)),
                           **{k: extra.get(k) for k in EXTRA}})

    def issuer(self, invoice_id) -> str:
        return (self.invoices.get(invoice_id) or {}).get("issuer") or ""

    def card(self, tur: str, p: dict, *lines: str, akt: str | None = None) -> str:
        """Telegram xabari: signal turi, bemor, sana-vaqt, summa, «Платёж принял», akt shifokori, kurator, kim kiritgani."""
        pt = self.patients.get(p.get("patient_id")) or {}
        if akt is None:
            akt = self.issuer(p.get("invoice_id")) or ", ".join((self.act_docs().get(p.get("invoice_id")) or {}).values())
        made = p.get("made") or ""
        out = [f"🚨 {TUR_UZ.get(tur, tur)}",
               f"Bemor: {self.who(p.get('patient_id'))}",
               f"Sana: {dmyt(p.get('date'))}" + (f" (kiritildi {dmyt(made)})" if made[:16] != (p.get("date") or "")[:16] else ""),
               f"Summa: {pul(p.get('amount'))} so'm",
               f"«Платёж принял»: {p.get('doctor') or '—'}",
               f"Akt shifokori: {akt or '—'}",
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
        """Akt summasi kamaytirildi: akt summasi kamaydi (chegirma qo'shildi) yoki akt o'chirildi; aktga qancha to'langani."""
        paid = defaultdict(float)
        for p in self.pays:
            if p["invoice_id"]:
                paid[p["invoice_id"]] += p["amount"] or 0
        cur = {r["id"]: (r["amount"] or 0, {"patient_id": r["patient_id"], "date": (r["date"] or "")[:10],
                                            "no": r["serial_number"], "issuer": r["issuer"], "paid": paid.get(r["id"], 0)})
               for r in _rows(self.conn, "SELECT id, patient_id, date, amount, serial_number, issuer FROM invoices")}

        def head(m, what):
            pt = self.patients.get(m.get("patient_id")) or {}
            no = f" №{m['no']}" if m.get("no") else ""
            return [f"🚨 {TUR_UZ['akt_kamaydi']}: {what}", f"Bemor: {self.who(m.get('patient_id'))}",
                    f"Akt{no}, sana: {dmy(m.get('date'))}", f"Akt shifokori: {m.get('issuer') or '—'}",
                    f"Kurator: {pt.get('curator') or '—'}"]

        def money(m):
            return (f"Aktga to'langan: {pul(m.get('paid'))} so'm — to'lovdan keyin o'zgartirilgan!" if m.get("paid")
                    else "Aktga hali to'lov qilinmagan.")

        if not first:   # akt summasi oshgani ham (tasdiqlangan akt har qanday o'zgartirilsa); to'lovli akt yopilsa
            old = self.snapshot("akt")
            new_by_patient = defaultdict(list)
            for k, (v, m) in cur.items():
                if k not in old:
                    new_by_patient[m.get("patient_id")].append((k, v, m))
                elif v > (old[k][0] or 0) + 0.5:
                    a = old[k][0] or 0
                    self.add("akt_kamaydi", f"{k}:{round(v)}", m.get("patient_id"), m.get("date"), v - a,
                             "\n".join(head(m, "summa o'zgartirildi (oshdi)") + [f"Summa: {pul(a)} → {pul(v)} so'm (+{pul(v - a)})",
                                                                                money(m)]))
            lost_keys = [k for k in old if k not in cur]
            if len(lost_keys) <= MAX_LOST:
                for k in lost_keys:
                    v, m = old[k]
                    yangi = new_by_patient.get(m.get("patient_id")) or []
                    if not m.get("paid") and not yangi:
                        continue
                    no = f" №{m['no']}" if m.get("no") else ""
                    lines = [f"🚨 {TUR_UZ['tolov_ozgardi']}: akt{no} ({dmy(m.get('date'))}, {pul(v)} so'm) o'chirildi/yopildi",
                             f"Bemor: {self.who(m.get('patient_id'))}", f"Akt shifokori: {m.get('issuer') or '—'}"]
                    if m.get("paid"):
                        lines.append(f"Bu aktga {pul(m['paid'])} so'm to'lov qabul qilingan edi.")
                    for nk, nv, nm in yangi[:3]:
                        nno = f" №{nm['no']}" if nm.get("no") else ""
                        lines.append(f"O'rniga yangi akt ochildi{nno}: {dmy(nm.get('date'))}, {pul(nv)} so'm, {nm.get('issuer') or '—'}.")
                    self.add("tolov_ozgardi", f"akt:{k}:yoq", m.get("patient_id"), m.get("date"), v, "\n".join(lines))

        def lost(k, v, m):
            return "\n".join(head(m, "akt o'chirildi") + [f"Summa: {pul(v)} so'm → 0", money(m)])

        def less(k, a, b, m):
            return "\n".join(head(m, "summa kamaydi (chegirma?)") + [f"Summa: {pul(a)} → {pul(b)} so'm (−{pul(a - b)})",
                                                                      money(m)])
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

    # 10. 27.12.2026 dan: yangi akt to'lovi akt shifokori, eski akt to'lovi kurator nomiga yozilishi kerak
    def rule_payee(self) -> None:
        for p in self.pays:
            if (p.get("day") or "") < oylik.AKT_BOSHI or not p["amount"] or not p.get("doctor") or not p.get("invoice_id"):
                continue
            st = self.status(p["day"], p["made"])
            inv = self.invoices.get(p["invoice_id"])
            if not st or not inv:
                continue
            pt = self.patients.get(p["patient_id"]) or {}
            r = oylik.rule_payee({**p, "curator_id": pt.get("curator_id"), "curator": pt.get("curator")},
                                 {"day": inv["day"], "issuer_id": inv["issuer_id"], "issuer": inv["issuer"]})
            if not r or self._same_doc(p, r[0] if not str(r[0]).startswith("ism:") else None, r[1]):
                continue
            n = f" №{inv['serial_number']}" if inv.get("serial_number") else ""
            why = (f"Yangi akt{n} ({dmy(inv['day'])}) {r[1]} nomida — to'lov unga yozilishi kerak edi, "
                   if r[2] == "akt" else f"Eski akt{n} ({dmy(inv['day'])}) — to'lov bemor kuratori {r[1]} ga yozilishi kerak edi, ")
            self.add("tolov_qoida", p["id"], p["patient_id"], p["day"], p["amount"],
                     self.card("tolov_qoida", p, why + f"lekin «Платёж принял»: {p['doctor']}."), old=st == "old")

    # 1. boshqa shifokorning bemori
    def other_patient(self) -> None:
        for p in self.pays:
            st = self.status(p["day"], p["made"])
            if not st or not p["amount"] or not p.get("doctor"):
                continue
            pt = self.patients.get(p["patient_id"]) or {}
            if not pt.get("curator"):
                continue
            same = (p.get("doctor_id") and p["doctor_id"] == pt.get("curator_id")) or \
                oylik.norm(p["doctor"]) == oylik.norm(pt["curator"]) or oylik.same_person(p["doctor"], pt["curator"])
            if not same:
                self.add("boshqa_bemor", p["id"], p["patient_id"], p["day"], p["amount"],
                         self.card("boshqa_bemor", p, f"To'lovni {p['doctor']} qabul qilgan, bemorning kuratori esa "
                                                      f"{pt['curator']}."), old=st == "old")

    # 2. ikki marta yozilgan
    def twice(self) -> None:
        groups = defaultdict(list)
        for p in self.pays:
            if p["amount"]:
                groups[(p["patient_id"], p["day"], round(p["amount"], 2))].append(p)
        for (pid, day, amt), rows in groups.items():
            sts = {self.status(day, r["made"]) for r in rows}
            if len(rows) < 2 or not sts - {None}:
                continue
            times = ", ".join(f"{dmyt(r['date'])[11:]} (kiritdi {r['created_by'] or '—'})" for r in rows)
            self.add("ikki_marta", f"tolov|{pid}|{day}|{amt}|{len(rows)}", pid, day, amt * len(rows),
                     self.card("ikki_marta", rows[-1], f"Bir kunda bir xil summa {len(rows)} marta: {times}."),
                     old="new" not in sts)
        acts = defaultdict(dict)
        for r in _rows(self.conn, """SELECT i.id, i.patient_id, substr(i.date,1,10) AS day, i.serial_number, i.issuer,
                                            it.name, it.price, it.quantity
                                     FROM invoice_items it JOIN invoices i ON i.id = it.invoice_id
                                     WHERE coalesce(it.name,'') <> ''"""):
            acts[(r["patient_id"], r["day"], oylik.norm(r["name"]))].setdefault(r["id"], r)
        for (pid, day, _), by in acts.items():
            st = self.status(day, day)
            if len(by) < 2 or not st:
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
                                f"Kurator: {pt.get('curator') or '—'}"]), old=st == "old")

    # 3. qabulsiz to'lov
    def no_visit(self) -> None:
        marks = ",".join("?" * len(oylik.SKIP_VISITS))
        seen = {(r["patient_id"], r["day"]) for r in _rows(
            self.conn, f"SELECT DISTINCT patient_id, substr(start,1,10) AS day FROM visits WHERE status NOT IN ({marks})",
            oylik.SKIP_VISITS)}
        for p in self.pays:
            st = self.status(p["day"], p["made"])
            if st and (p["patient_id"], p["day"]) not in seen:
                self.add("qabulsiz", p["id"], p["patient_id"], p["day"], p["amount"],
                         self.card("qabulsiz", p, f"{dmy(p['day'])} kuni bemorning hech qaysi shifokorda qabuli yo'q."),
                         old=st == "old")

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
            if x["tur"] == "oylik_haftasi" and x["oylik_berilgan"]:
                lines.append(f"{davr} oyligi {dmy(x['oylik_berilgan'])[:5]} da yozilgan, to'lov undan keyin kiritilgan.")
                lines.append(f"{doc} ulushi {x['percent']:g}% = {pul(x['ulush'])} so'm — keyingi oylikka qo'shish kerak.")
            elif x["tur"] == "oylik_haftasi":
                lines.append(f"Bu hafta oyligi {x['boshqa_yopgan']}ga {dmy(x['boshqa_yopilgan_sana'])[:5]} da yozilgan, "
                             "to'lov undan keyin kiritilgan.")
                lines.append(f"To'lov {doc} hisobiga: ulushi {x['percent']:g}% = {pul(x['ulush'])} so'm"
                             + (f" ({davr} oyligi hali yozilmagan — o'shanda hisobga olinsin)." if davr else "."))
            elif davr:
                lines.append(f"Oylik davri {davr} — hali yozilmagan, ulush ({x['percent']:g}% = {pul(x['ulush'])} so'm) "
                             "shu davr oyligida hisoblanadi.")
            elif x["doctor_id"]:
                lines.append(f"Ulush {x['percent']:g}% = {pul(x['ulush'])} so'm (oddiy oylikda hisoblanadi).")
            self.add(x["tur"], x["id"], x["patient_id"], x["day"], x["amount"], self.card(x["tur"], p, *lines),
                     old=st == "old", shifokor_id=x["doctor_id"], shifokor=x["doctor"], ulush=x["ulush"],
                     davr=f"{x['davr_dan']}|{x['davr_gacha']}" if x["davr_dan"] else None, qoshimcha=x["qoshimcha"])

    # 7. akt va to'lov shifokori mos emas (akt shifokori — aktni yozgan: invoices.issuer)
    def unpaid_acts(self, pid: str, day: str) -> list[dict]:
        """Bemorning to'lanmagan aktlari (akt summasi − unga bog'langan to'lovlar > 0), to'lov kunigacha yozilganlari."""
        if not hasattr(self, "_paid"):
            self._paid = defaultdict(float)
            for p in self.pays:
                if p["invoice_id"]:
                    self._paid[p["invoice_id"]] += p["amount"] or 0
        return [i for i in self.invoices.values() if i["patient_id"] == pid and (i["day"] or "") <= day
                and (i["amount"] or 0) - self._paid.get(i["id"], 0) > 0.5]

    def _same_doc(self, p: dict, doc_id, doc_name) -> bool:
        if not doc_name and not doc_id:
            return True
        if p.get("doctor_id") and doc_id and str(p["doctor_id"]) == str(doc_id):
            return True
        return oylik.norm(p["doctor"]) == oylik.norm(doc_name) or oylik.same_person(p["doctor"], doc_name)

    def act_vs_payment(self, visits: dict) -> None:
        for p in self.pays:
            st = self.status(p["day"], p["made"])
            if not st or not p["amount"]:
                continue
            why, akt = None, None
            if p.get("doctor"):
                if p["invoice_id"] and p["invoice_id"] in self.invoices:
                    inv = self.invoices[p["invoice_id"]]
                    if inv.get("issuer") and not self._same_doc(p, inv["issuer_id"], inv["issuer"]):
                        akt = inv["issuer"]
                        why = f"To'lovni {p['doctor']} qabul qilgan, akt{(' №' + str(inv['serial_number'])) if inv['serial_number'] else ''} esa {inv['issuer']} nomida."
                elif not p["invoice_id"]:
                    acts = [i for i in self.unpaid_acts(p["patient_id"], p["day"]) if i.get("issuer")]
                    if acts and not any(self._same_doc(p, i["issuer_id"], i["issuer"]) for i in acts):
                        akt = ", ".join(sorted({i["issuer"] for i in acts}))
                        lst = "; ".join(f"{dmy(i['day'])} {pul(i['amount'])} ({i['issuer']})" for i in acts[:4])
                        why = (f"To'lov aktga bog'lanmagan. Bemorning to'lanmagan aktlari: {lst}. "
                               f"To'lovni esa {p['doctor']} qabul qilgan.")
            elif p["invoice_id"]:
                docs = self.act_docs().get(p["invoice_id"]) or {}
                seen = visits.get((p["patient_id"], p["day"]))
                if docs and seen and not set(seen) & set(docs):
                    why = (f"O'sha kuni bemorni {', '.join(seen.values())} qabul qilgan, akt esa "
                           f"{', '.join(docs.values())} nomida.")
            if why:
                self.add("tolov_shifokor", p["id"], p["patient_id"], p["day"], p["amount"],
                         self.card("tolov_shifokor", p, why, akt=akt), old=st == "old")

    # oylik noto'g'ri yozildi: «Shifokor oyligi» schyoti ≠ shu davrda ishlab topilgan ulush
    def salary(self) -> None:
        for x in oylik.salary_checks(self.conn, since=self.rng[0] if self.rng else self.tarix):
            if abs(x["farq"]) <= OYLIK_FARQ or x["dan"] >= oylik.AKT_BOSHI:   # 27.12 dan — Moliya bilan (moliya_salary)
                continue
            st = self.status(x["schyot_sanasi"], x["schyot_sanasi"])
            if self.rng and not (self.rng[0] <= x["schyot_sanasi"] <= self.rng[1]):
                continue
            if not st:
                continue
            davr = f"{dmy(x['dan'])[:5]}–{dmy(x['gacha'])}"
            txt = "\n".join([f"🚨 {TUR_UZ['oylik_xato']}", f"Shifokor: {x['doctor']} (kontragent «{x['kontragent']}»)",
                             f"Davr: {davr}, oylik yozilgan: {dmy(x['schyot_sanasi'])}",
                             f"Ishlab topgan: {pul(x['tushum'])} × {x['percent']:g}% = {pul(x['ulush'])} so'm "
                             f"({x['tolovlar']} ta to'lov, «Платёж принял» bo'yicha)",
                             f"Yozilgan (Cliniccards): {pul(x['schyot'])} so'm",
                             f"Farq: {pul(x['farq'])} so'm — " + ("kam yozilgan, shifokorga yana berish kerak."
                                                                if x["farq"] > 0 else "ko'p yozilgan.")])
            self.add("oylik_xato", f"{x['doctor_id']}|{x['dan']}|{x['gacha']}|{round(x['schyot'])}", None, x["schyot_sanasi"],
                     x["farq"], txt, old=st == "old", shifokor_id=x["doctor_id"], shifokor=x["doctor"], ulush=x["ulush"],
                     davr=f"{x['dan']}|{x['gacha']}")

    # fiks oylik: Cliniccards'da davri bilan yozilgan oylik ≠ barmoq izi bo'yicha hisob (faqat qo'shiladi, boshqasiga tegmaydi)
    def moliya_salary(self) -> None:
        """27.12.2026 dan: kontragentga yozilgan oylik Moliyadagi «berish kerak» summasiga (±1 000) to'g'ri kelmasa."""
        if self.db is None:
            return
        import oylik_davr
        try:
            h = oylik_davr.holat(self.db, self.conn, None)
        except Exception:
            return
        for k, o in h.items():
            for x in o["mos_emas"]:
                st = self.status(x["gacha"], x["gacha"])
                if not st:
                    continue
                farq = round(x["kerak"] - x["yozilgan"])
                txt = "\n".join([f"🚨 {TUR_UZ['oylik_xato']}", f"Kontragent: «{k}» ({'fiks' if o['turi'] == 'fiks' else 'foiz'})",
                                  f"Davr: {dmy(x['dan'])}–{dmy(x['gacha'])}",
                                  f"Moliya «berish kerak»: {pul(x['kerak'])} so'm",
                                  f"Yozilgan (Cliniccards): {pul(x['yozilgan'])} so'm",
                                  f"Farq: {pul(farq)} so'm — " + ("kam yozilgan." if farq > 0 else "ko'p yozilgan.")])
                self.add("oylik_xato", f"moliya|{k}|{x['dan']}|{x['gacha']}|{round(x['yozilgan'])}", None, x["gacha"],
                         farq, txt, old=st == "old", shifokor=k, ulush=x["kerak"], davr=f"{x['dan']}|{x['gacha']}")

    def fixed_salary(self) -> None:
        if self.db is None:
            return
        import barmoq
        boshi = (self.db.meta("davomat_boshi") or "9999")[:10]
        for u in self.db.q("SELECT * FROM qurilma_users WHERE oylik_turi='fiks' AND fiks_oylik>0 AND kontragent IS NOT NULL"):
            rows = _rows(self.conn, """SELECT period_from a, period_to b, max(date) d, sum(amount) s, group_concat(id) ids
                                       FROM spendings WHERE trim(supplier)=trim(?) AND period_from IS NOT NULL AND period_from<>''
                                       GROUP BY substr(period_from,1,10), substr(coalesce(period_to, period_from),1,10)""",
                         (u["kontragent"],))
            for r in rows:
                a, b = str(r["a"])[:10], str(r["b"] or r["a"])[:10]
                if a < boshi or a >= oylik.AKT_BOSHI:   # yozuvsiz davr / 27.12 dan — Moliya bilan (moliya_salary)
                    continue
                st = self.status(r["d"], r["d"])
                if not st:
                    continue
                h = barmoq.fixed_salary(self.db, u["serial"], u["user_id"], a, b)
                farq = round(h["jami"] - (r["s"] or 0))
                if abs(farq) <= OYLIK_FARQ:
                    continue
                kim = u["name"] or u["kontragent"]
                txt = "\n".join([f"🚨 {TUR_UZ['oylik_fiks']}", f"Xodim: {kim} (kontragent «{u['kontragent']}»)",
                                  f"Davr: {dmy(a)}–{dmy(b)}, oylik yozilgan: {dmy(r['d'])}",
                                  f"Barmoq izi bo'yicha: {h['kelgan']} kun × kunlik (oylik {pul(h['fiks'])}) = {pul(h['hisob'])}"
                                  + (f" (jarima {pul(h['shtraf'])} alohida, ayirilmaydi)" if h["shtraf"] else "") + f" → {pul(h['jami'])} so'm",
                                  f"Yozilgan (Cliniccards): {pul(r['s'])} so'm",
                                  f"Farq: {pul(farq)} so'm — " + ("kam yozilgan." if farq > 0 else "ko'p yozilgan.")])
                self.add("oylik_fiks", f"{u['serial']}|{u['user_id']}|{a}|{b}|{round(r['s'] or 0)}", None, str(r["d"])[:10],
                         farq, txt, old=st == "old", shifokor=kim, ulush=h["jami"], davr=f"{a}|{b}")

    # katta qarz: har dushanba bitta ro'yxat
    def debts(self, qarz_min: float, kun: int, week: str | None) -> None:
        from datetime import date as _d, timedelta as _t
        last: dict[str, str] = {}
        for p in self.pays:
            if p["amount"] and p["amount"] > 0 and p["day"] > last.get(p["patient_id"], ""):
                last[p["patient_id"]] = p["day"]
        edge = (_d.today() - _t(days=kun)).isoformat()
        rows = []
        for r in _rows(self.conn, "SELECT id, debt FROM patients WHERE debt > ? ORDER BY debt DESC", (qarz_min,)):
            if last.get(r["id"], "") <= edge:
                rows.append((r, last.get(r["id"])))
        if not rows:
            return
        lines = [f"🚨 {TUR_UZ['katta_qarz']}: {len(rows)} ta bemor (qarz {pul(qarz_min)} dan katta, {kun} kundan beri to'lov yo'q)",
                 f"Jami qarz: {pul(sum(r['debt'] for r, _ in rows))} so'm"]
        for n, (r, d) in enumerate(rows, 1):
            pt = self.patients.get(r["id"]) or {}
            lines.append(f"{n}. {self.who(r['id'])} — {pul(r['debt'])} so'm · oxirgi to'lov: {dmy(d) if d else 'yo‘q'}"
                         f" · kurator: {pt.get('curator') or '—'}")
        self.add("katta_qarz", week or "sinov", None, _d.today().isoformat(), sum(r["debt"] for r, _ in rows),
                 "\n".join(lines))

    def duplicates(self) -> None:
        """Takror xarajat: bir kunda bir kontragentga bir xil summa ikki va ko'p marta (kassa harakati)."""
        groups = defaultdict(list)
        for r in _rows(self.conn, """SELECT * FROM cash_flow WHERE type='SPENDING' AND substr(date,1,10) >= ?
                                     ORDER BY date, id""", (self.tarix,)):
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
            if not self.status(i["day"], i["day"]):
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
                     f"Ishlar: {names} — jami {pul(total)} so'm. Cliniccards'da tekshiring.",
                     old=self.status(day, day) == "old")


def debt_settings(db: DB | None) -> tuple[float, int]:
    """Katta qarz chegaralari (Sozlamalar → 5): qarz shundan katta va shuncha kundan beri to'lov yo'q."""
    def num(key, default):
        try:
            return float((db.meta(key) if db else None) or default)
        except ValueError:
            return float(default)
    return num("qarz_min", 1_000_000), int(num("qarz_kun", 30))


def debt_week(now_local=None) -> str | None:
    """Dushanba ertalab (09:00 dan, Toshkent vaqti) — shu hafta kaliti ('2026-W52'), aks holda None."""
    from datetime import datetime
    from db import TZ
    t = now_local or datetime.now(TZ)
    if t.weekday() != 0 or t.hour < int(os.environ.get("QARZ_SOAT", "9")):
        return None
    y, w, _ = t.isocalendar()
    return f"{y}-W{w:02d}"


def _run(f: Finder, first: bool | None, db: DB | None, week: str | None) -> None:
    if first is not None:          # sinxronizatsiyalarni solishtirish — faqat haqiqiy tekshiruvda
        f.work(first)
        f.acts(first)
        f.changed(first)
    f.late()
    visits = f.visits_by_day(min(f.cut, f.tarix, f.rng[0] if f.rng else "9999"))
    f.twice()
    f.salary()
    f.fixed_salary()
    f.moliya_salary()
    if week:
        f.debts(*debt_settings(db), week)
    f.rule_payee()
    f.duplicates()
    f.doctors(f.tarix, visits)


def check(db: DB, conn: sqlite3.Connection, now_local=None) -> list[dict]:
    """Bitta tekshiruv: yangi signallarni bazaga yozadi va Telegram'ga yuboriladiganlarini qaytaradi."""
    first = db.meta("datchik_boshi") is None
    if first:
        db.set_meta("datchik_boshi", now())
    f = Finder(db, conn)
    _run(f, first, db, debt_week(now_local))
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


def dry_run(conn: sqlite3.Connection, dan: str, gacha: str, db: DB | None = None) -> dict:
    """Sinov: dan–gacha (to'lov kuni) bo'yicha signallar qancha bo'lardi. Hech narsa yozmaydi, Telegram'ga yubormaydi.
    5-signal (o'chirilgan / o'zgartirilgan to'lov) va 6-signal (akt kamaydi) sinxronizatsiyalarni solishtiradi —
    tarix bo'yicha sinab bo'lmaydi. 8-signal (katta qarz) — bugungi holat."""
    f = Finder(None, conn, (dan, gacha))
    f.tarix = min(f.tarix, dan)
    _run(f, None, db, "sinov")
    counts = {k: 0 for k in TUR_UZ if k not in ("eski_sana", "kop_ozgarish", "ish_kamaydi")}
    for s in f.found:
        counts[s["tur"]] = counts.get(s["tur"], 0) + 1
    return {"dan": dan, "gacha": gacha, "counts": counts, "rows": f.found}


TG_MAX = 3800


def tg_text(text: str) -> str:
    """Telegram xabari 4096 belgidan oshmasin: uzun ro'yxat qisqartiriladi (to'liqi dasturda)."""
    if len(text) <= TG_MAX:
        return text
    lines, out = text.split("\n"), []
    for i, line in enumerate(lines):
        if sum(len(x) + 1 for x in out) + len(line) > TG_MAX - 80:
            out.append(f"… yana {len(lines) - i} qator — to'liq ro'yxat dasturda: Signallar.")
            break
        out.append(line)
    return "\n".join(out)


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
            n = bot.to_supers(tg_text(s["xabar"]))
            db.run("UPDATE signallar SET yuborildi=? WHERE id=?", (n, s["id"]))
    return len(new)
