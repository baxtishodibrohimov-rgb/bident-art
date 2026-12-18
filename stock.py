"""Sklad hisobi: Cliniccards'dan mahsulot va nakladnoylarni olish, qoldiq, kam qolganlar.

Tartib:
- Birinchi sinxronlashda Cliniccards'dagi BARCHA nakladnoylardan boshlang'ich qoldiq hisoblanadi
  (kirim +, chiqim/hisobdan chiqarish/qaytarish −, skladlar orasidagi ko'chirish hisobga olinmaydi).
- Keyingi sinxronlashlarda YANGI kirim (+) va spisaniye (−) nakladnoylari qo'shiladi:
  dasturdagi sklad Cliniccards'ning «datchigi» — qoldiqni o'zi kamaytirmaydi.
- Xodim botda «nima oldim» deb yozadi. Aytilgani Cliniccards'da spisat qilinmagan bo'lsa,
  `unwritten()` ogohlantiradi: «Cliniccards'da spisat qiling».
- «Skladni qaytadan boshlash» (reset): hamma qoldiq 0 qilinadi, mahsulotlar yashiriladi va
  faqat tanlangan sanadan keyingi KIRIM nakladnoylari hisoblanadi. Kirim kelgan mahsulot
  yana ko'rinadi; kirimi yo'q mahsulot ro'yxatda chiqmaydi.
"""
from __future__ import annotations

from datetime import date

from db import DB, new_token, now
from report import month_ranges

OUT_HINTS = ("OUT", "WRITE", "SPIS", "RETURN", "EXPENSE", "CONSUM", "USE")


def invoice_sign(inv: dict) -> int:
    """Nakladnoy turi: +1 kirim, −1 chiqim, 0 ko'chirish/noma'lum."""
    t = str(inv.get("type") or "").upper()
    if t in ("INCOME", "IN", "ARRIVAL", "RECEIPT"):
        return 1
    if t in ("MOVE", "MOVEMENT", "TRANSFER"):
        return 0
    if any(h in t for h in OUT_HINTS):
        return -1
    return 0


def _num(v) -> float:
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def fetch_invoices(client, start: date, end: date, chunk: int = 6) -> list[dict]:
    out, seen = [], set()
    for a, b in month_ranges(start, end, chunk):
        for inv in client.get("/stock-invoices", {"from": a.isoformat(), "to": b.isoformat()}) or []:
            key = str(inv.get("invoice_id"))
            if key not in seen:
                seen.add(key)
                out.append(inv)
    out.sort(key=lambda i: (str(i.get("date") or ""), str(i.get("invoice_id"))))
    return out


def ensure_supplier(db: DB, name: str, cc_id: str | None) -> int | None:
    name = (name or "").strip()
    if not name:
        return None
    row = None
    if cc_id and cc_id != "0":
        row = db.one("SELECT id FROM suppliers WHERE cc_supplier_id=?", (str(cc_id),))
    if row is None:
        row = db.one("SELECT id FROM suppliers WHERE lower(name)=lower(?)", (name,))
    if row:
        if cc_id and cc_id != "0":
            db.run("UPDATE suppliers SET cc_supplier_id=? WHERE id=? AND cc_supplier_id IS NULL", (str(cc_id), row["id"]))
        return row["id"]
    return db.run("INSERT INTO suppliers(name, cc_supplier_id, token) VALUES(?,?,?)",
                  (name, str(cc_id) if cc_id and cc_id != "0" else None, new_token()))


def start_date(db: DB, default: date) -> date:
    """Sklad hisobining boshlanish sanasi: qayta boshlangan bo'lsa o'sha sana."""
    v = db.meta("sklad_boshi")
    return date.fromisoformat(v) if v else default


def reset(db: DB, start: date) -> int:
    """Skladni noldan boshlaydi: qoldiqlar 0, mahsulotlar yashiriladi, nakladnoylar qayta o'qiladi.

    Tarix o'chirilmaydi — har bir mahsulotga «tuzatish» harakati yoziladi. Nechta mahsulot
    nolga tushirilganini qaytaradi."""
    note = f"sklad {start.strftime('%d.%m.%Y')} dan qayta boshlandi"
    with db.tx():
        rows = db.conn.execute("SELECT id, qty FROM products WHERE qty != 0").fetchall()
        for r in rows:
            db.move(r["id"], -r["qty"], "tuzatish", "qayta boshlash", note)
        db.conn.execute("UPDATE products SET active=0")
        db.conn.execute("DELETE FROM seen_invoices")
        for k, v in (("sklad_boshi", start.isoformat()), ("stock_snapshot", now())):
            db.conn.execute("INSERT INTO meta(key, value) VALUES(?, ?) "
                            "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (k, v))
    return len(rows)


def sync(db: DB, client, start: date, end: date | None = None) -> dict:
    """Cliniccards'dan mahsulotlar va nakladnoylarni olib, bazani yangilaydi. Qisqa hisobot qaytaradi."""
    end = end or date.today()
    fresh = db.meta("sklad_boshi") is not None   # qayta boshlangan: faqat kirim olgan mahsulot ko'rinadi
    if fresh:
        start = max(start, date.fromisoformat(db.meta("sklad_boshi")))
    products = client.get("/stock-products") or []
    added = 0
    for p in products:
        pid = str(p.get("product_id"))
        unit = p.get("measure_name") or p.get("measure_name_full") or ""
        exists = db.one("SELECT id FROM products WHERE id=?", (pid,))
        if exists:
            db.run("UPDATE products SET name=?, category=?, unit=? WHERE id=?",
                   (p.get("product_name") or pid, p.get("category_name") or "", unit, pid))
        else:
            db.run("INSERT INTO products(id, name, category, unit, active) VALUES(?,?,?,?,?)",
                   (pid, p.get("product_name") or pid, p.get("category_name") or "", unit, 0 if fresh else 1))
            added += 1

    invoices = fetch_invoices(client, start, end)
    first = db.meta("stock_snapshot") is None
    new_income = 0
    with db.tx():
        for inv in invoices:
            inv_id = str(inv.get("invoice_id"))
            if db.one("SELECT 1 FROM seen_invoices WHERE invoice_id=?", (inv_id,)):
                continue
            db.conn.execute("INSERT INTO seen_invoices(invoice_id) VALUES(?)", (inv_id,))
            sign = invoice_sign(inv)
            if sign == 0:
                continue
            # qayta boshlangan kun (va undan oldingi) chiqimlari — nollash, ular hisoblanmaydi
            if sign < 0 and fresh and str(inv.get("date") or "")[:10] <= (db.meta("sklad_boshi") or ""):
                continue
            sup = ensure_supplier(db, inv.get("supplier_name"), inv.get("supplier_id")) if sign > 0 else None
            for item in inv.get("invoice_items") or []:
                pid = str(item.get("product_id"))
                if not db.one("SELECT 1 FROM products WHERE id=?", (pid,)):
                    db.conn.execute("INSERT INTO products(id, name, unit, active) VALUES(?,?,?,?)",
                                    (pid, f"Mahsulot #{pid}", item.get("measure_name") or "", 0 if fresh else 1))
                count = _num(item.get("count"))
                kind = "boshlangich" if first else ("kirim" if sign > 0 else "spisaniye")
                db.move(pid, sign * count, kind, f"nakladnoy {inv.get('invoice_number') or inv_id}",
                        f"{inv.get('date') or ''} {inv.get('supplier_name') or inv.get('type') or ''}".strip())
                if sign > 0:
                    db.conn.execute("UPDATE products SET active=1 WHERE id=?", (pid,))
                    if _num(item.get("price")):
                        db.conn.execute("UPDATE products SET last_price=? WHERE id=?", (_num(item.get("price")), pid))
                    if sup:
                        db.conn.execute("UPDATE products SET supplier_id=? WHERE id=? AND supplier_id IS NULL", (sup, pid))
                    if not first:
                        new_income += 1
                        db.conn.execute("UPDATE orders SET status='keldi', answered_at=? WHERE product_id=? "
                                        "AND status IN ('yuborildi','qabul')", (now(), pid))
        if first:
            db.set_meta("stock_snapshot", now())
    db.set_meta("stock_synced", now())
    return {"products": len(products), "new_products": added, "invoices": len(invoices),
            "first": first, "new_income_items": new_income}


# --- xodim botga yozgan «nima oldim» matni ---------------------------------
import re as _re

_QTY = _re.compile(r"(?<![^\W\d_])(\d+(?:[.,]\d+)?)\s*(ta|та|dona|дона|штук|шт|pcs|t|т|x)?\b", _re.I)


def parse_taken(text: str) -> list[tuple[str, str, float]]:
    """«Mikroimplant 2 ta\nBreket 4 ta» → [(qator, nom, son)]. Son yozilmasa 1 deb olinadi."""
    out = []
    for raw in _re.split(r"[\n;]+|,(?!\d)", text or ""):
        raw = raw.strip(" \t-–—•*.")
        raw = _re.sub(r"^\d{1,2}\s*[.)](?!\d)\s*", "", raw)     # «1. Mikroimplant 2 ta» — tartib raqami
        if not raw:
            continue
        found = list(_QTY.finditer(raw))
        # birlik («ta») bilan yozilgan son ustun; bo'lmasa oxirgi son
        m = next((x for x in reversed(found) if x.group(2)), found[-1] if found else None)
        if m:
            qty = float(m.group(1).replace(",", "."))
            name = (raw[:m.start()] + " " + raw[m.end():])
        else:
            qty, name = 1.0, raw
        name = " ".join(name.replace(":", " ").replace("—", " ").replace("–", " ").split()).strip(" -")
        if name and qty > 0:
            out.append((raw, name, qty))
    return out


def match_product(db: DB, name: str) -> str | None:
    """Nomga skladdagi bitta mahsulot aniq mos kelsa, uning id si."""
    rows = db.q("SELECT id, name FROM products")
    low = name.lower()
    exact = [r for r in rows if r["name"].lower() == low]
    if len(exact) == 1:
        return exact[0]["id"]
    for cand in (search(db, name, 50), search(db, name.split()[0], 50) if len(name.split()[0]) >= 4 else []):
        if len(cand) == 1:
            return cand[0]["id"]
    return None


def unwritten(db: DB) -> list[dict]:
    """Xodimlar botda «oldim» degan, lekin Cliniccards'da hali spisat qilinmagan mahsulotlar.

    Sklad boshlangan kundan keyingi: xodimlar aytgani − Cliniccards spisaniyesi (har mahsulot bo'yicha)."""
    since = db.meta("sklad_boshi") or "0000-00-00"
    taken = db.q("""SELECT l.product_id, p.name, p.unit, SUM(l.qty) AS q, MIN(r.day) AS first_day,
                           GROUP_CONCAT(DISTINCT pe.name) AS who
                    FROM report_lines l JOIN reports r ON r.id=l.report_id JOIN products p ON p.id=l.product_id
                    JOIN people pe ON pe.id=r.person_id
                    WHERE l.product_id IS NOT NULL AND r.day >= ? GROUP BY l.product_id""", (since,))
    out = []
    for t in taken:
        w = db.one("SELECT -COALESCE(SUM(delta), 0) AS w FROM movements WHERE product_id=? AND kind='spisaniye'",
                   (t["product_id"],))["w"]
        if t["q"] - w > 1e-9:
            out.append({"product_id": t["product_id"], "name": t["name"], "unit": t["unit"], "taken": t["q"],
                        "written": w, "missing": t["q"] - w, "since": t["first_day"], "who": t["who"]})
    return sorted(out, key=lambda x: x["since"])


def unmatched_lines(db: DB) -> list:
    return db.q("""SELECT l.*, r.day, pe.name AS person FROM report_lines l JOIN reports r ON r.id=l.report_id
                   JOIN people pe ON pe.id=r.person_id WHERE l.product_id IS NULL ORDER BY r.day DESC, l.id""")


def status(p) -> str:
    if p["qty"] <= 0:
        return "tugagan"
    if p["min_qty"] and p["qty"] <= p["min_qty"]:
        return "kam"
    return "yetarli"


def products(db: DB) -> list:
    return db.q("""SELECT p.*, s.name AS supplier_name, s.chat_id AS supplier_chat
                   FROM products p LEFT JOIN suppliers s ON s.id = p.supplier_id
                   WHERE p.active = 1 ORDER BY p.category, p.name""")


def search(db: DB, text: str, limit: int = 8) -> list:
    words = [w for w in text.lower().split() if w]
    rows = db.q("SELECT * FROM products WHERE active=1 ORDER BY name")
    return [r for r in rows if all(w in (r["name"] + " " + (r["category"] or "")).lower() for w in words)][:limit]


def needs_order(db: DB) -> list:
    """Kam qolgan va ochiq buyurtmasi yo'q mahsulotlar."""
    out = []
    for p in db.q("SELECT * FROM products WHERE active=1 AND min_qty > 0 AND qty <= min_qty"):
        last_in = db.one("SELECT max(created_at) AS t FROM movements WHERE product_id=? AND kind IN ('kirim','boshlangich')",
                         (p["id"],))["t"] or ""
        open_order = db.one("SELECT 1 FROM orders WHERE product_id=? AND status IN ('taklif','yuborildi','qabul') "
                            "AND created_at >= ?", (p["id"], last_in))
        if not open_order:
            out.append(p)
    return out


def suggested_qty(p) -> float:
    if p["order_qty"]:
        return p["order_qty"]
    return max(p["min_qty"] * 2 - p["qty"], 1)


def fmt_qty(v: float) -> str:
    return str(int(v)) if float(v).is_integer() else f"{v:.2f}".rstrip("0").rstrip(".")
