"""Veb-sahifa: bosh ekran, shifokorlar, sklad, hamshiralar, Telegram bot.

Ishga tushirish:  uvicorn app:app --host 0.0.0.0 --port 8090
"""
from __future__ import annotations

import os
import re
import threading
from calendar import monthrange
from datetime import date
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
    return templates.TemplateResponse(request, "index.html", {"o": o, **nav("bosh"), **period_context(p)})


@app.get("/ishlar")
def done_work(request: Request, p: Period = Depends(get_period), _=Depends(auth)):
    groups = service().done_detail(p)
    return templates.TemplateResponse(request, "detail_done.html", {
        "groups": groups, "total": sum((g.total for g in groups), Decimal(0)), **nav("bosh"), **period_context(p)})


@app.get("/kassa")
def kassa(request: Request, p: Period = Depends(get_period), _=Depends(auth)):
    groups = service().kassa_detail(p)
    return templates.TemplateResponse(request, "detail_kassa.html", {
        "groups": groups, "treating": service().treating_doctors(), "total": sum((g.total for g in groups), Decimal(0)),
        "currencies": len({g.extra for g in groups if g.extra}), **nav("bosh"), **period_context(p)})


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
        "o": o, "pct": finance.CLINIC_PCT, "groups": service().kassa_detail(p), **nav("bosh"), **period_context(p)})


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
    groups = svc.invoice_detail(source_period)
    payments_error = False
    try:
        payments = svc.counterparty_payments(source_period, groups)
    except CliniccardsError:
        payments = []
        payments_error = True
    full_history = p == source_period
    statements = statements_for_period(groups, payments, p, full_history)
    return invoice_report(request, p, [statement.invoices for statement in statements.values()], "moliya",
                          filtered=filtered, statements=statements, payments_error=payments_error,
                          full_history=full_history, selected_recipient=name_key(oluvchi))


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
    share = finance.clinic_share(kassa_total)
    return templates.TemplateResponse(request, "audit.html", {
        "main": main, "sections": [*main.values(), *other], "pct": finance.CLINIC_PCT,
        "kassa_total": kassa_total, "share": share, "balance": share - main["clinic"].paid_total,
        **nav("audit"), **period_context(p)})


@app.get("/foyda")
def profit(request: Request, p: Period = Depends(get_period), _=Depends(auth)):
    o = service().overview(p, staff_salary(p))
    return templates.TemplateResponse(request, "profit.html", {
        "o": o, "budget_pct": finance.EXPENSE_BUDGET_PCT, **nav("bosh"), **period_context(p)})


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


@app.get("/sozlamalar")
def settings_page(_=Depends(auth)):
    # Foizlar o'zgarmas (klinika 20%, shifokorlar 25%) — sozlama sahifasi yo'q
    return RedirectResponse("/", status_code=303)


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
