"""Veb-sahifa: bosh ekran, shifokorlar, sklad, hamshiralar, Telegram bot.

Ishga tushirish:  uvicorn app:app --host 0.0.0.0 --port 8090
"""
from __future__ import annotations

import json
import os
import re
import threading
from calendar import monthrange
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from urllib.parse import quote, urlsplit

from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import RedirectResponse, Response
from fastapi.templating import Jinja2Templates

import auth as sessions

from client import CliniccardsClient, CliniccardsError
from details import Group, name_key
from excel import report_xlsx
from finance_ledger import Statement, statements_for_period
from material_payments import UZS_CURRENCIES
from report import Period
import finance
import ichki
import tgusers
import yangilash
from service import HERE, Percents, Service, load_env, start_date_from_env

load_env()

templates = Jinja2Templates(directory=str(HERE / "templates"))


def fmt(value) -> str:
    if value is None:
        return "—"
    v = Decimal(value).quantize(Decimal("0.01"))
    s = f"{v:,.2f}".replace(",", " ")
    return s[:-3] if s.endswith(".00") else s


templates.env.filters["pul"] = fmt
templates.env.filters["fromjson"] = lambda v: __import__("json").loads(v) if v else None
templates.env.globals["holat_uz"] = ichki.HOLAT_UZ
templates.env.globals["upd_badge"] = lambda: yangilash.badge()
templates.env.filters["foiz"] = lambda v: f"{float(v):.2f}".rstrip("0").rstrip(".")


def current_month() -> str:
    return date.today().strftime("%Y-%m")


def check_month(oy: str | None) -> str:
    oy = oy or current_month()
    if not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", oy):
        raise HTTPException(400, "Oy YYYY-MM ko'rinishida bo'lishi kerak")
    return oy


def get_period(oy: str | None = None, dan: str | None = None, gacha: str | None = None) -> Period:
    """?oy=YYYY-MM (bitta oy) yoki ?dan=YYYY-MM-DD&gacha=YYYY-MM-DD (sana oralig'i)."""
    if dan or gacha:
        try:
            start = date.fromisoformat(dan or gacha)
            end = date.fromisoformat(gacha or dan)
        except ValueError:
            raise HTTPException(400, "Sana YYYY-MM-DD ko'rinishida bo'lishi kerak")
        if start > end:
            raise HTTPException(400, "«Dan» sanasi «Gacha» sanasidan keyin bo'lmasligi kerak")
        return Period(start, end)
    return Period.month(check_month(oy))


def period_context(p: Period) -> dict:
    today = date.today()
    this_month = Period.month(today.strftime("%Y-%m"))
    prev = date.fromordinal(this_month.start.toordinal() - 1)
    from datetime import datetime
    from db import TZ
    from report import MONTH_NAMES
    t = datetime.now(TZ).date()
    return {"p": p, "oy": p.oy, "q": p.query, "today_date": t,
            "this_month": (t.strftime("%Y-%m"), MONTH_NAMES[t.month - 1].capitalize()), "presets": [
        ("Bugun", Period(today, today)),
        ("Shu oy", this_month),
        ("O'tgan oy", Period.month(prev.strftime("%Y-%m"))),
        ("Shu yil", Period(date(today.year, 1, 1), today)),
    ]}


def audit_period(oy: str | None = None, dan: str | None = None, gacha: str | None = None) -> Period:
    if oy or dan or gacha:
        return get_period(oy, dan, gacha)
    end = date.today()
    start = date(end.year - 1, end.month, min(end.day, monthrange(end.year - 1, end.month)[1]))
    return Period(start, end)


def make_service() -> Service:
    client = CliniccardsClient(os.environ.get("CLINICCARDS_TOKEN", ""))
    percents = Percents(Path(os.environ.get("FOIZLAR_FAYL", HERE / "foizlar.json")))
    return Service(client, percents, start_date=start_date_from_env())


app = FastAPI(title="Cliniccards maosh hisoboti")
_service: Service | None = None


def service() -> Service:
    global _service
    if _service is None:
        _service = make_service()
    if _service.moves_fn is None:
        _service.moves_fn = lambda: sklad_routes.get_db().q("SELECT * FROM payment_moves")
    return _service


attempts = sessions.Attempts()


def client_ip(request: Request) -> str:
    fwd = request.headers.get("x-forwarded-for", "")
    return fwd.split(",")[-1].strip() or (request.client.host if request.client else "?")


def auth(request: Request) -> str:
    user = sessions.check_token(request.cookies.get(sessions.COOKIE))
    if not user:
        raise sessions.NeedLogin()
    return user


@app.exception_handler(sessions.NeedLogin)
def need_login(request: Request, exc: sessions.NeedLogin):
    target = request.url.path + (f"?{request.url.query}" if request.url.query else "")
    return RedirectResponse("/login" + ("" if target == "/" else f"?next={quote(target)}"), status_code=303)


def login_page(request: Request, next_: str, login: str = "", error: str = "", status: int = 200):
    return templates.TemplateResponse(request, "login.html",
                                      {"next": next_, "login": login, "error": error}, status_code=status)


@app.get("/login")
def login_form(request: Request, next: str = "/"):
    if sessions.check_token(request.cookies.get(sessions.COOKIE)):
        return RedirectResponse(sessions.safe_next(next), status_code=303)
    return login_page(request, sessions.safe_next(next))


@app.post("/login")
def login_submit(request: Request, login: str = Form(""), parol: str = Form(""),
                 eslab: str = Form(""), next: str = Form("/")):
    next_ = sessions.safe_next(next)
    ip = client_ip(request)
    if not sessions.credentials()[1]:
        return login_page(request, next_, login, "Server sozlanmagan: HISOBOT_PAROL o'zgaruvchisi berilmagan.", 500)
    if attempts.blocked(ip):
        return login_page(request, next_, login, "Juda ko'p urinish. 5 daqiqadan keyin qayta urinib ko'ring.", 429)
    if not sessions.check_password(login, parol):
        attempts.fail(ip)
        return login_page(request, next_, login, "Login yoki parol noto'g'ri.", 401)
    attempts.reset(ip)
    ttl = sessions.LONG if eslab else sessions.SHORT
    resp = RedirectResponse(next_, status_code=303)
    secure = request.headers.get("x-forwarded-proto", request.url.scheme) == "https"
    resp.set_cookie(sessions.COOKIE, sessions.make_token(sessions.credentials()[0], ttl),
                    max_age=ttl if eslab else None, httponly=True, samesite="lax", secure=secure)
    return resp


@app.post("/logout")
def logout():
    resp = RedirectResponse("/login", status_code=303)
    resp.delete_cookie(sessions.COOKIE)
    return resp


@app.exception_handler(CliniccardsError)
def api_error(request: Request, exc: CliniccardsError):
    return templates.TemplateResponse(request, "error.html", {"error": str(exc)}, status_code=502)


@app.on_event("startup")
def warm_cache():
    """Server ishga tushganda butun davr ma'lumotini fonda yuklab qo'yadi, birinchi sahifa tez ochilsin."""
    if not os.environ.get("CLINICCARDS_TOKEN"):
        return

    def run():
        try:
            service().month_report(current_month())
        except Exception as e:  # sahifa ochilganda xato baribir ko'rsatiladi
            print(f"Oldindan yuklash bajarilmadi: {e}", flush=True)

    threading.Thread(target=run, daemon=True).start()


@app.get("/health")
def health():
    return {"ok": True}


def staff_salary(p: Period) -> int:
    import staff
    return staff.payroll_total(sklad_routes.get_db(), p.start, p.end)


def nav(section: str) -> dict:
    return {"section": section}


@app.get("/")
def index(request: Request, p: Period = Depends(get_period), _=Depends(auth)):
    if not any(k in request.query_params for k in ("oy", "dan", "gacha")):
        from datetime import datetime
        from db import TZ
        t = datetime.now(TZ).date()
        p = Period(t, t)   # standart: bugun
    o = service().overview(p, staff_salary(p))
    signals = sklad_routes.get_db().one("SELECT COUNT(*) AS n FROM signallar WHERE korildi=0 AND tarixiy=0")["n"]
    import barmoq
    from datetime import date as _date
    oy = _date.today().strftime("%Y-%m")
    try:
        g = barmoq.grid(sklad_routes.get_db(), oy)
        g = g if g["rows"] else None
    except Exception:
        g = None
    return templates.TemplateResponse(request, "index.html", {"o": o, "signals": signals, "g": g, "oy": oy,
                                                              "farq": 0, **nav("bosh"),
                                                              **period_context(p)})


# --- Datchik signallari ----------------------------------------------------------------------------
@app.get("/signallar")
def signals_page(request: Request, tur: str = "", hammasi: int = 0, eski: int = 0, _=Depends(auth)):
    import datchik
    db = sklad_routes.get_db()
    sql, args = "SELECT * FROM signallar WHERE tarixiy=?", [1 if eski else 0]
    if tur:
        sql += " AND tur=?"
        args.append(tur)
    if not hammasi:
        sql += " AND korildi=0"
    rows = db.q(sql + " ORDER BY sana DESC, id DESC LIMIT 500", tuple(args))
    counts = {r["tur"]: r["n"] for r in db.q("SELECT tur, COUNT(*) AS n FROM signallar WHERE korildi=0 AND tarixiy=? "
                                             "GROUP BY tur", (1 if eski else 0,))}
    n_new = db.one("SELECT COUNT(*) n FROM signallar WHERE korildi=0 AND tarixiy=0")["n"]
    n_old = db.one("SELECT COUNT(*) n FROM signallar WHERE korildi=0 AND tarixiy=1")["n"]
    supers = db.q("SELECT name, chat_id FROM people WHERE is_super=1")
    # orqa sana bilan to'lovlar — har shifokor bo'yicha (31.07.2026 dan beri, eski holatlar ham)
    late = db.q("""SELECT COALESCE(shifokor, 'Aniqlanmagan') AS shifokor, COUNT(*) AS n, SUM(summa) AS summa,
                          SUM(CASE WHEN qoshimcha > 0 THEN 1 ELSE 0 END) AS berilgan_davr,
                          SUM(CASE WHEN qoshimcha > 0 AND oylikka = 0 THEN qoshimcha ELSE 0 END) AS kutilmoqda,
                          SUM(CASE WHEN oylikka = 1 THEN qoshimcha ELSE 0 END) AS qoshildi,
                          SUM(tarixiy) AS tarixiy
                   FROM signallar WHERE tur IN ('orqa_sana','oylik_haftasi') GROUP BY 1 ORDER BY kutilmoqda DESC, n DESC""")
    return templates.TemplateResponse(request, "signals.html", {
        "rows": rows, "counts": counts, "turlar": datchik.TUR_UZ, "tur": tur, "hammasi": hammasi, "supers": supers,
        "late": late, "eski": eski, "n_new": n_new, "n_old": n_old, "nazorat": datchik.TOLOV_NAZORATI,
        "since": db.meta("datchik_boshi"), "checked": db.meta("datchik_synced"), **nav("signallar")})


@app.post("/signallar/korildi")
async def signals_seen(request: Request, _=Depends(auth)):
    form = await request.form()
    db = sklad_routes.get_db()
    ids = [int(x) for x in form.getlist("id") if str(x).isdigit()]
    back = "/signallar?" + (f"tur={quote(form.get('tur'))}&" if form.get("tur") else "") + \
        ("eski=1&" if form.get("eski") == "1" else "")
    if form.get("oylikka"):   # «oylikka qo'shildi»: shifokorning keyingi oylikka qo'shiladigan summasidan chiqadi
        for i in ids:
            db.run("UPDATE signallar SET oylikka=1, korildi=1 WHERE id=? AND tur IN ('orqa_sana','oylik_haftasi')", (i,))
        return RedirectResponse(back + "xabar=" + quote("Oylikka qo'shildi deb belgilandi"), status_code=303)
    if form.get("qaytar"):    # xato bosilgan bo'lsa — «oylikka qo'shildi» belgisini olib tashlash
        for i in ids:
            db.run("UPDATE signallar SET oylikka=0 WHERE id=?", (i,))
        return RedirectResponse(back + "hammasi=1&xabar=" + quote("Belgi olib tashlandi"), status_code=303)
    if form.get("hammasi"):
        old = 1 if form.get("eski") == "1" else 0
        db.run("UPDATE signallar SET korildi=1 WHERE korildi=0 AND tarixiy=?" + (" AND tur=?" if form.get("tur") else ""),
               (old, form.get("tur")) if form.get("tur") else (old,))
    for i in ids:
        db.run("UPDATE signallar SET korildi=1 WHERE id=?", (i,))
    return RedirectResponse(back + "xabar=Belgilandi", status_code=303)


# --- Kontragent guruhlari ---------------------------------------------------------------------------
@app.get("/kontragent-guruhlar")
def supplier_groups_page(request: Request, dan: str = "", gacha: str = "", korinish: str = "hafta", _=Depends(auth)):
    """Kontragentlar guruhlar bo'yicha: hafta / oy jami, har kontragent alohida, shifokor oyligi nazorati; guruh berish."""
    from datetime import date as _date, timedelta as _td
    from mcp_server import oylik
    gacha = gacha or _date.today().isoformat()
    dan = dan or (_date.fromisoformat(gacha) - _td(days=90)).isoformat()
    conn = ichki.mirror()
    if conn is None:
        raise HTTPException(503, "Cliniccards ma'lumoti hali yuklanmagan (Sozlamalar → Yangilash)")
    svc = service()
    manual = svc.percents.supplier_groups()
    try:
        rep = oylik.group_report(conn, dan, gacha, manual)
        sg = oylik.supplier_groups(conn, manual)
        nm = oylik.names(conn)
        links = oylik.salary_links(conn, nm, svc.percents.salary_links(), manual)
        checks = [x for x in oylik.salary_checks(conn, svc.percents.salary_links(), manual, since="0000")
                  if x["gacha"] >= dan and x["dan"] <= gacha]
    finally:
        conn.close()
    doc_of = {n: nm.get(d, d) for d, v in links.items() for n in v["names"]}
    rows = [{"nom": k, **v, "shifokor": doc_of.get(k)} for k, v in sorted(sg.items(), key=lambda kv: (
        oylik.GURUHLAR.index(kv[1]["guruh"]), kv[0].lower()))]
    return templates.TemplateResponse(request, "supplier_groups.html", {
        "rep": rep, "rows": rows, "guruhlar": oylik.GURUHLAR, "checks": checks, "dan": dan, "gacha": gacha,
        "korinish": "oy" if korinish == "oy" else "hafta", **nav("moliya")})


@app.post("/kontragent-guruhlar")
async def supplier_groups_save(request: Request, _=Depends(auth)):
    from mcp_server import oylik
    form = await request.form()
    svc = service()
    groups = svc.percents.supplier_groups()
    for key, value in form.items():
        if key.startswith("g::"):
            nom, val = key[3:], str(value)
            if val == "avto":
                groups.pop(nom, None)
            elif val in oylik.GURUHLAR:
                groups[nom] = val
    svc.percents.save_supplier_groups(groups)
    return RedirectResponse("/kontragent-guruhlar?xabar=" + quote("Saqlandi"), status_code=303)


@app.get("/signallar/sinov")
def signals_dry_run(request: Request, dan: str = "", gacha: str = "", _=Depends(auth)):
    """Sinov: tanlangan davr bo'yicha signallar qancha bo'lardi (standart: oxirgi 6 oy). Hech narsa yozmaydi, yubormaydi."""
    import datchik
    from datetime import date as _date, timedelta as _td
    gacha = gacha or _date.today().isoformat()
    dan = dan or (_date.fromisoformat(gacha) - _td(days=183)).isoformat()
    conn = ichki.mirror()
    if conn is None:
        raise HTTPException(503, "Cliniccards ma'lumoti hali yuklanmagan (Sozlamalar → Yangilash)")
    try:
        res = datchik.dry_run(conn, dan, gacha, sklad_routes.get_db())
    finally:
        conn.close()
    return templates.TemplateResponse(request, "signals_test.html", {
        "res": res, "turlar": datchik.TUR_UZ, "nazorat": datchik.TOLOV_NAZORATI, **nav("signallar")})


# --- Barmoq izi davomati: klinika kompyuteridagi agent ZKTeco qurilmasidan yuboradi -----------------
@app.post("/davomat-qurilma/yuborish")
async def device_push(request: Request):
    """Agent uchun (saytga kirishsiz): X-Davomat-Kalit sarlavhasi bilan JSON."""
    import barmoq
    db = sklad_routes.get_db()
    if not barmoq.check_token(db, request.headers.get("x-davomat-kalit", "")):
        raise HTTPException(401, "Kalit noto'g'ri")
    raw = await request.body()
    if len(raw) > 8_000_000:
        raise HTTPException(413, "Juda katta")
    try:
        data = json.loads(raw or b"{}")
        res = barmoq.receive(db, data if isinstance(data, dict) else {})
    except ValueError as e:
        raise HTTPException(400, str(e))
    bot = sklad_routes.get_bot()
    if bot:
        try:
            res["guruhga"] = barmoq.notify(db, bot.to_group, bot.send)
        except Exception as e:
            print("davomat guruhi:", e)
    return res


def _public_url(request: Request) -> str:
    if os.environ.get("HISOBOT_URL"):
        return os.environ["HISOBOT_URL"]
    host = request.headers.get("x-forwarded-host") or request.headers.get("host") or ""
    local = host.startswith(("127.", "localhost", "testserver"))
    proto = request.headers.get("x-forwarded-proto") or ("http" if local else "https")
    return f"{proto}://{host}"


@app.get("/barmoq-izi")
def device_page(_=Depends(auth)):
    return RedirectResponse("/sozlamalar/xodimlar#qurilma", status_code=303)


@app.get("/davomat")
def attendance_grid(request: Request, oy: str = "", dan: str = "", gacha: str = "", _=Depends(auth)):
    import barmoq
    import re as _re
    from datetime import date as _date
    if not _re.fullmatch(r"\d{4}-\d{2}", oy or ""):
        oy = _date.today().strftime("%Y-%m")
    y, m = int(oy[:4]), int(oy[5:7])
    prev = f"{y - (m == 1)}-{(m - 2) % 12 + 1:02d}"
    nxt = f"{y + (m == 12)}-{m % 12 + 1:02d}"
    ok = _re.fullmatch(r"\d{4}-\d\d-\d\d", dan or "") and _re.fullmatch(r"\d{4}-\d\d-\d\d", gacha or "")
    g = barmoq.grid(sklad_routes.get_db(), oy, dan if ok else None, gacha if ok else None)
    return templates.TemplateResponse(request, "davomat.html", {
        "g": g, "oy": oy, "prev": prev, "next": nxt, "tartib": True, "maxdaq": barmoq.SHTRAF_MAX_DAQ,
        "farq": int(sklad_routes.get_db().meta("davomat_farq") or 0), **nav("bosh")})


@app.post("/davomat/tartib")
async def attendance_order(request: Request, _=Depends(auth)):
    import barmoq
    form = await request.form()
    barmoq.move(sklad_routes.get_db(), str(form.get("serial", "")), str(form.get("user_id", "")), str(form.get("qayer", "")))
    back = str(form.get("back") or "/davomat")
    return RedirectResponse(back if back.startswith("/") and not back.startswith("//") else "/davomat", status_code=303)


@app.get("/sozlamalar/xodimlar")
def staff_settings(request: Request, ulash: str = "", _=Depends(auth)):
    import barmoq
    from datetime import date as _date
    db = sklad_routes.get_db()
    t = _date.today()
    a, b = t.replace(day=1).isoformat(), t.isoformat()
    users = barmoq.ordered_users(db)
    hisob = {f"{u['serial']}|{u['user_id']}": barmoq.fixed_salary(db, u["serial"], u["user_id"], a, b) for u in users}
    people = db.q("SELECT id, name, chat_id FROM people ORDER BY name")
    kont = []
    conn = ichki.mirror()
    if conn is not None:
        try:
            kont = [r[0] for r in conn.execute("""SELECT DISTINCT trim(supplier) FROM spendings WHERE trim(supplier)<>''
                                                  UNION SELECT DISTINCT trim(name) FROM suppliers WHERE trim(name)<>'' ORDER BY 1""")]
        except Exception as e:
            print("xodimlar solishtiruvi:", e)
        finally:
            conn.close()
    bot = sklad_routes.get_bot()
    invite = None
    if "|" in ulash:
        s_, u_ = ulash.split("|", 1)
        x = db.one("SELECT p.token, p.name FROM qurilma_users q JOIN people p ON p.id=q.person_id WHERE q.serial=? AND q.user_id=?",
                   (s_, u_))
        if x:
            invite = {"key": ulash, "name": x["name"], "link": bot.link(x["token"]) if bot else f"/start {x['token']}"}
    agent = Path(__file__).parent / "davomat_agent" / "dist" / "BidentDavomat.exe"
    barmoq.token(db)
    try:
        _fin = _finance_ctx(service(), db)
    except Exception as e:
        print("ulushlar:", e)
        _fin = {}
    oylar = ["Yanvar", "Fevral", "Mart", "Aprel", "May", "Iyun", "Iyul", "Avgust", "Sentabr", "Oktabr", "Noyabr", "Dekabr"]
    return templates.TemplateResponse(request, "xodimlar_sozlama.html", {
        "users": users, "hisob": hisob, "people": people,
        "bolimlar": [(t, [u for u in users if u["guruh"] == g]) for t, g in
                     (("🩺 Shifokorlar", "Shifokor"), ("👩‍⚕️ Hamshiralar", "Hamshira"), ("🎓 Shogirdlar", "Shogird"),
                      ("🔧 Texniklar", "Texnik"))] + [("Boshqa (toifa belgilanmagan)", [u for u in users if u["guruh"] not in barmoq.GURUHLAR])], "people_by_id": {p["id"]: p for p in people},
        "kontragentlar": kont, "guruhlar": barmoq.GURUHLAR, "oy_nomi": oylar[t.month - 1],
        "hisobot_vaqti": db.meta("davomat_hisobot_vaqti") or "19:00", "farq": int(db.meta("davomat_farq") or 0),
        "invite": invite, "tgn": {a["tg_id"]: a for a in _tg_accounts(db)}, **_fin, "st": barmoq.status(db), "exe": agent.exists(), "url": _public_url(request),
        "tg_guruhlar": db.q("SELECT * FROM bot_guruhlar ORDER BY oxirgi DESC"), "davomat_guruh": db.meta("davomat_guruh") or "",
        "maxdaq": barmoq.SHTRAF_MAX_DAQ, **nav("sozlamalar")})


@app.post("/barmoq-izi/bogla")
async def device_link(request: Request, _=Depends(auth)):
    import barmoq
    db = sklad_routes.get_db()
    form = await request.form()
    barmoq.save_staff(db, dict(form))
    if any(k in form for k in ("klinika", "investor_pct", "klinika_kontragent", "qarz_min", "moliya_oylik")):
        _save_shares(form, service())
    t = str(form.get("hisobot_vaqti") or "").strip()
    if barmoq._hm(t):
        db.set_meta("davomat_hisobot_vaqti", t)
    g = str(form.get("davomat_guruh") or "")
    if "davomat_guruh" in form:
        known = {r["chat_id"]: r["nomi"] for r in db.q("SELECT chat_id, nomi FROM bot_guruhlar")}
        if g.lstrip("-").isdigit() and int(g) in known:
            db.set_meta("davomat_guruh", g)
            db.set_meta("davomat_guruh_nomi", known[int(g)] or "")
        elif not g:
            db.set_meta("davomat_guruh", "")
    return RedirectResponse("/sozlamalar/xodimlar?xabar=" + quote("Saqlandi"), status_code=303)  # noqa


@app.post("/sozlamalar/xodimlar/uzish")
async def staff_unlink(request: Request, _=Depends(auth)):
    """Xodimning Telegram akkauntini uzish (keyin «Ulash» bilan yangi havola yuboriladi)."""
    from db import new_token
    db = sklad_routes.get_db()
    form = await request.form()
    u = db.one("SELECT person_id FROM qurilma_users WHERE serial=? AND user_id=?",
               (str(form.get("serial") or ""), str(form.get("user_id") or "")))
    if u and u["person_id"]:
        db.run("UPDATE people SET chat_id=NULL, token=? WHERE id=? AND is_owner=0", (new_token(), u["person_id"]))
    return RedirectResponse("/sozlamalar/xodimlar?xabar=" + quote("Telegram uzildi"), status_code=303)


@app.post("/sozlamalar/xodimlar/ulash")
async def staff_invite(request: Request, _=Depends(auth)):
    """Telegramga ulanmagan xodim: shaxsiy taklif havolasi (bot /start token) — xodim bossa, botga ulanadi."""
    from db import new_token
    db = sklad_routes.get_db()
    form = await request.form()
    serial, uid = str(form.get("serial") or ""), str(form.get("user_id") or "")
    u = db.one("SELECT * FROM qurilma_users WHERE serial=? AND user_id=?", (serial, uid))
    if not u:
        raise HTTPException(404, "Xodim topilmadi")
    p = db.one("SELECT * FROM people WHERE id=?", (u["person_id"],)) if u["person_id"] else None
    if p and p["chat_id"]:
        return RedirectResponse("/sozlamalar/xodimlar?xabar=" + quote("Allaqachon ulangan"), status_code=303)
    if not p:
        pid = db.run("INSERT INTO people(name, token) VALUES(?,?)", ((u["name"] or u["kontragent"] or f"№{uid}")[:80], new_token()))
        db.run("UPDATE qurilma_users SET person_id=? WHERE serial=? AND user_id=?", (pid, serial, uid))
    else:
        db.run("UPDATE people SET token=? WHERE id=?", (new_token(), p["id"]))   # har safar yangi, 1 kunlik havola
    return RedirectResponse(f"/sozlamalar/xodimlar?ulash={quote(serial + '|' + uid)}#u-{quote(uid)}", status_code=303)


@app.post("/barmoq-izi/shtraf/{fid}")
async def device_fine_paid(fid: int, request: Request, _=Depends(auth)):
    import barmoq
    form = await request.form()
    barmoq.set_paid(sklad_routes.get_db(), fid, form.get("tolandi") == "1")
    return RedirectResponse("/davomat", status_code=303)


@app.post("/barmoq-izi/yangi-kalit")
def device_new_key(_=Depends(auth)):
    import barmoq
    barmoq.new_token(sklad_routes.get_db())
    return RedirectResponse("/sozlamalar/xodimlar?xabar=" + quote("Yangi kalit yaratildi: agentning config.ini faylini almashtiring") + "#qurilma",
                            status_code=303)


@app.get("/barmoq-izi/config.ini")
def device_config(request: Request, _=Depends(auth)):
    import barmoq
    text = barmoq.config_ini(sklad_routes.get_db(), _public_url(request))
    return Response(text.replace("\n", "\r\n"), media_type="text/plain; charset=utf-8",
                    headers={"Content-Disposition": "attachment; filename=config.ini"})


@app.get("/barmoq-izi/agent.zip")
def device_agent_zip(request: Request, _=Depends(auth)):
    """O'rnatish to'plami: BidentDavomat.exe, config.ini (kalit bilan), ornatish.bat/ps1, o'chirish, qo'llanma."""
    import io
    import zipfile
    import barmoq
    base = Path(__file__).parent / "davomat_agent"
    exe = base / "dist" / "BidentDavomat.exe"
    if not exe.exists():
        raise HTTPException(404, "Agent hali yig'ilmagan (davomat_agent/dist/BidentDavomat.exe yo'q)")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.write(exe, "BidentDavomat/BidentDavomat.exe")
        for name in ("ornatish.bat", "ornatish.ps1", "ochirish.bat", "sinov.bat", "QOLLANMA.txt"):
            if (base / name).exists():
                z.writestr(f"BidentDavomat/{name}", (base / name).read_text(encoding="utf-8").replace("\r\n", "\n")
                           .replace("\n", "\r\n").encode("utf-8-sig" if name.endswith(".ps1") else "utf-8"))
        z.writestr("BidentDavomat/config.ini", barmoq.config_ini(sklad_routes.get_db(), _public_url(request))
                   .replace("\n", "\r\n"))
    return Response(buf.getvalue(), media_type="application/zip",
                    headers={"Content-Disposition": "attachment; filename=BidentDavomat.zip"})


@app.get("/sklad/tanish")
def sklad_tanish_page(request: Request, dan: str = "", gacha: str = "", _=Depends(auth)):
    """Sklad taxmini: tanlangan davrdagi bot yozuvlari bo'yicha sinov (hech narsa yozmaydi) va hozirgi holat."""
    import sklad_tanish
    from datetime import date as _date, timedelta as _td
    db = sklad_routes.get_db()
    gacha = gacha or _date.today().isoformat()
    dan = dan or (_date.fromisoformat(gacha) - _td(days=6)).isoformat()
    kat, al = sklad_tanish.katalog(db), sklad_tanish.aliases(db)
    test = []
    for r in db.q("""SELECT r.id, r.day, pe.name, r.text FROM reports r JOIN people pe ON pe.id=r.person_id
                     WHERE r.day BETWEEN ? AND ? AND COALESCE(r.text,'')<>'' ORDER BY r.day, r.id""", (dan, gacha)):
        for x in sklad_tanish.analyse(db, r["text"], kat, al):
            p = kat.by_id.get(x["product_id"]) if x["product_id"] else None
            test.append({"day": r["day"], "who": r["name"], **x, "pname": p["name"] if p else "", "unit": p["unit"] if p else "",
                         "alt": [kat.by_id[i]["name"] for i in x["nomzodlar"][1:4] if i in kat.by_id]})
    lines = db.q("""SELECT l.*, r.day, pe.name AS person, p.name AS pname, p.unit FROM report_lines l
                    JOIN reports r ON r.id=l.report_id JOIN people pe ON pe.id=r.person_id
                    LEFT JOIN products p ON p.id=l.product_id
                    WHERE l.holat IS NOT NULL ORDER BY r.day DESC, l.id DESC LIMIT 200""")
    return templates.TemplateResponse(request, "sklad_tanish.html", {
        "test": test, "lines": lines, "dan": dan, "gacha": gacha, "on": sklad_tanish.enabled(db),
        "holat_uz": sklad_tanish.HOLAT_UZ, "boshi": db.meta("sklad_nazorat_boshi") or "",
        "ai": bool(os.environ.get("ANTHROPIC_API_KEY")), "nalias": len(al), **nav("sozlamalar")})


@app.post("/signallar/tekshir")
def signals_check(_=Depends(auth)):
    import datchik
    db = sklad_routes.get_db()
    db.set_meta("datchik_synced", "")
    try:
        n = datchik.run_if_synced(db, sklad_routes.get_bot())
        msg = f"Tekshirildi: {n} ta yangi signal"
    except Exception as e:
        msg = f"Tekshirib bo'lmadi: {e}"
    return RedirectResponse(f"/signallar?xabar={quote(msg)}", status_code=303)


@app.get("/ishlar")
def done_work(request: Request, p: Period = Depends(get_period), _=Depends(auth)):
    groups = service().done_detail(p)
    return templates.TemplateResponse(request, "detail_done.html", {
        "groups": groups, "total": sum((g.total for g in groups), Decimal(0)), **nav("bosh"), **period_context(p)})


@app.get("/kassa")
def kassa(request: Request, p: Period = Depends(get_period), _=Depends(auth)):
    groups = service().kassa_detail(p)
    total = sum((g.total for g in groups), Decimal(0))
    return templates.TemplateResponse(request, "detail_kassa.html", {
        "split": _money_split(p, total),
        "groups": groups, "treating": service().treating_doctors(), "total": total,
        "currencies": len({g.extra for g in groups if g.extra}), **nav("bosh"), **period_context(p)})


def _money_split(p: Period, total: Decimal) -> dict:
    """Kassaga tushgan pul taqsimoti: klinika %, investor %, har shifokorga o'z foizi (to'lov kuni qabul qilgan
    shifokor, bo'lmasa kurator — «Shifokor oyligi» bilan bir xil), qolgani xarajatlar uchun."""
    svc = service()
    clinic_pct = Decimal(str(svc.percents.clinic_percent()))
    inv_name, inv_pct = svc.percents.investor()
    inv_pct = Decimal(str(inv_pct))
    q2 = lambda v: Decimal(v).quantize(Decimal("1"))  # noqa: E731
    rows = [("Klinika", clinic_pct, q2(total * clinic_pct / 100))]
    if inv_pct:
        rows.append((inv_name or "Investor", inv_pct, q2(total * inv_pct / 100)))
    doctors, unassigned, error = [], Decimal(0), ""
    conn = ichki.mirror()
    if conn is None:
        error = "Cliniccards nusxasi hali yuklanmagan — shifokor ulushlari Sozlamalar → 6 dan keyin chiqadi."
    else:
        from mcp_server import oylik
        try:
            res = oylik.compute(conn, p.start.isoformat(), p.end.isoformat(), links=svc.percents.salary_links())
            doctors = [(d["name"], Decimal(str(d["percent"])), q2(Decimal(str(d["ulush"]))), q2(Decimal(str(d["tushum"]))))
                       for d in res["doctors"]]
            unassigned = q2(Decimal(str(res["unassigned"]["tushum"])))
        except Exception as e:  # nusxa eski sxemada bo'lsa ham kassa sahifasi ochilaversin
            error = f"Shifokor ulushini hisoblab bo'lmadi: {e}"
        finally:
            conn.close()
    given = sum((r[2] for r in rows), Decimal(0)) + sum((d[2] for d in doctors), Decimal(0))
    return {"rows": rows, "doctors": doctors, "rest": total - given, "unassigned": unassigned, "error": error}


@app.get("/kassa/excel")
def kassa_receivers_excel(p: Period = Depends(get_period), qabul: str = "", _=Depends(auth)):
    """Kassaga tushgan pul — kim qabul qilgani bo'yicha Excel (`qabul` — bitta odam)."""
    from excel import receivers_xlsx
    data = receivers_xlsx(service().kassa_detail(p), p.label, qabul)
    label = re.sub(r"[^\w.\-]+", "_", qabul, flags=re.UNICODE).strip("_")
    name = f"kassa_qabul_{p.key}" + (f"_{label}" if label else "") + ".xlsx"
    return Response(data, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f'attachment; filename="kassa_qabul_{p.key}.xlsx"; '
                                                    f"filename*=UTF-8''{quote(name)}"})


@app.post("/kassa/shifokor")
def move_payment(patient_id: str = Form(...), at: str = Form(...), amount: str = Form(...), pay_id: str = Form(""),
                 doctor_id: str = Form(""), back: str = Form("/kassa"), _=Depends(auth)):
    """Eski xato: to'lovni boshqa shifokorga o'tkazish (doctor_id bo'sh — asl shifokorga qaytarish)."""
    from db import now
    db = sklad_routes.get_db()
    key = (patient_id.strip(), at.strip()[:16], amount.strip())
    if not all(key):
        raise HTTPException(400, "To'lov ma'lumoti to'liq emas")
    if doctor_id:
        if doctor_id not in service().treating_doctors():
            raise HTTPException(400, "Shifokor topilmadi")
        db.run("INSERT INTO payment_moves(patient_id, paid_at, amount, payment_id, doctor_id, created_at) "
               "VALUES(?,?,?,?,?,?) ON CONFLICT(patient_id, paid_at, amount) DO UPDATE SET "
               "doctor_id=excluded.doctor_id, payment_id=excluded.payment_id, created_at=excluded.created_at",
               (*key, pay_id.strip(), doctor_id, now()))
    else:
        db.run("DELETE FROM payment_moves WHERE patient_id=? AND paid_at=? AND amount=?", key)
    safe = back if back.startswith("/") and not back.startswith("//") else "/kassa"
    return RedirectResponse(safe, status_code=303)


@app.get("/klinika")
def clinic(request: Request, p: Period = Depends(get_period), _=Depends(auth)):
    o = service().overview(p, staff_salary(p), with_payments=False)
    return templates.TemplateResponse(request, "detail_clinic.html", {
        "o": o, "pct": o.clinic_pct, "groups": service().kassa_detail(p), **nav("bosh"), **period_context(p)})


@app.get("/xarajatlar")
def expenses(request: Request, p: Period = Depends(get_period), _=Depends(auth)):
    o = service().overview(p, staff_salary(p), with_payments=False)
    return templates.TemplateResponse(request, "detail_expenses.html", {"o": o, **nav("bosh"), **period_context(p)})


def invoice_report(request: Request, p: Period, groups: list[Group], section: str,
                   statements: dict[str, Statement] | None = None, **context):
    rows = [row for group in groups for row in group.rows]
    total = sum((row["amount"] for row in rows), Decimal(0))
    paid = (sum((statement.paid_total for statement in statements.values()), Decimal(0)) if statements is not None
            else sum((row["paid"] for row in rows), Decimal(0)))
    return templates.TemplateResponse(request, "detail_material.html", {
        "groups": groups, "rows": rows, "total": total, "paid": paid, "balance": paid - total,
        "statements": statements, "uzs_currencies": UZS_CURRENCIES, **context, **nav(section), **period_context(p)})


@app.get("/material")
def material(request: Request, p: Period = Depends(get_period), _=Depends(auth)):
    return invoice_report(request, p, service().material_detail(p), "bosh")


@app.get("/moliya")
def finance_invoices(request: Request, oy: str | None = None, dan: str | None = None, gacha: str | None = None,
                     oluvchi: str = "", _=Depends(auth)):
    svc = service()
    filtered = bool(oy or dan or gacha)
    history = svc.spending_history_period()
    p = get_period(oy, dan, gacha) if filtered else history
    source_period = Period(min(history.start, p.start), max(history.end, p.end))
    groups = svc.invoice_detail(source_period, all_recipients=True)
    payments_error = False
    try:
        payments = svc.counterparty_payments(source_period, groups, all_recipients=True)
    except CliniccardsError:
        payments = []
        payments_error = True
    full_history = p == source_period
    statements = statements_for_period(groups, payments, p, full_history)
    import moliya_toifa
    okeys = {moliya_toifa.key(n) for n in moliya_toifa.oylik_names(sklad_routes.get_db())}
    inv_name = svc.percents.investor()[0]
    if inv_name:
        okeys.add(moliya_toifa.key(inv_name))            # investor ham «Oylik» toifasida
    oylik_holat = {}
    conn = ichki.mirror()
    if conn is not None:
        try:
            import oylik_davr
            try:
                links = svc.percents.salary_links()
            except Exception:
                links = None
            db0 = sklad_routes.get_db()
            shares = [(db0.meta("klinika_kontragent"), svc.percents.clinic_percent()), (inv_name, svc.percents.investor()[1])]
            oylik_holat = {name_key(k): v for k, v in oylik_davr.holat(db0, conn, links, shares=shares).items()}
        except Exception as e:
            print("oylik davri:", e)
        finally:
            conn.close()
    groups_out = [statement.invoices for statement in statements.values()]
    # Toifa — kontragent bo'yicha: uning barcha schyot va to'lovlari bitta toifada (balans Cliniccards bilan bir xil)
    groups_by_key = {g.key: g for g in groups}
    rec_toifa = {key: moliya_toifa.of_recipient(st.invoices.name, groups_by_key.get(key), st.payments, okeys)
                 for key, st in statements.items()}
    totals = {t: {"schyot": Decimal(0), "tolangan": Decimal(0), "balans": Decimal(0)} for t in moliya_toifa.TOIFALAR}
    for key, st in statements.items():
        t = totals[rec_toifa[key]]
        t["schyot"] += st.invoices.total
        t["tolangan"] += st.paid_total
        t["balans"] += st.balance
    debt_total = -sum((st.balance for st in statements.values() if st.balance < 0), Decimal(0)) if full_history else None
    return invoice_report(request, p, groups_out, "moliya", okeys=okeys, toifa_totals=totals, debt_total=debt_total,
                          toifalar=moliya_toifa.TOIFALAR, rec_toifa=rec_toifa, odd_salary=moliya_toifa.odd_salary,
                          filtered=filtered, statements=statements, payments_error=payments_error,
                          full_history=full_history, selected_recipient=name_key(oluvchi), oylik_holat=oylik_holat)


@app.get("/moliya/tolovlar", include_in_schema=False)
def finance_payments(oluvchi: str = "", oy: str | None = None, dan: str | None = None,
                     gacha: str | None = None, _=Depends(auth)):
    params = [get_period(oy, dan, gacha).query] if oy or dan or gacha else []
    if oluvchi:
        params.append("oluvchi=" + quote(oluvchi))
    return RedirectResponse("/moliya" + ("?" + "&".join(params) if params else ""), status_code=303)


@app.get("/tolovlar")
def material_payments(request: Request, p: Period = Depends(get_period), _=Depends(auth)):
    payments = service().material_payment_report(p, with_invoices=True)
    old_debt_paid = sum((row.amount for row in payments.rows
                         if row.invoice_date and row.invoice_date < p.start.isoformat()), Decimal(0))
    return templates.TemplateResponse(request, "material_payments.html", {
        "payments": payments, "old_debt_paid": old_debt_paid, **nav("bosh"), **period_context(p)})


@app.get("/tolovlar/qarz")
def material_debts(request: Request, p: Period = Depends(get_period), _=Depends(auth)):
    groups = service().material_debts()
    return templates.TemplateResponse(request, "material_debts.html", {
        "groups": groups, "total": -sum((group.balance for group in groups), Decimal(0)),
        **nav("bosh"), **period_context(p)})


@app.get("/audit")
def audit(request: Request, p: Period = Depends(audit_period), _=Depends(auth)):
    svc = service()
    main, other = svc.audit_detail(p)
    kassa_total = svc.kassa_total(p)
    pct = Decimal(str(svc.percents.clinic_percent()))
    share = finance.clinic_share(kassa_total, pct)
    return templates.TemplateResponse(request, "audit.html", {
        "main": main, "sections": [*main.values(), *other], "pct": pct,
        "kassa_total": kassa_total, "share": share, "balance": share - main["clinic"].paid_total,
        **nav("audit"), **period_context(p)})


@app.get("/foyda")
def profit(request: Request, p: Period = Depends(get_period), _=Depends(auth)):
    o = service().overview(p, staff_salary(p))
    return templates.TemplateResponse(request, "profit.html", {
        "o": o, **nav("bosh"), **period_context(p)})


@app.get("/excel")
def excel(p: Period = Depends(get_period), shifokor: str | None = None, _=Depends(auth)):
    rep = service().month_report(p, with_kassa=shifokor is None)
    data = report_xlsx(rep, shifokor)
    doc = rep.doctor(shifokor) if shifokor else None
    label = re.sub(r"[^\w.\-]+", "_", doc.name if doc else (shifokor or ""), flags=re.UNICODE).strip("_")
    name = f"maosh_{p.key}" + (f"_{label}" if label else "") + ".xlsx"
    return Response(data, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f'attachment; filename="maosh_{p.key}.xlsx"; '
                                                    f"filename*=UTF-8''{quote(name)}"})


@app.get("/qarzdorlar")
def debts(request: Request, _=Depends(auth)):
    groups = service().debts()
    return templates.TemplateResponse(request, "debts.html", {"groups": groups, **nav("qarzdorlar")})


@app.get("/qanday-ishlaydi")
def how(request: Request, _=Depends(auth)):
    return templates.TemplateResponse(request, "how.html", {**nav("qanday")})


def _settings_doctors(svc) -> dict[str, str]:
    """Sozlamalarda ko'rinadigan shifokorlar: ish bajarganlar + Cliniccards'da «DOCTOR» rolidagilar."""
    from report import staff_name
    out = dict(svc.treating_doctors())
    for s in svc.staff():
        if str(s.get("role") or "").upper() == "DOCTOR":
            out.setdefault(str(s.get("doctor_id")), staff_name(s))
    return dict(sorted(out.items(), key=lambda x: x[1].lower()))


def _pct(value: str, what: str) -> float:
    try:
        v = float((value or "").replace(",", ".").replace("%", "").strip())
    except ValueError:
        raise HTTPException(400, f"{what}: foiz son bo'lishi kerak")
    if not 0 <= v <= 100:
        raise HTTPException(400, f"{what}: foiz 0 dan 100 gacha bo'lishi kerak")
    return v


def _sum(value: str) -> int:
    digits = re.sub(r"[^0-9]", "", value or "")
    return int(digits) if digits else 0


@app.get("/sozlamalar")
def settings_page(request: Request, _=Depends(auth)):
    svc = service()
    doctors_pct, _d = svc.percents.load()
    default = svc.percents.doctor_default()
    doctors = [{"id": i, "name": n, "pct": doctors_pct.get(i, default)} for i, n in _settings_doctors(svc).items()]
    sal_sups, sal_auto = _salary_counterparties(svc, doctors)
    manual = svc.percents.salary_links()
    for d in doctors:
        d["link"], d["auto"] = sal_auto.get(d["id"], ([], False))
        d["none"] = d["id"] in manual and not manual[d["id"]]
    db = sklad_routes.get_db()
    workers = db.q("SELECT * FROM workers WHERE active=1 ORDER BY full_name")
    people = db.q("SELECT * FROM people WHERE is_taker+is_checker+is_admin+is_attendance+is_super > 0 OR chat_id IS NOT NULL "
                  "ORDER BY chat_id IS NOT NULL, name")
    sups = db.q("SELECT * FROM suppliers ORDER BY chat_id IS NOT NULL, name")
    bot = sklad_routes.get_bot()
    admins = db.q("SELECT * FROM people WHERE is_admin=1 OR is_super=1 OR is_owner=1 ORDER BY is_owner DESC, name")
    for_admin = db.q("SELECT * FROM people WHERE chat_id IS NOT NULL AND is_super=0 AND is_admin=0 ORDER BY name")
    takers = db.q("SELECT * FROM people WHERE is_taker=1 ORDER BY name")
    for_taker = db.q("SELECT * FROM people WHERE chat_id IS NOT NULL AND is_taker=0 ORDER BY name")
    tgn = {a["tg_id"]: a for a in _tg_accounts(db)}
    new_link = None
    hv = request.query_params.get("havola", "")
    if hv.isdigit():
        x = db.one("SELECT * FROM people WHERE id=? AND chat_id IS NULL", (int(hv),))
        if x:
            new_link = {"name": x["name"], "link": bot.link(x["token"]) if bot else f"/start {x['token']}"}
    return templates.TemplateResponse(request, "settings.html", {
        "people": people, "sups": sups, "bot": bot, "admins": admins, "for_admin": for_admin, "takers": takers, "for_taker": for_taker, "tgn": tgn, "new_link": new_link,
        "owner": db.one("SELECT * FROM people WHERE is_owner=1"),
        "clinic_pct": svc.percents.clinic_percent(), "investor": svc.percents.investor(), "doctors": doctors, "workers": workers,
        "upd_m": yangilash.mirror_status(), "upd_a": yangilash.app_status(),
        "jurnal": db.q("SELECT * FROM yozuv_jurnali ORDER BY id DESC LIMIT 30"),
        "cc_staff": ichki.staff_list(),
        "tg_accounts": _tg_accounts(db), "tg_conflicts": tgusers.conflicts(db),
        "bot_people": db.q("SELECT id, name FROM people ORDER BY name"), "sal_sups": sal_sups,
        "att_time": db.meta("davomat_vaqti") or "12:00",
        "fiks_users": db.q("SELECT * FROM qurilma_users WHERE oylik_turi='fiks' ORDER BY guruh, name"),
        "qarz_min": db.meta("qarz_min") or "1000000", "qarz_kun": db.meta("qarz_kun") or "30",
        "oylik_names": "\n".join(__import__("moliya_toifa").oylik_names(db)),
        "sk_on": db.meta("sklad_tanish") == "1", "sk_times": db.meta("sklad_eslatma") or "12:00,18:00",
        "sk_from": db.meta("sklad_nazorat_boshi") or "",
        "ask_time": db.meta("sklad_vaqti") or os.environ.get("SKLAD_SOROV_VAQTI", "19:00"), **nav("sozlamalar")})


def _finance_ctx(svc, db) -> dict:
    """Ulushlar va shifokorlar foizi (Sozlamalar → Xodimlar sahifasining pastida)."""
    doctors_pct, _d = svc.percents.load()
    default = svc.percents.doctor_default()
    doctors = [{"id": i, "name": n, "pct": doctors_pct.get(i, default)} for i, n in _settings_doctors(svc).items()]
    sal_sups, sal_auto = _salary_counterparties(svc, doctors)
    manual = svc.percents.salary_links()
    for d in doctors:
        d["link"], d["auto"] = sal_auto.get(d["id"], ([], False))
        d["none"] = d["id"] in manual and not manual[d["id"]]
    return {"doctors": doctors, "sal_sups": sal_sups, "clinic_pct": svc.percents.clinic_percent(),
            "investor": svc.percents.investor(), "klinika_kontragent": db.meta("klinika_kontragent") or "",
            "qarz_min": db.meta("qarz_min") or "1000000", "qarz_kun": db.meta("qarz_kun") or "30",
            "oylik_names": "\n".join(__import__("moliya_toifa").oylik_names(db))}


def _salary_counterparties(svc, doctors) -> tuple[list[str], dict[str, tuple[list[str], bool]]]:
    """Sozlamalar: kontragentlar ro'yxati (nusxadan) va har shifokorning hozirgi oylik kontragenti (qo'lda yoki avto)."""
    conn = ichki.mirror()
    if conn is None:
        return [], {}
    from mcp_server import oylik
    try:
        sups = [r[0] for r in conn.execute("SELECT DISTINCT supplier FROM spendings WHERE coalesce(supplier,'')<>'' "
                                           "ORDER BY supplier").fetchall()]
        nm = oylik.names(conn)
        nm.update({d["id"]: d["name"] for d in doctors})
        links = oylik.salary_links(conn, nm, svc.percents.salary_links(), svc.percents.supplier_groups())
    except Exception:
        return [], {}
    finally:
        conn.close()
    return sups, {d: (v["names"], v["avto"]) for d, v in links.items()}


def _tg_accounts(db) -> list[dict]:
    ids = [r["tg_id"] for r in db.q("""SELECT tg_id FROM tg_users UNION SELECT chat_id FROM people WHERE chat_id IS NOT NULL
                                       UNION SELECT tg_id FROM bot_xabarlari""")]
    sup = {r["chat_id"] for r in db.q("SELECT chat_id FROM suppliers WHERE chat_id IS NOT NULL")}
    counts = {r["tg_id"]: r["n"] for r in db.q("SELECT tg_id, COUNT(*) AS n FROM bot_xabarlari GROUP BY tg_id")}
    out = []
    for i in ids:
        if i in sup:
            continue
        a = tgusers.identity(db, i)
        u = db.one("SELECT ism, ism_manba FROM tg_users WHERE tg_id=?", (i,))
        a["admin_ism"] = u["ism"] if u and u["ism_manba"] == "admin" else ""
        a["xabarlar"] = counts.get(i, 0)
        out.append(a)
    return sorted(out, key=lambda a: (a["oxirgi"] or "", a["tg_id"]), reverse=True)


# --- Claude (MCP) uchun ichki API: faqat 127.0.0.1 va ICHKI_KALIT bilan -----------------------------
def _client_or_none():
    token = os.environ.get("CLINICCARDS_TOKEN", "").strip()
    return service().client if token else None


@app.get("/ichki/bot-xabarlari")
def internal_bot_messages(request: Request, dan: str | None = None, gacha: str | None = None,
                          xodim: str | None = None, tur: str | None = None):
    ichki.check_internal(request)
    try:
        return ichki.bot_messages(sklad_routes.get_db(), dan, gacha, xodim, tur)
    except ichki.WriteError as e:
        return {"xato": str(e)}


@app.get("/ichki/jurnal")
def internal_journal(request: Request, limit: int = 50):
    ichki.check_internal(request)
    return {"rows": sklad_routes.get_db().q("SELECT * FROM yozuv_jurnali ORDER BY id DESC LIMIT ?", (min(limit, 500),))}


@app.get("/ichki/sklad")
def internal_sklad(request: Request, dan: str | None = None, gacha: str | None = None):
    ichki.check_internal(request)
    try:
        return ichki.sklad_status(sklad_routes.get_db(), dan, gacha)
    except ichki.WriteError as e:
        return {"xato": str(e)}


@app.get("/ichki/xodimlar")
def internal_staff(request: Request):
    ichki.check_internal(request)
    return ichki.staff_overview(sklad_routes.get_db())


@app.get("/ichki/sxema")
def internal_schema(request: Request):
    ichki.check_internal(request)
    return ichki.app_schema(sklad_routes.get_db())


@app.post("/ichki/sorov")
async def internal_select(request: Request):
    """Faqat o'qish: SELECT. Hech narsa yozmaydi."""
    ichki.check_internal(request)
    body = await request.json()
    try:
        return ichki.app_select(sklad_routes.get_db(), body.get("sql"))
    except ichki.WriteError as e:
        return {"xato": str(e)}


@app.post("/ichki/tushum-tasdiq")
async def internal_confirm(request: Request):
    ichki.check_internal(request)
    body = await request.json()
    try:
        return ichki.confirm_revenue(sklad_routes.get_db(), body.get("sana"), body.get("summa"), body.get("kim"), "claude")
    except ichki.WriteError as e:
        return {"xato": str(e)}


@app.post("/ichki/qabul-holati")
async def internal_visit(request: Request):
    ichki.check_internal(request)
    body = await request.json()
    try:
        return ichki.mark_visit(sklad_routes.get_db(), _client_or_none(), body.get("qabul_id"), body.get("holat"),
                                body.get("kim"), "claude")
    except ichki.WriteError as e:
        return {"xato": str(e)}


@app.post("/ichki/mahsulot-rasm")
async def internal_photo(request: Request):
    import sklad_mini
    ichki.check_internal(request)
    body = await request.json()
    try:
        return sklad_mini.set_photo(sklad_routes.get_db(), str(body.get("product_id") or ""), body.get("url"), body.get("kim"),
                                    b64=body.get("base64"))
    except sklad_mini.PhotoError as e:
        return {"xato": str(e)}


@app.post("/jurnal/{jid}/bekor")
def journal_undo(jid: int, user: str = Depends(auth)):
    try:
        msg = ichki.undo(sklad_routes.get_db(), _client_or_none(), jid, f"{user} (veb)")
    except ichki.WriteError as e:
        msg = f"Xato: {e}"
    return RedirectResponse(f"/sozlamalar?xabar={quote(msg)}#jurnal", status_code=303)


# --- Shifokor oyligi: to'lov kuni qabul qilgan shifokor (bo'lmasa kurator) bo'yicha, Cliniccards ko'zgusidan ---------
def _pay_period(dan: str | None, gacha: str | None) -> tuple[str, str]:
    from db import TZ
    t = datetime.now(TZ).date()
    try:
        a = date.fromisoformat(dan) if dan else t.replace(day=1)
        b = date.fromisoformat(gacha) if gacha else t
    except ValueError:
        raise HTTPException(400, "Sana YYYY-MM-DD ko'rinishida bo'lsin")
    return (min(a, b).isoformat(), max(a, b).isoformat())


def _salary_links() -> dict[str, list[str]] | None:
    """Sozlamalardagi shifokor ↔ oylik kontragenti (dastur sozlanmagan bo'lsa — nusxadagi nusxasi)."""
    try:
        return service().percents.salary_links()
    except Exception:
        return None


def _supplier_groups() -> dict[str, str] | None:
    """Sozlamalardagi kontragent guruhlari (dastur sozlanmagan bo'lsa — nusxadagi nusxasi)."""
    try:
        return service().percents.supplier_groups()
    except Exception:
        return None


def _added_to_salary() -> set[str]:
    """«Oylikka qo'shildi» deb belgilangan orqa sanali to'lovlar (to'lov id lari)."""
    try:
        return {r["kalit"] for r in sklad_routes.get_db().q(
            "SELECT kalit FROM signallar WHERE tur IN ('orqa_sana','oylik_haftasi') AND oylikka=1")}
    except Exception:
        return set()


def _doctor_pay(dan, gacha):
    from mcp_server import oylik
    a, b = _pay_period(dan, gacha)
    conn = ichki.mirror()
    if conn is None:
        return a, b, None
    try:
        return a, b, oylik.compute(conn, a, b, links=_salary_links(), done=_added_to_salary(), groups=_supplier_groups())
    finally:
        conn.close()


@app.get("/oylik")
def doctor_pay_page(request: Request, dan: str | None = None, gacha: str | None = None, _=Depends(auth)):
    a, b, res = _doctor_pay(dan, gacha)
    return templates.TemplateResponse(request, "doctor_pay.html", {
        "dan": a, "gacha": b, "res": res, "upd": yangilash.mirror_status(), **nav("shifokorlar")})


@app.get("/oylik/excel")
def doctor_pay_excel(dan: str | None = None, gacha: str | None = None, _=Depends(auth)):
    from excel import doctor_pay_xlsx
    a, b, res = _doctor_pay(dan, gacha)
    if res is None:
        raise HTTPException(503, "Cliniccards ma'lumoti hali yuklanmagan (Sozlamalar → Yangilash)")
    label = f"{a[8:10]}.{a[5:7]}.{a[:4]} – {b[8:10]}.{b[5:7]}.{b[:4]}"
    return Response(doctor_pay_xlsx(res, label),
                    media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f'attachment; filename="Shifokor_oyligi_{a}_{b}.xlsx"'})


@app.post("/yangilash/malumot")
def update_mirror(turi: str = Form("tez"), _=Depends(auth)):
    msg = yangilash.start_mirror("toliq" if turi == "toliq" else "tez")
    return RedirectResponse(f"/sozlamalar?xabar={quote(msg)}#yangilash", status_code=303)


@app.post("/yangilash/dastur")
def update_app(_=Depends(auth)):
    msg = yangilash.request_app_update()
    return RedirectResponse(f"/sozlamalar?xabar={quote(msg)}#yangilash", status_code=303)


def _save_shares(form, svc) -> None:
    """Klinika va investor ulushi (foiz + kontragent), shifokorlar foizi, moliya toifalari — Xodimlar sahifasidan."""
    db = sklad_routes.get_db()
    if "klinika" in form or any(k.startswith("doc_") for k in form.keys()):   # ulushlar (Xodimlar sahifasida)
        clinic = _pct(form.get("klinika", ""), "Klinika ulushi") if "klinika" in form else svc.percents.clinic_percent()
        doctors_pct, _d = svc.percents.load()
        for key, value in form.items():
            if key.startswith("doc_"):
                doctors_pct[key[4:]] = _pct(value, "Shifokor foizi")
        inv_name0, inv_pct0 = svc.percents.investor()
        inv_pct = _pct(form.get("investor_pct", "0") or "0", "Investor ulushi") if "investor_pct" in form else inv_pct0
        if clinic + inv_pct + max(doctors_pct.values(), default=0) > 100:
            raise HTTPException(400, "Klinika, investor va shifokor foizi birga 100% dan oshmasin")
        svc.percents.save(doctors_pct, svc.percents.doctor_default(), clinic=clinic)
        svc.percents.save_investor(str(form.get("investor_name", inv_name0)) if "investor_name" in form else inv_name0, inv_pct)
        if "klinika_kontragent" in form:
            sklad_routes.get_db().set_meta("klinika_kontragent", str(form.get("klinika_kontragent") or "").strip()[:120])
    if "qarz_min" in form:      # 8-signal «Katta qarz» chegaralari
        qmin, qkun = _sum(form.get("qarz_min", "")), _sum(form.get("qarz_kun", ""))
        if qmin < 0 or not 1 <= qkun <= 3650:
            raise HTTPException(400, "Katta qarz: summa 0 dan, kunlar 1 dan 3650 gacha bo'lsin")
        db.set_meta("qarz_min", str(int(qmin)))
        db.set_meta("qarz_kun", str(int(qkun)))
    if "moliya_oylik" in form:  # Moliya → «Oylik» toifasidagi oluvchilar
        names = [x.strip() for x in str(form.get("moliya_oylik") or "").splitlines() if x.strip()]
        db.set_meta("moliya_oylik", "\n".join(names[:50]))


@app.post("/sozlamalar")
async def settings_save(request: Request, _=Depends(auth)):
    form = await request.form()
    svc = service()
    _save_shares(form, svc)
    if any(k.startswith("oylik_") for k in form.keys()):
        links = svc.percents.salary_links()
        for key in form.keys():
            if key.startswith("oylik_"):
                did, val = key[6:], str(form.get(key, "")).strip()
                if val == "avto":
                    links.pop(did, None)               # avtomatik aniqlansin
                elif val == "-":
                    links[did] = []                    # oylik kontragenti yo'q (faqat xodim sifatida)
                elif val:
                    links[did] = [val]
        svc.percents.save_salary_links(links)
    db = sklad_routes.get_db()
    from db import now
    times = {}
    for key in ("davomat_vaqti", "sklad_vaqti"):
        v = str(form.get(key, "")).strip()[:5]
        if v:
            if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", v):
                raise HTTPException(400, "Vaqt HH:MM ko'rinishida bo'lsin (masalan 12:00)")
            times[key] = v
    for key, v in times.items():
        db.set_meta(key, v)
    if "sklad_tanish_f" in form:  # sklad: taxmin va spisaniye nazorati
        times_sk = [t.strip() for t in str(form.get("sklad_eslatma", "") or "12:00,18:00").split(",") if t.strip()]
        if not times_sk or any(not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", t) for t in times_sk):
            raise HTTPException(400, "Sklad eslatma vaqtlari HH:MM, vergul bilan (masalan 12:00,18:00)")
        db.set_meta("sklad_eslatma", ",".join(sorted(times_sk)))
        on = str(form.get("sklad_tanish", "")) == "1"
        if on and not db.meta("sklad_nazorat_boshi"):
            from db import today as _today
            db.set_meta("sklad_nazorat_boshi", _today())
        db.set_meta("sklad_tanish", "1" if on else "0")
    with db.tx():
        for key, value in form.items():
            if key.startswith("w_daily_"):
                wid = int(key[8:])
                db.conn.execute("UPDATE workers SET daily_rate=?, extra_rate=? WHERE id=?",
                                (_sum(value), _sum(form.get(f"w_extra_{wid}", "")), wid))
        for key, value in form.items():          # Moliya → fiks oylik (Xodimlar bilan bir xil maydon)
            if key.startswith("fiks::") and key.count("::") == 2:
                _, serial, uid = key.split("::")
                db.conn.execute("UPDATE qurilma_users SET fiks_oylik=? WHERE serial=? AND user_id=?",
                                (max(0, int(_sum(value))), serial, uid))
        owner_name = str(form.get("owner_name", "")).strip()
        if owner_name:
            from db import new_token
            if db.conn.execute("SELECT 1 FROM people WHERE is_owner=1").fetchone():
                db.conn.execute("UPDATE people SET name=?, is_admin=1 WHERE is_owner=1", (owner_name,))
            else:
                db.conn.execute("INSERT INTO people(name, is_admin, is_super, is_owner, token) VALUES(?,1,1,1,?)",
                                (owner_name, new_token()))
        for key, value in form.items():
            if key.startswith("tgname_") and key[7:].lstrip("-").isdigit():
                tg = int(key[7:])
                u = db.conn.execute("SELECT ism, ism_manba FROM tg_users WHERE tg_id=?", (tg,)).fetchone()
                cur = u[0] if u and u[1] == "admin" else ""
                if " ".join(str(value).split()) != cur:
                    if str(value).strip():
                        tgusers.set_name(db, tg, str(value), "admin")
                    elif u and u[1] == "admin":
                        tgusers.set_name(db, tg, "", "")
            elif key.startswith("tgperson_") and key[9:].lstrip("-").isdigit():
                tg = int(key[9:])
                cur = tgusers.person_of(db, tg)
                many = db.conn.execute("SELECT COUNT(*) FROM people WHERE chat_id=?", (tg,)).fetchone()[0] > 1
                if str(cur["id"] if cur else "") != str(value) or many:
                    tgusers.link_person(db, tg, int(value) if str(value).isdigit() else None)
        for key, value in form.items():
            if key.startswith("tgstaff_") and key[8:].lstrip("-").isdigit():
                tg = int(key[8:])
                cur = db.conn.execute("SELECT staff_id FROM tg_staff WHERE tg_id=?", (tg,)).fetchone()
                if (cur[0] if cur else "") != str(value):
                    ichki.link_staff(db, tg, str(value))
        name = str(form.get("new_name", "")).strip()
        if name:
            db.conn.execute("INSERT INTO workers(full_name, position, daily_rate, extra_rate, active, created_at) "
                            "VALUES(?,?,?,?,1,?)", (name, "Hamshira", _sum(form.get("new_daily", "")),
                                                    _sum(form.get("new_extra", "")), now()))
    back = "/sozlamalar/xodimlar" if form.get("back") == "xodimlar" else "/sozlamalar"
    return RedirectResponse(back + "?xabar=Saqlandi" + ("#ulushlar" if back.endswith("xodimlar") else ""), status_code=303)


@app.post("/sozlamalar/admin/qosh")
async def admin_add(request: Request, _=Depends(auth)):
    """Yangi admin: ulangan Telegram akkauntlardan biri (o'sha odam — masalan shifokor — admin ham bo'ladi) yoki
    ism bilan yangi odam (bir martalik taklif havolasi beriladi)."""
    from db import new_token
    db = sklad_routes.get_db()
    form = await request.form()
    name = " ".join(str(form.get("ism") or "").split())[:80]
    pid = str(form.get("person") or "")
    if pid.isdigit() and db.one("SELECT 1 FROM people WHERE id=? AND chat_id IS NOT NULL", (int(pid),)):
        db.run("UPDATE people SET is_admin=1, is_super=1 WHERE id=?", (int(pid),))
        if name:
            db.run("UPDATE people SET name=? WHERE id=? AND is_owner=0", (name, int(pid)))
        return RedirectResponse("/sozlamalar?xabar=" + quote("Admin qo'shildi") + "#bot", status_code=303)
    if not name:
        raise HTTPException(400, "Ism yozing yoki ulangan Telegram akkauntni tanlang")
    new = db.run("INSERT INTO people(name, is_admin, is_super, token) VALUES(?,1,1,?)", (name, new_token()))
    return RedirectResponse(f"/sozlamalar?havola={new}#bot", status_code=303)


@app.post("/sozlamalar/sklad/qosh")
async def taker_add(request: Request, _=Depends(auth)):
    """Sklad so'rovini oladigan xodim: botga ulangan odamlardan biri."""
    db = sklad_routes.get_db()
    pid = str((await request.form()).get("person") or "")
    p = db.one("SELECT * FROM people WHERE id=? AND chat_id IS NOT NULL", (int(pid),)) if pid.isdigit() else None
    if not p:
        raise HTTPException(400, "Botga ulangan xodimni tanlang")
    db.run("UPDATE people SET is_taker=1 WHERE id=?", (p["id"],))
    b = sklad_routes.get_bot()
    if b:
        b.taker_button(p["chat_id"], True)
    return RedirectResponse("/sozlamalar?xabar=" + quote(f"{p['name']} sklad so'roviga qo'shildi") + "#bot", status_code=303)


@app.post("/sozlamalar/sklad/{pid}/olib")
def taker_remove(pid: int, _=Depends(auth)):
    db = sklad_routes.get_db()
    p = db.one("SELECT * FROM people WHERE id=?", (pid,))
    db.run("UPDATE people SET is_taker=0 WHERE id=?", (pid,))
    b = sklad_routes.get_bot()
    if b and p and p["chat_id"] and p["is_taker"]:
        b.taker_button(p["chat_id"], False)
    return RedirectResponse("/sozlamalar?xabar=" + quote("Olib tashlandi") + "#bot", status_code=303)


@app.post("/sozlamalar/sklad/hozir")
def taker_ask_now(_=Depends(auth)):
    """Sklad so'rovini ro'yxatdagi xodimlarga hozir yuborish."""
    b = sklad_routes.get_bot()
    if not b:
        raise HTTPException(400, "Bot ishlamayapti")
    n = b.ask_takers(force=True)
    return RedirectResponse("/sozlamalar?xabar=" + quote(f"Sklad so'rovi {n} ta xodimga yuborildi") + "#bot", status_code=303)


@app.post("/sozlamalar/admin/{pid}/havola")
def admin_invite(pid: int, _=Depends(auth)):
    """Ulanmagan admin uchun yangi bir martalik (1 kunlik) havola."""
    from db import new_token
    db = sklad_routes.get_db()
    db.run("UPDATE people SET token=? WHERE id=? AND chat_id IS NULL", (new_token(), pid))
    return RedirectResponse(f"/sozlamalar?havola={pid}#bot", status_code=303)


@app.post("/sozlamalar/admin/{pid}/olib")
def admin_remove(pid: int, _=Depends(auth)):
    db = sklad_routes.get_db()
    db.run("UPDATE people SET is_admin=0, is_super=0 WHERE id=? AND is_owner=0", (pid,))
    return RedirectResponse("/sozlamalar?xabar=" + quote("Adminlikdan olindi") + "#bot", status_code=303)


import sklad_routes  # noqa: E402

sklad_routes.setup(app, templates, auth, service)

import staff_routes  # noqa: E402

staff_routes.setup(app, templates, auth, get_period, period_context)

import salary_routes  # noqa: E402

salary_routes.setup(app, templates, auth, service, get_period, period_context)


@app.post("/yangilash")
def refresh(request: Request, _=Depends(auth)):
    service().clear_cache()
    ref = urlsplit(request.headers.get("referer") or "")
    target = ref.path + (f"?{ref.query}" if ref.query else "") if ref.path.startswith("/") else "/"
    return RedirectResponse(target, status_code=303)
