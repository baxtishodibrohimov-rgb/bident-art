"""Cliniccards → lokal SQLite nusxa («ko'zgu»): MCP server shu fayldan FAQAT O'QIYDI.

Cliniccards'ning o'z bazasiga to'g'ridan-to'g'ri ulanib bo'lmaydi — faqat API bor. Shuning uchun
API beradigan hamma ma'lumot (faqat GET so'rovlar) olinib, alohida faylga yoziladi:

    python -m mcp_server.mirror            # to'liq yangilash (hammasi qaytadan, fayl almashtiriladi)
    python -m mcp_server.mirror --tez      # tez yangilash: ro'yxatlar + oxirgi/keyingi 60 kun
    python -m mcp_server.mirror --avto     # taymer: sutkada bir marta to'liq, qolgan paytda tez

Yozuvchi (shu skript) — `hisobot` foydalanuvchisi; MCP server esa boshqa foydalanuvchi bo'lib, faylni
faqat o'qiy oladi (fayl huquqi 640, SQLite `mode=ro`, `query_only`, authorizer).

Ikkala rejimda ham ish nusxa fayl ustida bajariladi va tayyor bo'lgach asl fayl o'rniga qo'yiladi:
o'quvchi hech qachon yarim yozilgan faylni ko'rmaydi. Biror API usuli xato bersa, qolganlari baribir
yoziladi, xato esa `meta.xatolar` ga tushadi; tez rejimda o'sha jadvalning eski qatorlari saqlanib qoladi.
"""
from __future__ import annotations

import argparse
import hashlib
import html
import json
import os
import re
import sqlite3
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from client import CliniccardsClient, CliniccardsError, RateLimiter  # noqa: E402
import sana  # noqa: E402

SCHEMA = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT);   -- klinika profili, jadval va onlayn yozilish sozlamalari (JSON)
CREATE TABLE patients (            -- bemorlar (arxivdagilar API'da yo'q)
    id TEXT PRIMARY KEY, card TEXT, lastname TEXT, firstname TEXT, full_name TEXT,
    phone TEXT, phone2 TEXT, birthday TEXT, gender TEXT, address TEXT, email TEXT,
    note TEXT, important_note TEXT, source TEXT, recommended_by TEXT, recommended_by_id TEXT, discount REAL,
    curator_id TEXT, curator TEXT,     -- kurator (davolovchi shifokor) — shifokor daromadi shu bo'yicha
    date_created TEXT, preferred_contact TEXT, payer TEXT,
    balance_issued REAL, balance_paid REAL, debt REAL,   -- debt > 0 qarz, < 0 avans
    first_visit TEXT, last_visit TEXT, next_visit TEXT, statuses TEXT, subclinic TEXT,
    main_plan_id TEXT, plans TEXT, family_number TEXT, insurance TEXT
);
CREATE TABLE staff (id TEXT PRIMARY KEY, full_name TEXT, role TEXT, phone TEXT, date_added TEXT, color TEXT);
CREATE TABLE doctor_percents (doctor_id TEXT PRIMARY KEY, percent REAL);  -- hisobot dasturidagi «Sozlamalar»
CREATE TABLE cabinets (id TEXT PRIMARY KEY, name TEXT, color TEXT);
CREATE TABLE cash_desks (id TEXT PRIMARY KEY, name TEXT, company TEXT, type TEXT, currency TEXT, status TEXT);
CREATE TABLE patient_statuses (id TEXT PRIMARY KEY, name TEXT, color TEXT, order_index INTEGER);
CREATE TABLE subclinics (id TEXT PRIMARY KEY, name TEXT, address TEXT, status TEXT, date_created TEXT);
CREATE TABLE insurance_companies (id TEXT PRIMARY KEY, name TEXT, full_name TEXT, status TEXT, contact_person TEXT,
    discount TEXT, discount_percent REAL, note TEXT, date_created TEXT);
CREATE TABLE prices (              -- narx ro'yxati
    id TEXT PRIMARY KEY, group_id TEXT, group_name TEXT, name TEXT, code TEXT, price REAL
);
CREATE TABLE booking_items (specialist_id TEXT, specialist TEXT, price_item_id TEXT, name TEXT, minutes INTEGER);
CREATE TABLE visits (              -- qabullar (jadval)
    id TEXT PRIMARY KEY, patient_id TEXT, doctor_id TEXT, doctor TEXT, cabinet_id TEXT, cabinet TEXT,
    status TEXT, start TEXT, end TEXT, note TEXT, created_by TEXT, date_created TEXT,
    services TEXT, services_total REAL, edited_by TEXT, date_edited TEXT
);
CREATE TABLE schedule_shifts (id TEXT PRIMARY KEY, cabinet_id TEXT, cabinet TEXT, doctor_id TEXT, doctor TEXT,
    start TEXT, end TEXT);         -- shifokorlarning ish smenalari
CREATE TABLE schedule_spaces (id TEXT PRIMARY KEY, cabinet_id TEXT, cabinet TEXT, type TEXT, note TEXT,
    created_by TEXT, start TEXT, end TEXT);   -- jadvalda band qilingan vaqtlar
CREATE TABLE plans (               -- davolash rejalari
    id TEXT PRIMARY KEY, patient_id TEXT, name TEXT, doctor_id TEXT, date_created TEXT, date_edited TEXT,
    total REAL, total_done REAL, discount REAL, total_with_discount REAL, total_done_with_discount REAL, stages TEXT
);
CREATE TABLE plan_items (          -- davolash rejasi qatorlari; status DONE/INVOICED — bajarilgan ish
    id TEXT PRIMARY KEY, patient_id TEXT, plan_id TEXT, name TEXT, price_group TEXT,
    tooth INTEGER, zone TEXT, amount REAL, price REAL, discount REAL, price_with_discount REAL, paid REAL,
    status TEXT, done_by_doctor_id TEXT, done_by TEXT, marked_done_date TEXT, date_created TEXT,
    invoice_id TEXT, stage_id TEXT, zone_type TEXT, price_id TEXT, price_group_id TEXT, date_invoiced TEXT,
    purpose TEXT, diagnosis TEXT, invoice_comment TEXT, assistant_ids TEXT, payments TEXT, subclinic_id TEXT
);
CREATE TABLE stages (              -- davolash tarixi: bosqichlar va izohlar (matn)
    id TEXT PRIMARY KEY, patient_id TEXT, date TEXT, name TEXT, text TEXT, created_by TEXT, created_by_id TEXT
);
CREATE TABLE stage_comments (stage_id TEXT, patient_id TEXT, date TEXT, text TEXT, created_by TEXT, created_by_id TEXT);
CREATE TABLE invoices (            -- bajarilgan ish aktlari
    id TEXT PRIMARY KEY, patient_id TEXT, date TEXT, amount REAL, type TEXT, note TEXT,
    issuer_id TEXT, issuer TEXT, performers TEXT, assistants TEXT, purpose TEXT, serial_number TEXT,
    subclinic TEXT, stock_invoice_id TEXT
);
CREATE TABLE invoice_items (invoice_id TEXT, plan_item_id TEXT, name TEXT, price REAL, quantity REAL,
    discount REAL, discount_type TEXT, tooth INTEGER, zone TEXT, code TEXT);
CREATE TABLE payments (            -- bemorlardan kassaga tushgan to'lovlar
    id TEXT PRIMARY KEY, patient_id TEXT, date TEXT, amount REAL, type TEXT,
    cash_desk_id TEXT, cash_desk TEXT, currency TEXT, created_by TEXT, note TEXT, invoice_id TEXT,
    date_created TEXT, insurance_company TEXT, subclinic_id TEXT,
    doctor_id TEXT, doctor TEXT       -- «Платёж принял»: to'lovni qabul qilgan shifokor (API: created_by → xodim id)
);
CREATE TABLE doctor_links (doctor_id TEXT, supplier TEXT);   -- shifokor ↔ oylik kontragenti (dastur Sozlamalaridan)
CREATE TABLE supplier_groups (supplier TEXT PRIMARY KEY, guruh TEXT);  -- kontragent guruhi (Sozlamalarda qo'lda berilgani)
CREATE TABLE receipts (            -- fiskal cheklar
    id TEXT PRIMARY KEY, invoice_id TEXT, patient_id TEXT, doctor_id TEXT, pay_method TEXT,
    cash_amount REAL, card_amount REAL, status TEXT, date_created TEXT, fiscal_code TEXT, items TEXT
);
CREATE TABLE deposits (            -- bemor depozitlari (avansi bor bemorlar bo'yicha, kechasi)
    id TEXT PRIMARY KEY, patient_id TEXT, doctor_id TEXT, cash_desk_id TEXT, currency TEXT, amount REAL,
    is_return INTEGER, date TEXT, comment TEXT
);
CREATE TABLE spendings (           -- klinika xarajatlari (schyotlar); amount — summa, paid — to'langani
    id TEXT PRIMARY KEY, date TEXT, amount REAL, paid REAL, payment_status TEXT,
    supplier_id TEXT, supplier TEXT,          -- kontragent
    member_id TEXT, member TEXT,              -- xodim (oylik/ulush to'lovi)
    category_id TEXT, category TEXT, subcategory_id TEXT, subcategory TEXT,
    period_from TEXT, period_to TEXT, note TEXT, created_by TEXT, subclinic TEXT
);
CREATE TABLE spending_payments (spending_id TEXT, amount REAL, cash_desk_id TEXT, cash_desk TEXT,
    cash_desk_type TEXT, payment_type TEXT);
CREATE TABLE cash_flow (           -- kassa harakati: barcha kirim-chiqimlar
    -- id: API id bermaydi — mazmun xeshi + shu mazmundagi tartib raqami (qayta yuklashda o'zgarmaydi)
    id TEXT PRIMARY KEY, date TEXT, type TEXT, amount REAL, acquiring REAL, currency TEXT,
    cash_desk_id TEXT, cash_desk TEXT, created_by TEXT, created_by_id TEXT, comment TEXT,
    category TEXT, subcategory TEXT, member_id TEXT, member TEXT, supplier TEXT, patient_id TEXT, patient TEXT
);
CREATE TABLE suppliers (id TEXT, name TEXT, source TEXT, PRIMARY KEY (source, id));  -- kontragentlar: xarajat va ombor ro'yxatlari alohida
CREATE TABLE stock_products (      -- ombor mahsulotlari
    id TEXT PRIMARY KEY, name TEXT, category TEXT, brand TEXT, code TEXT, barcode TEXT,
    measure TEXT, dimension TEXT, dimension_value REAL, date_created TEXT, photo TEXT
);
CREATE TABLE stock_invoices (      -- ombor nakladnoylari; sign: +1 kirim, -1 chiqim (spisaniye), 0 ko'chirish
    id TEXT PRIMARY KEY, number TEXT, type TEXT, sign INTEGER, date TEXT, room TEXT, from_room TEXT,
    user TEXT, supplier_id TEXT, supplier TEXT, total REAL, comments TEXT, date_created TEXT
);
CREATE TABLE stock_invoice_items (invoice_id TEXT, product_id TEXT, count REAL, price REAL, total REAL,
    measure TEXT, dimension TEXT);
CREATE TABLE reminders (id TEXT PRIMARY KEY, patient_id TEXT, date TEXT, date_created TEXT, creator TEXT,
    executors TEXT, note TEXT, priority INTEGER, status TEXT);
CREATE TABLE waitings (id TEXT PRIMARY KEY, patient_id TEXT, patient TEXT, doctor_id TEXT, doctor TEXT,
    status TEXT, created_by TEXT, date_created TEXT, note TEXT);   -- kutish ro'yxati
CREATE INDEX ix_visits_start ON visits(start);
CREATE INDEX ix_visits_patient ON visits(patient_id);
CREATE INDEX ix_items_patient ON plan_items(patient_id);
CREATE INDEX ix_items_done ON plan_items(marked_done_date);
CREATE INDEX ix_pay_date ON payments(date);
CREATE INDEX ix_pay_patient ON payments(patient_id);
CREATE INDEX ix_patients_curator ON patients(curator_id);
CREATE INDEX ix_spend_date ON spendings(date);
CREATE INDEX ix_spend_pay ON spending_payments(spending_id);
CREATE INDEX ix_cf_date ON cash_flow(date);
CREATE INDEX ix_inv_patient ON invoices(patient_id);
CREATE INDEX ix_invitems ON invoice_items(invoice_id);
CREATE INDEX ix_stages_patient ON stages(patient_id);
CREATE INDEX ix_stagec ON stage_comments(stage_id);
CREATE INDEX ix_stock_date ON stock_invoices(date);
CREATE INDEX ix_stock_items ON stock_invoice_items(invoice_id);
CREATE INDEX ix_stock_prod ON stock_invoice_items(product_id);
"""

SCHEMA_VERSION = "3"   # o'zgarsa — keyingi yangilash avtomatik to'liq (hammasi qaytadan) bo'ladi
PLAN_STATUSES = ("NEW", "DONE", "INVOICED")
OUT_HINTS = ("OUT", "WRITE", "SPIS", "RETURN", "EXPENSE", "CONSUM", "USE")
CHILDREN = {"invoices": ("invoice_items", "invoice_id"), "spendings": ("spending_payments", "spending_id"),
            "stock_invoices": ("stock_invoice_items", "invoice_id")}


def _num(v) -> float:
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def _s(v) -> str:
    return html.unescape(str(v)).strip() if v not in (None, "") else ""


def _id(v) -> str | None:
    return str(v) if v not in (None, "", 0, "0") else None


def _j(v) -> str | None:
    return json.dumps(v, ensure_ascii=False) if v not in (None, "", [], {}) else None


def name_of(row: dict) -> str:
    return " ".join(x for x in (_s(row.get("lastname")), _s(row.get("firstname"))) if x)


def _name(v) -> str:
    """{'id':..,'name':..} / {'lastname':..} yoki matn → nom."""
    if isinstance(v, dict):
        v = v.get("name") or name_of(v)
    return " ".join(_s(v).split())


def _ref_id(v) -> str | None:
    return _id(v.get("id") or v.get("doctor_id")) if isinstance(v, dict) else None


def plain(text) -> str:
    """HTML izohdan oddiy matn."""
    t = re.sub(r"(?i)<br\s*/?>|</p>|</li>", "\n", str(text or ""))
    t = html.unescape(re.sub(r"<[^>]+>", "", t))
    return "\n".join(x.strip() for x in t.splitlines() if x.strip())


def day(value) -> str:
    """'2025-01-21 …' yoki '21.01.2025' → '2025-01-21'. Davrli javoblar fetch_period da oldindan
    sana.normalize bilan (so'ralgan davr va klinika tartibi bo'yicha) ISO ga o'giriladi."""
    return sana.parse_day(value) or str(value or "").strip()[:10]


def invoice_sign(t) -> int:
    t = str(t or "").upper()
    if t in ("INCOME", "IN", "ARRIVAL", "RECEIPT"):
        return 1
    if t in ("MOVE", "MOVEMENT", "TRANSFER"):
        return 0
    return -1 if any(h in t for h in OUT_HINTS) else 0


def ranges(start: date, end: date, months: int):
    a = start
    while a <= end:
        m = a.month - 1 + months
        b = date(a.year + m // 12, m % 12 + 1, 1) - timedelta(days=1)
        yield a, min(b, end)
        a = b + timedelta(days=1)


# --- qatorlarni tayyorlash -------------------------------------------------
def patient_row(p: dict):
    issued, paid = _num(p.get("balance_issued")), _num(p.get("balance_paid"))
    rec = p.get("patient_recommendation") if isinstance(p.get("patient_recommendation"), dict) else {}
    fam = p.get("family") if isinstance(p.get("family"), dict) else {}
    sub = p.get("subclinic") if isinstance(p.get("subclinic"), dict) else {}
    return (str(p.get("patient_id")), _s(p.get("code")), _s(p.get("lastname")), _s(p.get("firstname")), name_of(p),
            _s(p.get("phone")), _s(p.get("phone2")), _s(p.get("birthday")), _s(p.get("gender")), _s(p.get("address")),
            _s(p.get("email")), _s(p.get("note")), _s(p.get("important_note")), _s(p.get("source")),
            name_of(rec), _id(rec.get("patient_id")), _num(p.get("discount")),
            _id(p.get("curator_id")), _s(p.get("curator")), _s(p.get("date_created")),
            _s(p.get("preferred_contact")), _s(p.get("payer")),
            issued, paid, round(issued - paid, 2),
            _s(p.get("first_visit_date")), _s(p.get("last_visit_date")), _s(p.get("next_visit_date")),
            json.dumps(p.get("statuses") or []), _s(sub.get("name")),
            _id(p.get("main_plans_id")), json.dumps(p.get("plans") or []), _s(fam.get("family_number")),
            _j(p.get("insurance_policies")))


def visit_row(v: dict):
    items = v.get("price_items") or []
    return (str(v.get("visit_id")), _id(v.get("patient_id")), _id(v.get("doctor_id")), _s(v.get("doctor")),
            _id(v.get("cabinet_id")), _s(v.get("cabinet")), _s(v.get("status")), _s(v.get("visit_start")),
            _s(v.get("visit_end")), _s(v.get("note")), _s(v.get("created_by")), _s(v.get("date_created")),
            ", ".join(_s(i.get("price_item_name")) for i in items), sum(_num(i.get("price")) for i in items),
            _s(v.get("edited_by")), _s(v.get("date_edited")))


def item_row(i: dict):
    return (str(i.get("plan_item_id")), _id(i.get("patient_id")), _id(i.get("plan_id")), _s(i.get("name")),
            _s(i.get("price_group_name")), i.get("tooth"), _s(i.get("zone")), _num(i.get("amount")), _num(i.get("price")),
            _num(i.get("discount")), _num(i.get("price_with_discount")), _num(i.get("paid")), _s(i.get("status")),
            _id(i.get("done_by_doctor_id")), _s(i.get("done_by")), _s(i.get("marked_done_date")),
            _s(i.get("date_created")), _id(i.get("invoice_id")), _id(i.get("stage_id")), _s(i.get("zone_type")),
            _id(i.get("price_id")), _id(i.get("price_group_id")), _s(i.get("date_invoiced")), _s(i.get("purpose")),
            _s(i.get("purpose_diagnosis")), _s(i.get("invoice_comment")), _j(i.get("assistant_ids")),
            _j(i.get("payments")), _id(i.get("subclinics_id")))


def payment_row(p: dict):
    desk = p.get("cash_desk") if isinstance(p.get("cash_desk"), dict) else {}
    key = p.get("payment_id") or f"{p.get('patient_id')}|{p.get('date')}|{p.get('amount')}"
    return (str(key), _id(p.get("patient_id")), _s(p.get("date")), _num(p.get("amount")), _s(p.get("type")),
            _id(p.get("cash_desk_id") or desk.get("id")), _s(desk.get("name")), _s(desk.get("currency")),
            _s(p.get("created_by")), _s(p.get("note")), _id(p.get("invoice_id")),
            _s(p.get("date_created")), _name(p.get("insurance_company")), _id(p.get("subclinics_id")),
            _id(p.get("doctor_id")), _name(p.get("doctor")))


def plan_row(p: dict):
    return (str(p.get("plan_id")), None, _s(p.get("plan_name")), _id(p.get("doctor_id")), _s(p.get("date_created")),
            _s(p.get("date_edited")), _num(p.get("plan_total")), _num(p.get("plan_total_done")),
            _num(p.get("plan_discount")), _num(p.get("plan_total_with_discount")),
            _num(p.get("plan_total_done_with_discount")), _j(p.get("stages_list")))


def _people(lst) -> str | None:
    return (", ".join(name_of(x) for x in lst if isinstance(x, dict)) or None) if lst else None


def invoice_rows(v: dict):
    iid = str(v.get("id"))
    head = (iid, _id(v.get("patient_id")), _s(v.get("date_created")), _num(v.get("amount")), _s(v.get("invoice_type")),
            _s(v.get("invoice_note")), _id(v.get("issuer_id")), _s(v.get("issuer_name")),
            _people(v.get("performers")), _people(v.get("assistants")), _s(v.get("purpose")),
            _s(v.get("serial_number")), _s(v.get("subclinic_name")), _id(v.get("stock_invoice_id")))
    items = [(iid, _id(x.get("plan_item_id")), _s(x.get("plan_item_name")), _num(x.get("price")), _num(x.get("quantity")),
              _num(x.get("discount")), _s(x.get("discount_type")), x.get("tooth"), _s(x.get("zone")), _s(x.get("price_code")))
             for x in v.get("invoice_items") or []]
    return head, items


def receipt_row(r: dict):
    return (str(r.get("id")), _id(r.get("invoice_id")), _id(r.get("patient_id")), _id(r.get("doctor_id")),
            _s(r.get("pay_method")), _num(r.get("cash_amount")), _num(r.get("card_amount")), _s(r.get("status")),
            _s(r.get("date_created")), _s(r.get("fiscal_code")), _j(r.get("receipt_items")))


def spending_rows(sp: dict):
    sid = str(sp.get("id"))
    member = sp.get("member") or sp.get("clinic_member")
    mid = _ref_id(member) or _id(sp.get("member_id") or sp.get("clinic_member_id"))
    head = (sid, day(sp.get("date_issued")), _num(sp.get("amount")), _num(sp.get("paid")), _s(sp.get("payment_status")),
            _ref_id(sp.get("supplier")) or _id(sp.get("supplier_id")), _name(sp.get("supplier")),
            mid, _name(member), _ref_id(sp.get("spendings_category")), _name(sp.get("spendings_category")),
            _ref_id(sp.get("spendings_subcategory")), _name(sp.get("spendings_subcategory")),
            _s(sp.get("period_from")), _s(sp.get("period_to")), _s(sp.get("note")), _s(sp.get("created_by")),
            _name(sp.get("subclinic")))
    pays = [(sid, _num(x.get("amount")), _id(x.get("cash_desk_id")), _s(x.get("cash_desk_name")),
             _s(x.get("cash_desk_type")), _s(x.get("payment_type"))) for x in sp.get("payments") or []]
    return head, pays


def cash_flow_row(c: dict):
    return ("", day(c.get("date_issued") or c.get("date")), _s(c.get("type")), _num(c.get("amount")),
            _num(c.get("acquiring")), _s(c.get("currency")), _id(c.get("cash_desk_id")), _s(c.get("cash_desk_name")),
            _s(c.get("created_by")), _id(c.get("created_by_id")), _s(c.get("comment")),
            _name(c.get("spendings_category")), _name(c.get("spendings_subcategory")),
            _id(c.get("spendings_clinicmember_id")), _name(c.get("spendings_clinicmember")),
            _name(c.get("supplier")), _id(c.get("patient_id")), _name(c.get("patient")))


def stock_rows(v: dict):
    iid = str(v.get("invoice_id"))
    head = (iid, _s(v.get("invoice_number")), _s(v.get("type")), invoice_sign(v.get("type")), day(v.get("date")),
            _s(v.get("room_name")), _s(v.get("from_room_name")), _s(v.get("room_user_name")),
            _id(v.get("supplier_id")), _s(v.get("supplier_name")), _num(v.get("total_price")), _s(v.get("comments")),
            _s(v.get("date_create")))
    items = [(iid, _id(x.get("product_id")), _num(x.get("count")), _num(x.get("price")), _num(x.get("total_price")),
              _s(x.get("measure_name")), _s(x.get("dimension_name"))) for x in v.get("invoice_items") or []]
    return head, items


def reminder_row(r: dict):
    return (str(r.get("id")), _id(r.get("patient_id")), _s(r.get("date")), _s(r.get("date_created")),
            _s(r.get("creator_name")), ", ".join(map(str, r.get("executors") or [])), _s(r.get("note")),
            r.get("priority"), _s(r.get("status")))


def waiting_row(w: dict):
    return (str(w.get("waiting_id")), _id(w.get("patient_id")), _s(w.get("patient")), _id(w.get("doctor_id")),
            _s(w.get("doctor")), {"1": "NEW", "2": "SCHEDULED", "3": "CANCELLED"}.get(str(w.get("status")), _s(w.get("status"))),
            _s(w.get("created_by")), _s(w.get("date_created")), _s(w.get("note")))


def shift_row(s: dict):
    return (str(s.get("schedule_shift_id")), _id(s.get("schedule_cabinets_id")), _s(s.get("schedule_cabinet_name")),
            _id(s.get("doctor_id")), _s(s.get("doctor")), _s(s.get("shift_start")), _s(s.get("shift_end")))


def space_row(s: dict):
    return (str(s.get("schedule_space_id")), _id(s.get("schedule_cabinets_id")), _s(s.get("schedule_cabinet_name")),
            _s(s.get("type")), _s(s.get("note")), _s(s.get("created_by")), _s(s.get("space_start")), _s(s.get("space_end")))


def store_cash_flow(conn, rows):
    """Kassa harakati: API qatorga id bermaydi. Kalit = mazmun xeshi + shu mazmundagi nechanchi qator
    (bir kunda bir xil ikki to'lov bo'lsa — #0 va #1). Qayta yuklashda kalit o'zgarmaydi → takrorlanmaydi."""
    seen: dict[str, int] = {}
    out = []
    for r in rows:
        row = cash_flow_row(r)
        base = hashlib.sha1(json.dumps(row[1:], ensure_ascii=False).encode()).hexdigest()[:20]
        n = seen.get(base, 0)
        seen[base] = n + 1
        out.append((f"{base}#{n}", *row[1:]))
    return _insert(conn, "cash_flow", out)


def _insert(conn, table: str, rows):
    rows = list(rows)
    if rows:
        marks = ",".join("?" * len(rows[0]))
        conn.executemany(f"INSERT OR REPLACE INTO {table} VALUES ({marks})", rows)
    return len(rows)


def _store(table: str, fn):
    """Qatorlarni jadvalga yozadi; bola jadvali bo'lsa (akt qatorlari, to'lovlar, nakladnoy qatorlari) — u ham."""
    def store(conn, rows):
        if table not in CHILDREN:
            return _insert(conn, table, (fn(r) for r in rows))
        child, key = CHILDREN[table]
        heads, kids = [], []
        for r in rows:
            h, k = fn(r)
            heads.append(h)
            kids.extend(k)
        conn.executemany(f"DELETE FROM {child} WHERE {key}=?", [(h[0],) for h in heads])
        _insert(conn, child, kids)
        return _insert(conn, table, heads)
    return store


# Davrli manbalar: (nomi, API yo'li, jadval, sana ustuni — tez rejimda oyna shu bo'yicha almashtiriladi, saqlash)
PERIOD = [
    ("visits", "/visits", "visits", "start", _store("visits", visit_row)),
    ("payments", "/payments", "payments", "date", _store("payments", payment_row)),
    *[(f"planItems/{st}", f"/planItems/{st}", "plan_items", None, _store("plan_items", item_row)) for st in PLAN_STATUSES],
    ("plans", "/plans", "plans", None, _store("plans", plan_row)),
    ("invoices", "/invoices", "invoices", "date", _store("invoices", invoice_rows)),
    ("receipts", "/receipts", "receipts", "date_created", _store("receipts", receipt_row)),
    ("spendings", "/spendings/", "spendings", "date", _store("spendings", spending_rows)),
    ("cash-flow-operations", "/cash-flow-operations", "cash_flow", "date", store_cash_flow),
    ("stock-invoices", "/stock-invoices", "stock_invoices", "date", _store("stock_invoices", stock_rows)),
    ("reminders", "/reminders", "reminders", "date", _store("reminders", reminder_row)),
    ("waitings", "/waitings/", "waitings", "date_created", _store("waitings", waiting_row)),
    ("schedule-shifts", "/schedule-shifts", "schedule_shifts", "start", _store("schedule_shifts", shift_row)),
    ("schedule-spaces", "/schedule-spaces", "schedule_spaces", "start", _store("schedule_spaces", space_row)),
]

REFERENCE = [
    ("/staff", "staff", lambda s: (str(s.get("doctor_id")), name_of(s), _s(s.get("role")), _s(s.get("phone")),
                                   _s(s.get("date_added")), _s(s.get("color")))),
    ("/cabinets", "cabinets", lambda c: (str(c.get("cabinet_id")), _s(c.get("name")), _s(c.get("color")))),
    ("/cash-desks", "cash_desks", lambda c: (str(c.get("id")), _s(c.get("name")), _s(c.get("company_name")),
                                             _s(c.get("type")), _s(c.get("currency")), _s(c.get("status")))),
    ("/patientStatuses", "patient_statuses", lambda c: (str(c.get("status_id")), _s(c.get("name")), _s(c.get("color")),
                                                        int(_num(c.get("order_index"))))),
    ("/sub-clinics", "subclinics", lambda c: (str(c.get("id")), _s(c.get("name")), _s(c.get("address")),
                                              _s(c.get("status")), _s(c.get("date_created")))),
    ("/insurance-companies", "insurance_companies", lambda c: (
        str(c.get("id")), _s(c.get("company_name")), _s(c.get("full_name")), _s(c.get("status")),
        _s(c.get("contact_person")), _s(c.get("discount")), _num(c.get("discount_percent")), _s(c.get("annotation")),
        _s(c.get("date_created")))),
    ("/prices", "prices", lambda c: (str(c.get("item_id")), _id(c.get("group_id")), _s(c.get("group_name")),
                                     _s(c.get("item_name")), _s(c.get("item_code")), _num(c.get("item_price")))),
    ("/stock-products", "stock_products", lambda p: (
        str(p.get("product_id")), _s(p.get("product_name")), _s(p.get("category_name")), _s(p.get("brand_name")),
        _s(p.get("code")), _s(p.get("barcode")), _s(p.get("measure_name")), _s(p.get("dimension_name")),
        _num(p.get("dimensions_value")), _s(p.get("date_created")), _s(p.get("photo")))),
]
SETTINGS = ("/clinic-profile", "/schedule-settings", "/booking-settings")


class Errors:
    """API xatolari: yig'iladi va meta.xatolar ga yoziladi (baza_sxemasi ko'rsatadi)."""

    def __init__(self, log):
        self.log, self.items = log, []

    def __call__(self, where: str, e: Exception):
        self.items.append(f"{where}: {e}")
        self.log(f"XATO {where}: {e}")


# --- yuklab olish ------------------------------------------------------------
def fetch_patients(client, page: int = 500) -> list[dict]:
    out, offset = [], 0
    while True:
        chunk = client.get("/patients", {"limit": page, "offset": offset}) or []
        out.extend(chunk)
        if len(chunk) < page:
            return out
        offset += page


def fetch_reference(conn, client, err) -> None:
    """Ro'yxatlar to'liq keladi: muvaffaqiyatli kelsa, jadval to'liq almashtiriladi."""
    for path, table, fn in REFERENCE:
        try:
            rows = [fn(x) for x in client.get(path) or []]
        except CliniccardsError as e:   # bitta ro'yxat kelmasa — qolgani ishlasin
            err(path, e)
            continue
        conn.execute(f"DELETE FROM {table}")
        _insert(conn, table, rows)
    for path in SETTINGS:
        try:
            data = client.get(path)
        except CliniccardsError as e:
            err(path, e)
            continue
        if isinstance(data, dict):
            data.pop("logo", None)
        _insert(conn, "settings", [(path.strip("/"), _j(data))])
    try:
        rows = [(_id(s.get("specialist_id")), _s(s.get("specialist_name")), _id(i.get("price_item_id")),
                 _s(i.get("price_item_name")), i.get("execution_time"))
                for s in client.get("/booking-items") or [] for i in s.get("booking_items") or []]
        conn.execute("DELETE FROM booking_items")
        _insert(conn, "booking_items", rows)
    except CliniccardsError as e:
        err("/booking-items", e)


def fetch_patients_into(conn, client, err) -> int:
    try:
        rows = [patient_row(p) for p in fetch_patients(client)]
    except CliniccardsError as e:
        err("/patients", e)
        return 0
    conn.execute("DELETE FROM patients")
    return _insert(conn, "patients", rows)


def fetch_stages(conn, client, err, page: int = 100) -> int:
    """Davolash tarixi (bosqich va izohlar). API bemorlar bo'yicha sahifalaydi (limit — bemorlar soni),
    shuning uchun bemorlar soniga yetguncha so'raladi; hammasi kelgach jadval almashtiriladi."""
    total = conn.execute("SELECT COUNT(*) FROM patients").fetchone()[0]
    stages, comments, offset = [], [], 0
    try:
        while offset < max(total, 1):
            for s in client.get("/stages/", {"limit": page, "offset": offset}) or []:
                sid, pid = str(s.get("id")), _id(s.get("patient_id"))
                stages.append((sid, pid, _s(s.get("date")), _s(s.get("name")), plain(s.get("text")),
                               _s(s.get("created_by")), _id(s.get("created_by_id"))))
                comments.extend((sid, pid, _s(c.get("date")), plain(c.get("text")), _s(c.get("created_by")),
                                 _id(c.get("created_by_id"))) for c in s.get("comments") or [])
            offset += page
    except CliniccardsError as e:
        err("/stages/", e)
        return 0
    conn.execute("DELETE FROM stages")
    conn.execute("DELETE FROM stage_comments")
    _insert(conn, "stage_comments", comments)
    return _insert(conn, "stages", stages)


def fetch_period(conn, client, start: date, end: date, err, window: bool = False) -> dict:
    """Davrli manbalar. window=True (tez rejim): avval API'dan to'liq olinadi, keyin oynadagi eski qatorlar
    o'chirilib yangisi yoziladi (API xato bersa — eski qatorlar tegilmaydi)."""
    n = {}
    for name, path, table, datecol, store in PERIOD:
        parts = []
        try:
            for a, b in ranges(start, end, 3):
                parts.append((a, b, client.get(path, {"from": a.isoformat(), "to": b.isoformat()}) or []))
        except CliniccardsError as e:
            err(name, e)
            continue
        # «05.03.2026» — 5-mart (klinika tartibi butun javobdan aniqlanadi, so'ralgan davr ham hisobga olinadi)
        order = sana.detect_order(r.get(f) for _, _, part in parts for r in part if isinstance(r, dict)
                                  for f in sana.DATE_FIELDS)
        rows = []
        for a, b, part in parts:
            rows.extend(sana.normalize(part, a, b, order=order))
        if window and datecol:
            span = (start.isoformat(), end.isoformat())
            if table in CHILDREN:
                child, key = CHILDREN[table]
                conn.execute(f"DELETE FROM {child} WHERE {key} IN (SELECT id FROM {table} "
                             f"WHERE substr({datecol},1,10) BETWEEN ? AND ?)", span)
            conn.execute(f"DELETE FROM {table} WHERE substr({datecol},1,10) BETWEEN ? AND ?", span)
        n[name] = store(conn, rows)
    return n


def fetch_deposits(conn, client, err) -> int:
    """Depozitlar API'da faqat bemor bo'yicha — avansi bor bemorlar uchun olinadi (to'liq rejimda)."""
    total = 0
    for (pid,) in conn.execute("SELECT id FROM patients WHERE debt < 0").fetchall():
        try:
            rows = client.get(f"/deposits-list/{pid}") or []
        except CliniccardsError as e:
            err(f"/deposits-list/{pid}", e)
            continue
        conn.execute("DELETE FROM deposits WHERE patient_id=?", (pid,))
        total += _insert(conn, "deposits", ((str(d.get("id")), pid, _id(d.get("doctor_id")), _id(d.get("cash_desk_id")),
                                             _s(d.get("currency")), _num(d.get("amount")), 1 if d.get("return") else 0,
                                             _s(d.get("issue_date")), _s(d.get("comment"))) for d in rows))
    return total


def derive(conn) -> None:
    """API'da alohida ro'yxati yo'q narsalar: kontragentlar, rejaning bemori, shifokor foizlari."""
    conn.execute("DELETE FROM suppliers")
    conn.execute("""INSERT OR IGNORE INTO suppliers
        SELECT supplier_id, supplier, 'xarajat' FROM spendings WHERE supplier_id IS NOT NULL AND supplier<>''
        UNION ALL SELECT supplier_id, supplier, 'ombor' FROM stock_invoices WHERE supplier_id IS NOT NULL AND supplier<>''""")
    for pid, plans in conn.execute("SELECT id, plans FROM patients WHERE plans IS NOT NULL AND plans<>'[]'").fetchall():
        conn.executemany("UPDATE plans SET patient_id=? WHERE id=?", [(pid, str(x)) for x in json.loads(plans)])
    conn.execute("""UPDATE plans SET patient_id=(SELECT patient_id FROM plan_items i WHERE i.plan_id=plans.id LIMIT 1)
                    WHERE patient_id IS NULL""")
    # Shifokor foizlari — hisobot dasturining «Sozlamalar»idan (foizlar.json)
    path = Path(os.environ.get("FOIZLAR_FAYL") or "foizlar.json")
    try:
        data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    except (OSError, ValueError):
        data = {}
    # «Платёж принял»: API to'lovda shifokorni created_by (ism) bilan beradi → xodim id
    staff = {r[0]: r[1] for r in conn.execute("SELECT id, full_name FROM staff")}
    staff.update({r[0]: r[1] for r in conn.execute("SELECT DISTINCT doctor_id, doctor FROM visits WHERE doctor_id IS NOT NULL")
                  if r[0] not in staff})
    from mcp_server.oylik import match_staff
    for (who,) in conn.execute("SELECT DISTINCT created_by FROM payments WHERE coalesce(doctor,'')='' "
                               "AND coalesce(created_by,'')<>''").fetchall():
        conn.execute("UPDATE payments SET doctor=?, doctor_id=? WHERE created_by=? AND coalesce(doctor,'')=''",
                     (who, match_staff(who, staff), who))
    conn.execute("""UPDATE payments SET doctor_id=(SELECT id FROM staff WHERE staff.full_name=payments.doctor)
                    WHERE doctor_id IS NULL AND coalesce(doctor,'')<>''""")
    conn.execute("DELETE FROM doctor_links")
    links = data.get("oylik_kontragentlari") or {}
    _insert(conn, "doctor_links", [(str(d), str(n)) for d, names in links.items()
                                   for n in (names if isinstance(names, list) else [names])])
    conn.execute("CREATE TABLE IF NOT EXISTS supplier_groups (supplier TEXT PRIMARY KEY, guruh TEXT)")
    conn.execute("DELETE FROM supplier_groups")
    _insert(conn, "supplier_groups", [(str(k), str(v)) for k, v in (data.get("kontragent_guruhlari") or {}).items() if v])
    conn.execute("DELETE FROM doctor_percents")
    _insert(conn, "doctor_percents", [(str(k), float(v)) for k, v in (data.get("doctors") or {}).items()])
    default = float(data.get("default") or 0) or 25.0
    conn.execute("INSERT OR REPLACE INTO meta VALUES ('foiz_standart', ?)", (str(default),))


def _finish(conn, err: Errors, full: bool) -> None:
    derive(conn)
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M")
    meta = [("synced_at", stamp), ("xatolar", "\n".join(err.items[:50]))]
    if full:
        meta.append(("full_synced_at", stamp))
    conn.executemany("INSERT OR REPLACE INTO meta VALUES (?,?)", meta)


def _publish(tmp: Path, out: Path) -> None:
    os.chmod(tmp, 0o640)
    tmp.replace(out)


def full_sync(client, out: Path, start: date, log=print) -> dict:
    """Hammasini yangi faylga yozadi va tayyor bo'lgach eski fayl o'rniga qo'yadi (o'quvchilar to'xtamaydi)."""
    tmp = out.with_suffix(".yangi")
    tmp.unlink(missing_ok=True)
    conn = sqlite3.connect(tmp)
    conn.executescript(SCHEMA)
    err = Errors(log)
    t0 = time.time()
    with conn:
        fetch_reference(conn, client, err)
        np = fetch_patients_into(conn, client, err)
        n = fetch_period(conn, client, start, date.today() + timedelta(days=120), err)
        n["stages"] = fetch_stages(conn, client, err)
        n["deposits"] = fetch_deposits(conn, client, err)
        conn.execute("INSERT OR REPLACE INTO meta VALUES ('start', ?)", (start.isoformat(),))
        conn.execute("INSERT OR REPLACE INTO meta VALUES ('sxema', ?)", (SCHEMA_VERSION,))
        _finish(conn, err, full=True)
    conn.close()
    _publish(tmp, out)
    res = {"patients": np, **n, "xatolar": len(err.items), "seconds": round(time.time() - t0)}
    log(f"to'liq yangilandi: {res}")
    return res


def quick_sync(client, out: Path, days: int = 60, log=print) -> dict:
    """Ro'yxatlar, bemorlar (balans), davolash tarixi va oxirgi/keyingi `days` kunning davrli ma'lumoti.
    Nusxa ustida ishlab, tayyor bo'lgach almashtiradi."""
    if not out.exists():
        raise SystemExit("Avval to'liq yangilash kerak: python -m mcp_server.mirror")
    tmp = out.with_suffix(".yangi")
    tmp.unlink(missing_ok=True)
    src = sqlite3.connect(f"file:{out}?mode=ro", uri=True)
    conn = sqlite3.connect(tmp)
    src.backup(conn)
    src.close()
    err = Errors(log)
    today = date.today()
    a, b = today - timedelta(days=days), today + timedelta(days=days)
    with conn:
        fetch_reference(conn, client, err)
        np = fetch_patients_into(conn, client, err)
        n = fetch_period(conn, client, a, b, err, window=True)
        n["stages"] = fetch_stages(conn, client, err)
        _finish(conn, err, full=False)
    conn.close()
    _publish(tmp, out)
    res = {"patients": np, **n, "xatolar": len(err.items)}
    log(f"tez yangilandi: {res}")
    return res


def needs_full(out: Path, hours: float = 20) -> bool:
    """To'liq yangilash kerakmi: fayl yo'q, tuzilishi eski yoki oxirgi to'liq yangilash `hours` soatdan eski."""
    if not out.exists():
        return True
    try:
        conn = sqlite3.connect(f"file:{out}?mode=ro", uri=True)
        ver = conn.execute("SELECT value FROM meta WHERE key='sxema'").fetchone()
        row = conn.execute("SELECT value FROM meta WHERE key='full_synced_at'").fetchone()
        conn.close()
        return not ver or ver[0] != SCHEMA_VERSION or not row or \
            datetime.now() - datetime.strptime(row[0], "%Y-%m-%d %H:%M") > timedelta(hours=hours)
    except (sqlite3.Error, ValueError):
        return True


class Busy(RuntimeError):
    """Boshqa yangilash ishlab turibdi."""


def start_date() -> date:
    return date.fromisoformat(os.environ.get("MCP_BOSHLANISH") or "2026-01-01")


def run(client, out: Path, mode: str = "avto", wait: bool = True, log=print) -> dict:
    """Bitta yangilash: mode — 'avto' (sutkada bir marta to'liq), 'tez' yoki 'toliq'.
    Bir vaqtda faqat bittasi ishlaydi (taymer va dasturdagi tugma): wait=False bo'lsa band paytda Busy."""
    import fcntl
    out.parent.mkdir(parents=True, exist_ok=True)
    with open(out.with_suffix(".lock"), "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        except BlockingIOError:
            raise Busy("Yangilash hozir ishlab turibdi") from None
        quick = out.exists() and ((mode == "tez" and not needs_full(out, hours=10**6))
                                  or (mode == "avto" and not needs_full(out)))
        return quick_sync(client, out, log=log) if quick else full_sync(client, out, start_date(), log=log)


def make_client(token: str):
    # Asosiy dastur ham shu API'dan foydalanadi (daqiqasiga 60 limit) — bu skript sekinroq ishlaydi
    return CliniccardsClient(token, limiter=RateLimiter(int(os.environ.get("MCP_API_LIMIT", "20")), 60))


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description="Cliniccards ma'lumotini MCP uchun lokal faylga ko'chirish")
    ap.add_argument("--tez", action="store_true", help="ro'yxatlar va oxirgi/keyingi 60 kun")
    ap.add_argument("--avto", action="store_true", help="sutkada bir marta to'liq, qolgan paytda tez (taymer uchun)")
    args = ap.parse_args(argv)
    token = os.environ.get("CLINICCARDS_TOKEN", "").strip()
    if not token:
        raise SystemExit("CLINICCARDS_TOKEN yo'q")
    out = Path(os.environ.get("MCP_BAZA", "/var/lib/bident_mcp/mirror.db"))
    run(make_client(token), out, "tez" if args.tez else "avto" if args.avto else "toliq")


if __name__ == "__main__":
    main()
