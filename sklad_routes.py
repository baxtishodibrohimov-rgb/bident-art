"""«Sklad» bo'limi: qoldiq, sotuvchilar, xodimlar, hisobotlar, buyurtmalar va bot boshqaruvi."""
from __future__ import annotations

import base64
import os
import re
from pathlib import Path

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse, Response

import stock
from datetime import date as _date, datetime as _dt

from db import DB, TZ, new_token

router = APIRouter()
_state: dict = {"db": None, "bot": None}

STATUS_UZ = {"soraldi": "javob kutilmoqda", "olinmadi": "olinmadi", "kiritilmoqda": "kiritilmoqda",
             "tekshiruvda": "tekshiruvda", "tasdiqlandi": "tasdiqlandi", "farq": "farq bilan tasdiqlandi",
             "cc_chiqarildi": "Cliniccards'dan chiqarildi", "adminda": "adminga yuborildi", "tekshirildi": "tekshirildi",
             "taklif": "taklif (admin qarori kutilmoqda)", "yuborildi": "sotuvchiga yuborildi",
             "qabul": "sotuvchi qabul qildi", "keldi": "keldi (kirim qilindi)", "bekor": "bekor qilindi"}
STATUS_CLS = {"adminda": "warn", "tekshirildi": "good", "tasdiqlandi": "good", "cc_chiqarildi": "good", "olinmadi": "good", "farq": "warn", "tekshiruvda": "warn",
              "soraldi": "off", "kiritilmoqda": "off", "taklif": "warn", "yuborildi": "warn", "qabul": "warn",
              "keldi": "good", "bekor": "off"}
STOCK_CLS = {"tugagan": "bad", "kam": "warn", "yetarli": "good"}
MAX_PHOTO = 1_500_000
DATA_URL = re.compile(r"^data:(image/(?:jpeg|png|webp|gif));base64,([A-Za-z0-9+/=]+)$")


def db_path() -> Path:
    default = Path(os.environ.get("FOIZLAR_FAYL", "foizlar.json")).with_name("hisobot.db")
    return Path(os.environ.get("DB_FAYL") or default)


def get_db() -> DB:
    if _state["db"] is None:
        _state["db"] = DB(db_path())
    return _state["db"]


def get_bot():
    return _state["bot"]


def setup(app, templates, auth, service):
    """app.py dan chaqiriladi: marshrutlarni ulaydi va botni ishga tushiradi."""
    templates.env.globals["holat"] = STATUS_UZ
    templates.env.globals["holat_cls"] = STATUS_CLS
    templates.env.globals["stock_cls"] = STOCK_CLS
    templates.env.filters["son"] = stock.fmt_qty

    def page(request, name, **ctx):
        ctx.setdefault("section", "sklad")
        return templates.TemplateResponse(request, name, {"bot": get_bot(), **ctx})

    @router.get("/sklad")
    def sklad(request: Request, f: str = "", v: str = "", _=Depends(auth)):
        db = get_db()
        all_rows = stock.products(db)
        rows = [r for r in all_rows if not f or stock.status(r) == f]
        counts = {k: 0 for k in ("tugagan", "kam", "yetarli")}
        for r in all_rows:
            counts[stock.status(r)] += 1
        value = sum(max(0, r["qty"]) * r["last_price"] for r in all_rows)
        view = v if v in ("list", "cards") else request.cookies.get("sklad_view", "list")
        photos = {r["product_id"] for r in db.q("SELECT product_id FROM product_photos")}
        resp = page(request, "sklad.html", unwritten=stock.unwritten(db), rows=rows, all_count=len(all_rows), f=f, counts=counts, status=stock.status,
                    value=value, rows_value=sum(max(0, r["qty"]) * r["last_price"] for r in rows), view=view,
                    photos=photos, synced=db.meta("stock_synced"), sklad_boshi=db.meta("sklad_boshi"),
                    today=_dt.now(TZ).date().isoformat())
        if v in ("list", "cards"):
            resp.set_cookie("sklad_view", v, max_age=365 * 24 * 3600, samesite="lax")
        return resp

    # --- mahsulot rasmlari ---------------------------------------------
    @router.get("/sklad/rasm/{pid}")
    def photo(pid: str, _=Depends(auth)):
        row = get_db().one("SELECT mime, data FROM product_photos WHERE product_id=?", (pid,))
        if not row:
            raise HTTPException(404, "Rasm yo'q")
        return Response(bytes(row["data"]), media_type=row["mime"], headers={"Cache-Control": "private, max-age=300"})

    @router.post("/sklad/rasm/{pid}")
    def photo_save(pid: str, data: str = Form(...), _=Depends(auth)):
        db = get_db()
        if not db.one("SELECT 1 FROM products WHERE id=?", (pid,)):
            raise HTTPException(404, "Mahsulot topilmadi")
        m = DATA_URL.match(data.strip())
        if not m:
            raise HTTPException(400, "Rasm noto'g'ri formatda")
        raw = base64.b64decode(m.group(2))
        if len(raw) > MAX_PHOTO:
            raise HTTPException(400, "Rasm juda katta")
        from db import now
        db.run("INSERT INTO product_photos(product_id, mime, data, updated_at) VALUES(?,?,?,?) "
               "ON CONFLICT(product_id) DO UPDATE SET mime=excluded.mime, data=excluded.data, updated_at=excluded.updated_at",
               (pid, m.group(1), raw, now()))
        return {"ok": True}

    @router.post("/sklad/rasm/{pid}/ochirish")
    def photo_delete(pid: str, _=Depends(auth)):
        """Mahsulot rasmi o'chirilsa, u yo'qolmaydi — bulutchaga qaytadi (boshqa mahsulotga biriktirsa bo'ladi)."""
        db = get_db()
        from db import now
        with db.tx():
            row = db.conn.execute("SELECT * FROM product_photos WHERE product_id=?", (pid,)).fetchone()
            if row:
                name = db.conn.execute("SELECT name FROM products WHERE id=?", (pid,)).fetchone()
                db.conn.execute("INSERT INTO photo_inbox(mime, data, caption, created_at) VALUES(?,?,?,?)",
                                (row["mime"], row["data"], f"avval: {name['name']}" if name else "", now()))
                db.conn.execute("DELETE FROM product_photos WHERE product_id=?", (pid,))
        return {"ok": True}

    # --- tortmalar (bo'limlar) -------------------------------------------
    @router.get("/sklad/tortmalar")
    def drawers(request: Request, t: str = "", _=Depends(auth)):
        import sklad_mini
        db = get_db()
        tl = sklad_mini.tortmalar(db)
        rows = stock.products(db)
        photos = {r["product_id"] for r in db.q("SELECT product_id FROM product_photos")}
        counts = {x: 0 for x in tl}
        bosh = 0
        rows = [{**r, "tortma": sklad_mini.tortma_of(r, tl)} for r in rows]
        for r in rows:
            if r["tortma"] in counts:
                counts[r["tortma"]] += 1
            else:
                bosh += 1
        if t == "_":
            rows = [r for r in rows if r["tortma"] not in counts]
        elif t:
            rows = [r for r in rows if r["tortma"] == t]
        labels = {r["id"]: sklad_mini.label(r) for r in rows}
        autos = {r["id"]: sklad_mini.auto_label(r["name"], r["category"]) or ("", "") for r in rows}
        return page(request, "tortmalar.html", tortmalar=tl, rows=rows, counts=counts, bosh=bosh, t=t, photos=photos,
                    labels=labels, autos=autos)

    @router.post("/sklad/tortmalar")
    async def drawers_save(request: Request, _=Depends(auth)):
        import sklad_mini
        from urllib.parse import quote
        db = get_db()
        form = await request.form()
        if "royxat" in form:
            sklad_mini.set_tortmalar(db, str(form.get("royxat") or ""))
        for k, v in form.items():
            if k.startswith("p::"):
                sklad_mini.set_tortma(db, k[3:], str(v))
            elif k.startswith("y::"):
                pid = k[3:]
                big, sub = str(v).strip(), str(form.get("yt::" + pid) or "").strip()
                r = db.one("SELECT name, category FROM products WHERE id=?", (pid,))
                auto = sklad_mini.auto_label(r["name"], r["category"]) or ("", "") if r else ("", "")
                # avtomatik bilan bir xil bo'lsa — saqlanmaydi (nomi o'zgarsa avtomatik yangilanadi)
                sklad_mini.set_label(db, pid, big if big != auto[0] else None, sub if sub != auto[1] else None)
        t = str(form.get("t") or "")
        return RedirectResponse("/sklad/tortmalar?xabar=" + quote("Saqlandi") + (f"&t={quote(t)}" if t else ""), status_code=303)

    # --- Telegram Mini App: hamshiralar uchun rasmli tanlash ----------------
    @router.get("/mini/sklad")
    def mini_page(request: Request):
        return templates.TemplateResponse(request, "mini_sklad.html", {})

    def _mini_person(body: dict):
        import sklad_mini
        u = sklad_mini.check_init(str(body.get("init") or ""))
        if not u or not u.get("id"):
            raise HTTPException(403, "Telegram orqali oching")
        p = get_db().one("SELECT * FROM people WHERE chat_id=?", (int(u["id"]),))
        if not p or not (p["is_taker"] or p["is_super"]):
            raise HTTPException(403, "Siz sklad hisobotini beradigan xodimlar ro'yxatida yo'qsiz")
        return p

    @router.post("/mini/sklad/data")
    async def mini_data(request: Request):
        import sklad_mini
        p = _mini_person(await request.json())
        return {"ism": p["name"], **sklad_mini.catalog(get_db())}

    @router.post("/mini/sklad/yuborish")
    async def mini_send(request: Request):
        import sklad_mini
        body = await request.json()
        p = _mini_person(body)
        try:
            rid, ids = sklad_mini.save_picked(get_db(), p, body.get("items") or [])
        except ValueError as e:
            raise HTTPException(400, str(e))
        b = get_bot()
        if b:
            b.after_picked(p, rid, ids)
        return {"ok": True, "soni": len(ids)}

    @router.get("/mini/rasm/{pid}")
    def mini_photo(pid: str, k: str = ""):
        import sklad_mini
        if not sklad_mini.photo_ok(pid, k):
            raise HTTPException(404, "Rasm yo'q")
        row = get_db().one("SELECT mime, data FROM product_photos WHERE product_id=?", (pid,))
        if not row:
            raise HTTPException(404, "Rasm yo'q")
        return Response(bytes(row["data"]), media_type=row["mime"], headers={"Cache-Control": "private, max-age=600"})

    # --- bulutcha: botdan kelgan rasmlarni mahsulotlarga biriktirish ---------
    @router.get("/sklad/bulut")
    def cloud(request: Request, _=Depends(auth)):
        db = get_db()
        photos = db.q("SELECT id, caption, created_at FROM photo_inbox ORDER BY id DESC")
        products = db.q("""SELECT p.id, p.name, p.category, p.unit, p.qty FROM products p
                           WHERE p.active=1 AND p.id NOT IN (SELECT product_id FROM product_photos)
                           ORDER BY p.category, p.name""")
        owner = db.one("SELECT * FROM people WHERE is_owner=1")
        return page(request, "cloud.html", photos=photos, products=products, owner=owner)

    @router.get("/sklad/bulut/rasm/{photo_id}")
    def cloud_photo(photo_id: int, _=Depends(auth)):
        row = get_db().one("SELECT mime, data FROM photo_inbox WHERE id=?", (photo_id,))
        if not row:
            raise HTTPException(404, "Rasm yo'q")
        return Response(bytes(row["data"]), media_type=row["mime"], headers={"Cache-Control": "private, max-age=3600"})

    @router.post("/sklad/bulut/biriktir")
    def cloud_attach(photo_id: int = Form(...), product_id: str = Form(...), _=Depends(auth)):
        db = get_db()
        from db import now
        with db.tx():
            ph = db.conn.execute("SELECT * FROM photo_inbox WHERE id=?", (photo_id,)).fetchone()
            if not ph:
                raise HTTPException(404, "Rasm topilmadi (allaqachon biriktirilgan bo'lishi mumkin)")
            if not db.conn.execute("SELECT 1 FROM products WHERE id=?", (product_id,)).fetchone():
                raise HTTPException(404, "Mahsulot topilmadi")
            db.conn.execute("INSERT INTO product_photos(product_id, mime, data, updated_at) VALUES(?,?,?,?) "
                            "ON CONFLICT(product_id) DO UPDATE SET mime=excluded.mime, data=excluded.data, "
                            "updated_at=excluded.updated_at", (product_id, ph["mime"], ph["data"], now()))
            db.conn.execute("DELETE FROM photo_inbox WHERE id=?", (photo_id,))
        return {"ok": True}

    @router.post("/sklad/bulut/{photo_id}/ochirish")
    def cloud_delete(photo_id: int, _=Depends(auth)):
        get_db().run("DELETE FROM photo_inbox WHERE id=?", (photo_id,))
        return {"ok": True}

    @router.get("/sklad/excel")
    def sklad_excel(_=Depends(auth)):
        from excel import products_xlsx
        from urllib.parse import quote
        data = products_xlsx(stock.products(get_db()), stock.status)
        name = f"Sklad_{_dt.now(TZ):%d.%m.%Y}.xlsx"
        return Response(data, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(name)}"})

    @router.post("/sklad/sinxron")
    def sklad_sync(request: Request, _=Depends(auth)):
        svc = service()
        db = get_db()
        res = stock.sync(db, svc.client, stock.start_date(db, svc.start_date))
        if get_bot():
            get_bot().propose_orders()
        msg = (f"Boshlang'ich qoldiq {res['invoices']} ta nakladnoydan hisoblandi" if res["first"]
               else f"{res['new_income_items']} ta yangi kirim qo'shildi")
        return RedirectResponse(f"/sklad?xabar={msg}", status_code=303)

    @router.post("/sklad/qayta-boshlash")
    def sklad_reset(request: Request, sana: str = Form(""), _=Depends(auth)):
        try:
            start = _date.fromisoformat(sana) if sana else _dt.now(TZ).date()
        except ValueError:
            raise HTTPException(400, "Sana noto'g'ri")
        db, svc = get_db(), service()
        stock.reset(db, start)
        res = stock.sync(db, svc.client, start)
        shown = db.one("SELECT count(*) AS n FROM products WHERE active=1")["n"]
        msg = (f"Sklad {start.strftime('%d.%m.%Y')} dan qayta boshlandi: {res['invoices']} ta nakladnoy, "
               f"{shown} xil mahsulot")
        return RedirectResponse(f"/sklad?xabar={msg}", status_code=303)

    @router.get("/sklad/diagnostika")
    def diagnostics(request: Request, oy: int = 12, _=Depends(auth)):
        """Cliniccards sklad ma'lumoti qanday ko'rinishda kelishini ko'rsatadi (ombor qismini to'g'ri qurish uchun)."""
        import json
        from datetime import date as _date
        from report import shift_months
        oy = max(1, min(oy, 240))
        svc = service()
        end = _date.today()
        start = shift_months(_date(end.year, end.month, 1), -(oy - 1))
        invoices = stock.fetch_invoices(svc.client, start, end, 3)
        products = svc.client.get("/stock-products") or []
        types: dict[str, dict] = {}
        rooms: dict[str, str] = {}
        item_keys, dim_types, measures = set(), {}, {}
        for inv in invoices:
            t = str(inv.get("type"))
            d = types.setdefault(t, {"n": 0, "lines": 0, "first": inv.get("date"), "last": inv.get("date"),
                                     "suppliers": set(), "from_rooms": set(), "rooms": set(), "example": inv})
            d["n"] += 1
            d["lines"] += len(inv.get("invoice_items") or [])
            d["first"] = min(str(d["first"] or ""), str(inv.get("date") or ""))
            d["last"] = max(str(d["last"] or ""), str(inv.get("date") or ""))
            if inv.get("supplier_name"):
                d["suppliers"].add(inv["supplier_name"])
            for key, name, bucket in (("room_id", "room_name", "rooms"), ("from_room_id", "from_room_name", "from_rooms")):
                if inv.get(key) and str(inv.get(key)) != "0":
                    rooms[str(inv[key])] = inv.get(name) or ""
                    d[bucket].add(inv.get(name) or str(inv[key]))
            for it in inv.get("invoice_items") or []:
                item_keys.update(it.keys())
                dim_types[str(it.get("dimension_type"))] = dim_types.get(str(it.get("dimension_type")), 0) + 1
                measures[f"{it.get('measure_name')} / {it.get('dimension_name')}"] = 1 + measures.get(
                    f"{it.get('measure_name')} / {it.get('dimension_name')}", 0)
        for d in types.values():
            d["example_json"] = json.dumps(d.pop("example"), ensure_ascii=False, indent=2)[:4000]
        return page(request, "diagnostics.html", oy=oy, start=start, end=end, invoices=len(invoices), types=types,
                    rooms=rooms, item_keys=sorted(item_keys), dim_types=dim_types, measures=measures,
                    products=len(products),
                    product_example=json.dumps(products[0], ensure_ascii=False, indent=2) if products else "")

    @router.get("/sklad/mahsulot/{pid}")
    def product(request: Request, pid: str, _=Depends(auth)):
        db = get_db()
        p = db.one("SELECT * FROM products WHERE id=?", (pid,))
        if not p:
            raise HTTPException(404, "Mahsulot topilmadi")
        return page(request, "product.html", p=p, status=stock.status(p),
                    moves=db.q("SELECT * FROM movements WHERE product_id=? ORDER BY id DESC LIMIT 200", (pid,)),
                    suppliers=db.q("SELECT * FROM suppliers ORDER BY name"))

    @router.post("/sklad/mahsulot/{pid}")
    def product_save(pid: str, min_qty: float = Form(0), order_qty: float = Form(0), supplier_id: str = Form(""),
                     actual: str = Form(""), _=Depends(auth)):
        db = get_db()
        if min_qty < 0 or order_qty < 0:
            raise HTTPException(400, "Son manfiy bo'lmasligi kerak")
        db.run("UPDATE products SET min_qty=?, order_qty=?, supplier_id=? WHERE id=?",
               (min_qty, order_qty, int(supplier_id) if supplier_id else None, pid))
        if actual.strip():
            try:
                val = float(actual.replace(",", "."))
            except ValueError:
                raise HTTPException(400, "Qoldiq son bo'lishi kerak")
            db.set_qty(pid, val, "qo'lda", "dasturda qo'lda tuzatildi")
        if get_bot():
            get_bot().propose_orders()
        return RedirectResponse(f"/sklad/mahsulot/{pid}?saqlandi=1", status_code=303)

    # --- sotuvchilar ---------------------------------------------------
    def safe_back(back: str, default: str) -> str:
        return back if back in ("/bot/xodimlar", "/sotuvchilar") else default

    def ledger():
        db = get_db()
        sups = db.q("SELECT * FROM suppliers ORDER BY name")
        products = {r["id"]: {"name": r["name"], "unit": r["unit"]} for r in db.q("SELECT id, name, unit FROM products")}
        return sups, service().supplier_ledger(sups, products)

    @router.get("/sotuvchilar")
    def suppliers(request: Request, _=Depends(auth)):
        sups, led = ledger()
        rows = [{"s": s, **led[s["id"]]} for s in sups]
        tot_b = sum((r["b"] for r in rows), 0)
        tot_p = sum((r["pd"] for r in rows), 0)
        return page(request, "suppliers.html", rows=rows, tot_b=tot_b, tot_p=tot_p, tot_debt=tot_b - tot_p)

    @router.get("/sotuvchi/{sid}")
    def supplier(request: Request, sid: int, _=Depends(auth)):
        sups, led = ledger()
        s = next((x for x in sups if x["id"] == sid), None)
        if not s:
            raise HTTPException(404, "Sotuvchi topilmadi")
        return page(request, "supplier.html", s=s, x=led[sid])

    @router.post("/sotuvchilar")
    def supplier_add(name: str = Form(...), contact: str = Form(""), phone: str = Form(""), back: str = Form(""),
                     _=Depends(auth)):
        if not name.strip():
            raise HTTPException(400, "Do'kon nomini kiriting")
        get_db().run("INSERT INTO suppliers(name, contact, phone, token) VALUES(?,?,?,?)",
                     (name.strip(), contact.strip(), phone.strip(), new_token()))
        return RedirectResponse(safe_back(back, "/sotuvchilar"), status_code=303)

    @router.post("/sotuvchilar/{sid}")
    def supplier_edit(sid: int, name: str = Form(...), contact: str = Form(""), phone: str = Form(""),
                      unlink: str = Form(""), back: str = Form(""), _=Depends(auth)):
        db = get_db()
        db.run("UPDATE suppliers SET name=?, contact=?, phone=? WHERE id=?", (name.strip(), contact.strip(), phone.strip(), sid))
        if unlink:
            db.run("UPDATE suppliers SET chat_id=NULL, tg_name='', linked_at=NULL, token=? WHERE id=?", (new_token(), sid))
        return RedirectResponse(safe_back(back, f"/sotuvchi/{sid}") + "?xabar=Saqlandi", status_code=303)

    # --- xodimlar ------------------------------------------------------
    @router.get("/bot")
    def bot_page(request: Request, chat: str = "", _=Depends(auth)):
        import bot_chats
        tab = chat if chat in bot_chats.CHATS else next(iter(bot_chats.CHATS))
        return page(request, "bot.html", chats=bot_chats.CHATS, tab=tab, section="sozlamalar",
                    ask_time=get_db().meta("sklad_vaqti") or os.environ.get("SKLAD_SOROV_VAQTI", "19:00"),
                    att_time=get_db().meta("davomat_vaqti") or "12:00")

    @router.get("/bot/xodimlar")
    def people(request: Request, _=Depends(auth)):
        db = get_db()
        return page(request, "people.html", section="sozlamalar", rows=db.q("SELECT * FROM people ORDER BY name"),
                    sups=db.q("SELECT * FROM suppliers ORDER BY chat_id IS NULL, name"),
                    ask_time=get_db().meta("sklad_vaqti") or os.environ.get("SKLAD_SOROV_VAQTI", "19:00"),
                    att_time=get_db().meta("davomat_vaqti") or "12:00")

    @router.post("/bot/xodimlar")
    def person_add(name: str = Form(...), is_taker: str = Form(""), is_checker: str = Form(""), is_admin: str = Form(""),
                   is_attendance: str = Form(""), is_super: str = Form(""), _=Depends(auth)):
        if not name.strip():
            raise HTTPException(400, "Ismini kiriting")
        get_db().run("INSERT INTO people(name, is_taker, is_checker, is_admin, is_attendance, is_super, token) "
                     "VALUES(?,?,?,?,?,?,?)",
                     (name.strip(), int(bool(is_taker)), int(bool(is_checker)), int(bool(is_admin)),
                      int(bool(is_attendance)), int(bool(is_super)), new_token()))
        return RedirectResponse("/bot/xodimlar", status_code=303)

    @router.post("/bot/xodimlar/{pid}")
    def person_edit(pid: int, name: str = Form(...), is_taker: str = Form(""), is_checker: str = Form(""),
                    is_admin: str = Form(""), is_attendance: str = Form(""), is_super: str = Form(""), delete: str = Form(""),
                    unlink: str = Form(""), _=Depends(auth)):
        db = get_db()
        if delete:
            if db.one("SELECT 1 FROM reports WHERE person_id=? OR checked_by=?", (pid, pid)) or \
                    db.one("SELECT 1 FROM clinic_days WHERE reported_by=?", (pid,)):
                db.run("UPDATE people SET is_taker=0, is_checker=0, is_admin=0, is_attendance=0, is_super=0, chat_id=NULL "
                       "WHERE id=?", (pid,))
            else:
                db.run("DELETE FROM people WHERE id=?", (pid,))
        else:
            db.run("UPDATE people SET name=?, is_taker=?, is_checker=?, is_admin=?, is_attendance=?, is_super=? WHERE id=?",
                   (name.strip(), int(bool(is_taker)), int(bool(is_checker)), int(bool(is_admin)),
                    int(bool(is_attendance)), int(bool(is_super)), pid))
            if unlink:
                db.run("UPDATE people SET chat_id=NULL, tg_name='', linked_at=NULL, token=? WHERE id=?", (new_token(), pid))
        return RedirectResponse("/bot/xodimlar", status_code=303)

    # --- hisobotlar va buyurtmalar -------------------------------------
    @router.get("/sklad/hisobotlar")
    def reports(request: Request, _=Depends(auth)):
        db = get_db()
        reps = db.q("""SELECT r.*, pe.name AS person, ch.name AS checker FROM reports r
                       JOIN people pe ON pe.id=r.person_id LEFT JOIN people ch ON ch.id=r.checked_by
                       ORDER BY r.id DESC LIMIT 200""")
        items = {}
        for it in db.q("""SELECT ri.*, p.name, p.unit FROM report_items ri JOIN products p ON p.id=ri.product_id
                          WHERE ri.report_id IN (SELECT id FROM reports ORDER BY id DESC LIMIT 200)"""):
            items.setdefault(it["report_id"], []).append(it)
        lines = {}
        for ln in db.q("""SELECT l.*, p.name AS pname, p.unit FROM report_lines l LEFT JOIN products p ON p.id=l.product_id
                          WHERE l.report_id IN (SELECT id FROM reports ORDER BY id DESC LIMIT 200) ORDER BY l.id"""):
            lines.setdefault(ln["report_id"], []).append(ln)
        return page(request, "reports.html", reps=reps, items=items, lines=lines, unwritten=stock.unwritten(db),
                    all_products=db.q("SELECT id, name, unit FROM products ORDER BY name"))

    @router.post("/sklad/qator/{line_id}")
    def line_product(line_id: int, product_id: str = Form(""), _=Depends(auth)):
        """Xodim yozgan qatorni skladdagi mahsulotga qo'lda bog'lash (bot o'zi topa olmagan bo'lsa)."""
        db = get_db()
        if product_id and not db.one("SELECT 1 FROM products WHERE id=?", (product_id,)):
            raise HTTPException(400, "Mahsulot topilmadi")
        db.run("UPDATE report_lines SET product_id=? WHERE id=?", (product_id or None, line_id))
        return RedirectResponse("/sklad/hisobotlar?xabar=Saqlandi", status_code=303)

    @router.get("/buyurtmalar")
    def orders(request: Request, _=Depends(auth)):
        rows = get_db().q("""SELECT o.*, p.name, p.unit, s.name AS supplier FROM orders o
                             JOIN products p ON p.id=o.product_id LEFT JOIN suppliers s ON s.id=o.supplier_id
                             ORDER BY o.id DESC LIMIT 300""")
        arrived = [o for o in rows if o["status"] == "keldi"]
        return page(request, "orders.html", rows=rows, arrived=len(arrived),
                    waiting=sum(1 for o in rows if o["status"] in ("taklif", "yuborildi", "qabul")),
                    arrived_sum=sum(o["qty"] * o["price"] for o in arrived))

    @router.post("/bot/sorash")
    def ask_now(_=Depends(auth)):
        b = get_bot()
        if not b:
            raise HTTPException(400, "Telegram bot ulanmagan (TELEGRAM_BOT_TOKEN)")
        n = b.ask_takers(force=True)
        return RedirectResponse(f"/bot/xodimlar?xabar={n} ta xodimga so'rov yuborildi", status_code=303)

    @router.post("/bot/davomat")
    def ask_attendance_now(_=Depends(auth)):
        b = get_bot()
        if not b:
            raise HTTPException(400, "Telegram bot ulanmagan (TELEGRAM_BOT_TOKEN)")
        n = b.ask_attendance(force=True)
        return RedirectResponse(f"/bot/xodimlar?xabar=Davomat so'rovi {n} ta xodimga yuborildi", status_code=303)

    @router.post("/bot/buyurtma-tekshir")
    def check_orders(_=Depends(auth)):
        b = get_bot()
        if not b:
            raise HTTPException(400, "Telegram bot ulanmagan (TELEGRAM_BOT_TOKEN)")
        n = b.propose_orders()
        return RedirectResponse(f"/buyurtmalar?xabar={n} ta yangi taklif adminlarga yuborildi", status_code=303)

    app.include_router(router)

    @app.on_event("startup")
    def start_bot():
        token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
        if not token:
            return
        import bot as botmod
        _state["bot"] = botmod.start_background(get_db(), token, os.environ.get("KLINIKA_NOMI", "Biodent"),
                                                os.environ.get("SKLAD_SOROV_VAQTI", "19:00"),
                                                "12:00")
        import threading
        threading.Thread(target=stock_watch, daemon=True).start()

    def stock_watch():
        """Har soatda Cliniccards skladini yangilaydi; har kuni ESLATMA_VAQTI da (standart 10:00)
        spisat qilinmaganlar haqida adminlarga eslatadi."""
        import time
        at = os.environ.get("ESLATMA_VAQTI", "10:00")
        last_sync = 0.0
        while True:
            db = get_db()
            try:
                if db.meta("stock_synced") and time.time() - last_sync > 3600:
                    last_sync = time.time()
                    svc = service()
                    stock.sync(db, svc.client, stock.start_date(db, svc.start_date))
                    if get_bot():
                        get_bot().propose_orders()
                import datchik
                try:
                    datchik.run_if_synced(db, get_bot())     # Cliniccards nusxasi yangilangan bo'lsa — datchiklar
                except Exception as e:
                    print("datchik:", e)
                try:
                    import kunlik_xulosa
                    kunlik_xulosa.run_if_synced(db, get_bot())   # ketganlarga kunlik xulosa (yangi ma'lumot bilan)
                except Exception as e:
                    print("kunlik xulosa:", e)
                try:   # sklad: tasdiqlangan ro'yxat ↔ Cliniccards spisaniyesi (yangi sinxronizatsiyadan keyin)
                    import ichki
                    conn = ichki.mirror()
                    stamp = ""
                    if conn:
                        row = conn.execute("SELECT value FROM meta WHERE key='synced_at'").fetchone()
                        stamp = row[0] if row else ""
                        conn.close()
                    if get_bot() and stamp and stamp != db.meta("sklad_nazorat_synced"):
                        db.set_meta("sklad_nazorat_synced", stamp)
                        get_bot().sklad_after_sync()
                except Exception as e:
                    print("sklad nazorati:", e)
                t = _dt.now(TZ)
                if get_bot() and t.strftime("%H:%M") >= at and db.meta("last_unwritten_day") != t.strftime("%Y-%m-%d"):
                    db.set_meta("last_unwritten_day", t.strftime("%Y-%m-%d"))
                    get_bot().remind_unwritten()
            except Exception as e:  # tarmoq xatosi — keyingi safar
                print("sklad kuzatuvi:", e)
            time.sleep(60)
