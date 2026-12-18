"""Cliniccards → lokal SQLite nusxa («ko'zgu»): MCP server shu fayldan FAQAT O'QIYDI.

Cliniccards'ning o'z bazasiga to'g'ridan-to'g'ri ulanib bo'lmaydi — faqat API bor. Shuning uchun
ma'lumot API'dan (faqat GET so'rovlar) olinib, alohida faylga yoziladi:

    python -m mcp_server.mirror            # to'liq yangilash (hammasi qaytadan, fayl almashtiriladi)
    python -m mcp_server.mirror --tez      # tez yangilash: bemorlar + oxirgi/keyingi 60 kun
    python -m mcp_server.mirror --avto     # taymer: sutkada bir marta to'liq, qolgan paytda tez

Yozuvchi (shu skript) — `hisobot` foydalanuvchisi; MCP server esa boshqa foydalanuvchi bo'lib, faylni
faqat o'qiy oladi (fayl huquqi 640, SQLite `mode=ro`, `query_only`, authorizer).
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from client import CliniccardsClient, CliniccardsError, RateLimiter  # noqa: E402

SCHEMA = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE patients (            -- bemorlar
    id TEXT PRIMARY KEY, card TEXT, lastname TEXT, firstname TEXT, full_name TEXT,
    phone TEXT, phone2 TEXT, birthday TEXT, gender TEXT, address TEXT, email TEXT,
    note TEXT, important_note TEXT, source TEXT, discount REAL,
    curator_id TEXT, curator TEXT, date_created TEXT,
    balance_issued REAL, balance_paid REAL, debt REAL,   -- debt > 0 qarz, < 0 avans
    first_visit TEXT, last_visit TEXT, next_visit TEXT, statuses TEXT, subclinic TEXT
);
CREATE TABLE staff (id TEXT PRIMARY KEY, full_name TEXT, role TEXT, phone TEXT, date_added TEXT);
CREATE TABLE cabinets (id TEXT PRIMARY KEY, name TEXT);
CREATE TABLE cash_desks (id TEXT PRIMARY KEY, name TEXT, type TEXT, currency TEXT, status TEXT);
CREATE TABLE patient_statuses (id TEXT PRIMARY KEY, name TEXT);
CREATE TABLE visits (              -- qabullar (jadval)
    id TEXT PRIMARY KEY, patient_id TEXT, doctor_id TEXT, doctor TEXT, cabinet_id TEXT, cabinet TEXT,
    status TEXT, start TEXT, end TEXT, note TEXT, created_by TEXT, date_created TEXT,
    services TEXT, services_total REAL
);
CREATE TABLE plan_items (          -- davolash rejasi qatorlari; status DONE/INVOICED — bajarilgan ish
    id TEXT PRIMARY KEY, patient_id TEXT, plan_id TEXT, name TEXT, price_group TEXT,
    tooth INTEGER, zone TEXT, amount REAL, price REAL, discount REAL, price_with_discount REAL, paid REAL,
    status TEXT, done_by_doctor_id TEXT, done_by TEXT, marked_done_date TEXT, date_created TEXT,
    invoice_id TEXT
);
CREATE TABLE payments (            -- kassaga tushgan to'lovlar
    id TEXT PRIMARY KEY, patient_id TEXT, date TEXT, amount REAL, type TEXT,
    cash_desk_id TEXT, cash_desk TEXT, currency TEXT, created_by TEXT, note TEXT, invoice_id TEXT
);
CREATE TABLE prices (              -- narx ro'yxati
    id TEXT PRIMARY KEY, group_id TEXT, group_name TEXT, name TEXT, code TEXT, price REAL
);
CREATE INDEX ix_visits_start ON visits(start);
CREATE INDEX ix_visits_patient ON visits(patient_id);
CREATE INDEX ix_items_patient ON plan_items(patient_id);
CREATE INDEX ix_items_done ON plan_items(marked_done_date);
CREATE INDEX ix_pay_date ON payments(date);
CREATE INDEX ix_pay_patient ON payments(patient_id);
"""

PLAN_STATUSES = ("NEW", "DONE", "INVOICED")


def _num(v) -> float:
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def _s(v) -> str:
    import html
    return html.unescape(str(v)).strip() if v not in (None, "") else ""


def _id(v) -> str | None:
    return str(v) if v not in (None, "", 0, "0") else None


def name_of(row: dict) -> str:
    return " ".join(x for x in (_s(row.get("lastname")), _s(row.get("firstname"))) if x)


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
    return (str(p.get("patient_id")), _s(p.get("code")), _s(p.get("lastname")), _s(p.get("firstname")), name_of(p),
            _s(p.get("phone")), _s(p.get("phone2")), _s(p.get("birthday")), _s(p.get("gender")), _s(p.get("address")),
            _s(p.get("email")), _s(p.get("note")), _s(p.get("important_note")), _s(p.get("source")), _num(p.get("discount")),
            _id(p.get("curator_id")), _s(p.get("curator")), _s(p.get("date_created")),
            issued, paid, round(issued - paid, 2),
            _s(p.get("first_visit_date")), _s(p.get("last_visit_date")), _s(p.get("next_visit_date")),
            json.dumps(p.get("statuses") or []), _s((p.get("subclinic") or {}).get("name") if isinstance(p.get("subclinic"), dict) else ""))


def visit_row(v: dict):
    items = v.get("price_items") or []
    return (str(v.get("visit_id")), _id(v.get("patient_id")), _id(v.get("doctor_id")), _s(v.get("doctor")),
            _id(v.get("cabinet_id")), _s(v.get("cabinet")), _s(v.get("status")), _s(v.get("visit_start")),
            _s(v.get("visit_end")), _s(v.get("note")), _s(v.get("created_by")), _s(v.get("date_created")),
            ", ".join(_s(i.get("price_item_name")) for i in items), sum(_num(i.get("price")) for i in items))


def item_row(i: dict):
    return (str(i.get("plan_item_id")), _id(i.get("patient_id")), _id(i.get("plan_id")), _s(i.get("name")),
            _s(i.get("price_group_name")), i.get("tooth"), _s(i.get("zone")), _num(i.get("amount")), _num(i.get("price")),
            _num(i.get("discount")), _num(i.get("price_with_discount")), _num(i.get("paid")), _s(i.get("status")),
            _id(i.get("done_by_doctor_id")), _s(i.get("done_by")), _s(i.get("marked_done_date")),
            _s(i.get("date_created")), _id(i.get("invoice_id")))


def payment_row(p: dict):
    desk = p.get("cash_desk") if isinstance(p.get("cash_desk"), dict) else {}
    key = p.get("payment_id") or f"{p.get('patient_id')}|{p.get('date')}|{p.get('amount')}"
    return (str(key), _id(p.get("patient_id")), _s(p.get("date")), _num(p.get("amount")), _s(p.get("type")),
            _id(p.get("cash_desk_id") or desk.get("id")), _s(desk.get("name")), _s(desk.get("currency")),
            _s(p.get("created_by")), _s(p.get("note")), _id(p.get("invoice_id")))


def _insert(conn, table: str, rows):
    rows = list(rows)
    if rows:
        marks = ",".join("?" * len(rows[0]))
        conn.executemany(f"INSERT OR REPLACE INTO {table} VALUES ({marks})", rows)
    return len(rows)


# --- yuklab olish ------------------------------------------------------------
def fetch_patients(client, page: int = 500) -> list[dict]:
    out, offset = [], 0
    while True:
        chunk = client.get("/patients", {"limit": page, "offset": offset}) or []
        out.extend(chunk)
        if len(chunk) < page:
            return out
        offset += page


def fetch_reference(conn, client, log) -> None:
    _insert(conn, "staff", ((str(s.get("doctor_id")), name_of(s), _s(s.get("role")), _s(s.get("phone")),
                             _s(s.get("date_added"))) for s in client.get("/staff") or []))
    for path, table, fn in (
        ("/cabinets", "cabinets", lambda c: (str(c.get("cabinet_id")), _s(c.get("name")))),
        ("/cash-desks", "cash_desks", lambda c: (str(c.get("id")), _s(c.get("name")), _s(c.get("type")),
                                                 _s(c.get("currency")), _s(c.get("status")))),
        ("/patientStatuses", "patient_statuses", lambda c: (str(c.get("status_id")), _s(c.get("name")))),
        ("/prices", "prices", lambda c: (str(c.get("item_id")), _id(c.get("group_id")), _s(c.get("group_name")),
                                         _s(c.get("item_name")), _s(c.get("item_code")), _num(c.get("item_price")))),
    ):
        try:
            _insert(conn, table, (fn(x) for x in client.get(path) or []))
        except CliniccardsError as e:   # bitta ro'yxat kelmasa — qolgani ishlasin
            log(f"{path}: {e}")


def fetch_period(conn, client, start: date, end: date, log) -> dict:
    n = {"visits": 0, "plan_items": 0, "payments": 0}
    for a, b in ranges(start, end, 3):
        prm = {"from": a.isoformat(), "to": b.isoformat()}
        n["visits"] += _insert(conn, "visits", (visit_row(v) for v in client.get("/visits", prm) or []))
        n["payments"] += _insert(conn, "payments", (payment_row(p) for p in client.get("/payments", prm) or []))
        for st in PLAN_STATUSES:
            try:
                n["plan_items"] += _insert(conn, "plan_items", (item_row(i) for i in client.get(f"/planItems/{st}", prm) or []))
            except CliniccardsError as e:
                log(f"planItems/{st} {a}: {e}")
    return n


def open_db(path: Path, fresh: bool) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    if fresh:
        conn.executescript(SCHEMA)
    return conn


def full_sync(client, out: Path, start: date, log=print) -> dict:
    """Hammasini yangi faylga yozadi va tayyor bo'lgach eski fayl o'rniga qo'yadi (o'quvchilar to'xtamaydi)."""
    tmp = out.with_suffix(".yangi")
    tmp.unlink(missing_ok=True)
    conn = open_db(tmp, fresh=True)
    t0 = time.time()
    fetch_reference(conn, client, log)
    np = _insert(conn, "patients", (patient_row(p) for p in fetch_patients(client)))
    n = fetch_period(conn, client, start, date.today() + timedelta(days=120), log)
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M")
    conn.executemany("INSERT OR REPLACE INTO meta VALUES (?,?)",
                     [("synced_at", stamp), ("full_synced_at", stamp), ("start", start.isoformat())])
    conn.commit()
    conn.close()
    os.chmod(tmp, 0o640)
    tmp.replace(out)
    res = {"patients": np, **n, "seconds": round(time.time() - t0)}
    log(f"to'liq yangilandi: {res}")
    return res


def quick_sync(client, out: Path, days: int = 60, log=print) -> dict:
    """Bemorlar (balans) va oxirgi/keyingi `days` kun: qabullar, to'lovlar, ishlar.
    Nusxa ustida ishlab, tayyor bo'lgach almashtiradi — o'quvchi hech qachon yarim yozilgan faylni ko'rmaydi."""
    if not out.exists():
        raise SystemExit("Avval to'liq yangilash kerak: python -m mcp_server.mirror")
    tmp = out.with_suffix(".yangi")
    tmp.unlink(missing_ok=True)
    src = sqlite3.connect(f"file:{out}?mode=ro", uri=True)
    conn = sqlite3.connect(tmp)
    src.backup(conn)
    src.close()
    today = date.today()
    a, b = today - timedelta(days=days), today + timedelta(days=days)
    with conn:
        fetch_reference(conn, client, log)
        np = _insert(conn, "patients", (patient_row(p) for p in fetch_patients(client)))
        # oynadagi qabullar o'chirilgan/ko'chirilgan bo'lishi mumkin — oyna qaytadan yoziladi
        conn.execute("DELETE FROM visits WHERE substr(start,1,10) BETWEEN ? AND ?", (a.isoformat(), b.isoformat()))
        conn.execute("DELETE FROM payments WHERE substr(date,1,10) BETWEEN ? AND ?", (a.isoformat(), today.isoformat()))
        n = fetch_period(conn, client, a, b, log)
        conn.execute("INSERT OR REPLACE INTO meta VALUES ('synced_at', ?)", (datetime.now().strftime("%Y-%m-%d %H:%M"),))
    conn.close()
    os.chmod(tmp, 0o640)
    tmp.replace(out)
    res = {"patients": np, **n}
    log(f"tez yangilandi: {res}")
    return res


def needs_full(out: Path, hours: float = 20) -> bool:
    """To'liq yangilash kerakmi: fayl yo'q yoki oxirgi to'liq yangilash `hours` soatdan eski."""
    if not out.exists():
        return True
    try:
        conn = sqlite3.connect(f"file:{out}?mode=ro", uri=True)
        row = conn.execute("SELECT value FROM meta WHERE key='full_synced_at'").fetchone()
        conn.close()
        return not row or datetime.now() - datetime.strptime(row[0], "%Y-%m-%d %H:%M") > timedelta(hours=hours)
    except (sqlite3.Error, ValueError):
        return True


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description="Cliniccards ma'lumotini MCP uchun lokal faylga ko'chirish")
    ap.add_argument("--tez", action="store_true", help="faqat bemorlar va oxirgi/keyingi 60 kun")
    ap.add_argument("--avto", action="store_true", help="sutkada bir marta to'liq, qolgan paytda tez (taymer uchun)")
    args = ap.parse_args(argv)
    token = os.environ.get("CLINICCARDS_TOKEN", "").strip()
    if not token:
        raise SystemExit("CLINICCARDS_TOKEN yo'q")
    out = Path(os.environ.get("MCP_BAZA", "/var/lib/bident_mcp/mirror.db"))
    out.parent.mkdir(parents=True, exist_ok=True)
    start = date.fromisoformat(os.environ.get("MCP_BOSHLANISH") or os.environ.get("BOSHLANISH_SANA") or "2024-01-01")
    # Asosiy dastur ham shu API'dan foydalanadi (daqiqasiga 60 limit) — bu skript sekinroq ishlaydi
    client = CliniccardsClient(token, limiter=RateLimiter(int(os.environ.get("MCP_API_LIMIT", "20")), 60))
    if (args.tez and out.exists()) or (args.avto and not needs_full(out)):
        quick_sync(client, out)
    else:
        full_sync(client, out, start)


if __name__ == "__main__":
    main()
