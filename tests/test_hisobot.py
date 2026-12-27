"""Soxta Cliniccards API bilan sinovlar (haqiqiy kalit kerak emas)."""
import json
import sys
from decimal import Decimal
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from client import CliniccardsClient, CliniccardsError, RateLimiter  # noqa: E402
from report import Period, build_report, month_ranges, parse_month  # noqa: E402
from service import Percents, Service  # noqa: E402
from datetime import date  # noqa: E402

STAFF = [
    {"doctor_id": "501", "lastname": "Karimova", "firstname": "madina", "role": "DOCTOR"},
    {"doctor_id": "502", "lastname": "Aliyev", "firstname": "Bobur", "role": "DOCTOR"},
]
ITEMS = {
    "DONE": [],
    "INVOICED": [
        # madina: oktyabrda qilingan ish, to'lov noyabrda (xulosadagi tekshiruv)
        {"plan_item_id": "1", "patient_id": "900", "name": "Plomba", "price_with_discount": "500000",
         "done_by_doctor_id": "501", "marked_done_date": "2026-10-20 00:00:00", "paid": "500000",
         "payments": [{"date": "2026-11-03 10:00:00", "amount": 500000, "payment_id": 1}]},
        # Bobur: martda breket, har oy to'lov; noyabrdagisi hisobga kiradi
        {"plan_item_id": "2", "patient_id": "901", "name": "Breket", "price_with_discount": "10000000",
         "done_by_doctor_id": "502", "marked_done_date": "2026-03-10 00:00:00", "paid": "9000000",
         "payments": [{"date": "2026-10-05 12:00:00", "amount": "1000000", "payment_id": 2},
                      {"date": "2026-11-05 12:00:00", "amount": "1000000", "payment_id": 3}]},
        # Shifokor belgilanmagan ish
        {"plan_item_id": "3", "patient_id": "900", "name": "Rentgen", "price_with_discount": "50000",
         "done_by_doctor_id": None, "marked_done_date": "2026-11-01 00:00:00", "paid": "50000",
         "payments": [{"date": "2026-11-01 09:00:00", "amount": 50000, "payment_id": 4}]},
        # 2017-yilgi eski ish, to'lov 2026-noyabrda: butun davr bo'yicha qidirilgani uchun topilishi kerak
        {"plan_item_id": "5", "patient_id": "901", "name": "Protez", "price_with_discount": "300000",
         "done_by_doctor_id": "503", "done_by": "Eski Shifokor", "marked_done_date": "2017-05-10 00:00:00",
         "paid": "300000", "payments": [{"date": "2026-11-10 10:00:00", "amount": 300000, "payment_id": 5}]},
        # pul tushmagan ish — hisobotda chiqmasligi kerak
        {"plan_item_id": "4", "patient_id": "901", "name": "Konsultatsiya", "price_with_discount": "100000",
         "done_by_doctor_id": "501", "marked_done_date": "2026-11-02 00:00:00", "paid": "0", "payments": None},
    ],
}
PATIENTS = {"900": {"patient_id": "900", "lastname": "Usmonov", "firstname": "Akmal"},
            "901": {"patient_id": "901", "lastname": "Rasulova", "firstname": "Dilnoza"}}


def fake_api(request: httpx.Request) -> httpx.Response:
    assert request.headers["Token"] == "test-token"
    path = request.url.path.removeprefix("/api")
    ok = lambda data: httpx.Response(200, json={"data": data, "result": "success", "error": None})  # noqa: E731
    if path == "/staff":
        return ok(STAFF)
    if path.startswith("/planItems/"):
        status = path.split("/")[2]
        # haqiqiy API kabi: ish sanasi so'rov oralig'iga tushgan ishlarni qaytaramiz
        frm, to = request.url.params["from"], request.url.params["to"]
        return ok([it for it in ITEMS[status] if frm <= it["marked_done_date"][:10] <= to])
    if path.startswith("/patients/"):
        return ok([PATIENTS[i] for i in path.split("/")[2].split(",") if i in PATIENTS])
    if path == "/spendings/":
        return ok([
            {"id": "1", "amount": "400000", "paid": "400000", "payment_status": "Paid", "date_issued": "2026-11-02",
             "supplier": {"id": 1, "name": "Dental Market"}, "spendings_category": {"id": 10, "name": "Materiallar"},
             "spendings_subcategory": {"id": 11, "name": "Plomba materiali"}, "note": ""},
            {"id": "2", "amount": "600000", "paid": "600000", "payment_status": "Paid", "date_issued": "2026-11-05",
             "supplier": None, "spendings_category": {"id": 20, "name": "Ijara"},
             "spendings_subcategory": {"id": 21, "name": "Bino ijarasi"}, "note": "noyabr"},
            {"id": "3", "amount": "-100000", "paid": "-100000", "payment_status": "Paid", "date_issued": "2026-11-06",
             "supplier": {"id": 1, "name": "Dental Market"}, "spendings_category": {"id": 10, "name": "Materiallar"},
             "spendings_subcategory": {"id": 11, "name": "Plomba materiali"}, "note": "qaytarildi"},
        ])
    if path == "/cash-flow-operations":
        return ok([
            {"type": "SPENDING", "date_issued": "11.02.2026", "amount": "400000", "currency": "UZS",
             "supplier": "Dental Market", "spendings_category": "Materiallar"},
            {"type": "SPENDING", "date_issued": "11.05.2026", "amount": "600000", "currency": "UZS",
             "spendings_category": "Ijara"},
            {"type": "MONEYBACK", "date_issued": "11.06.2026", "amount": "100000", "currency": "UZS",
             "supplier": "Dental Market", "spendings_category": "Materiallar"},
        ])
    if path == "/payments":
        desk = {"id": "1", "name": "Naqd so&#39;m", "currency": "UZS"}
        card = {"id": "2", "name": "Terminal", "currency": "UZS"}
        return ok([{"amount": "500000", "patient_id": "900", "date": "2026-11-03 10:00:00", "cash_desk": desk, "cash_desk_id": "1",
                    "created_by": "Havoxon"},
                   {"amount": "1000000", "patient_id": "901", "date": "2026-11-05 12:00:00", "cash_desk": card, "cash_desk_id": "2",
                    "created_by": "Dilnoza"},
                   {"amount": "50000", "patient_id": "900", "date": "2026-11-01 09:00:00", "cash_desk": desk, "cash_desk_id": "1"},
                   {"amount": "200000", "patient_id": "900", "date": "2026-11-07 09:00:00", "cash_desk": desk, "cash_desk_id": "1"},
                   {"amount": "300000", "patient_id": "901", "date": "2026-11-10 10:00:00", "cash_desk": card, "cash_desk_id": "2"}])
    return httpx.Response(404, json={"data": None, "result": "fail", "error": "not found"})


@pytest.fixture
def svc(tmp_path):
    client = CliniccardsClient("test-token", base_url="https://cliniccards.test/api",
                               transport=httpx.MockTransport(fake_api), limiter=RateLimiter(1000, 1))
    p = Percents(tmp_path / "foizlar.json")
    p.save({"501": 25, "502": 25})
    return Service(client, p, start_date=date(2015, 1, 1))


def test_madina_november(svc):
    rep = svc.month_report("2026-11")
    m = rep.doctor("501")
    assert m.total == Decimal("500000")
    assert m.salary == Decimal("125000")
    assert [r.work for r in m.rows] == ["Plomba"]  # pul tushmagan konsultatsiya chiqmaydi
    assert m.rows[0].patient == "Usmonov Akmal"


def test_october_has_no_madina_salary(svc):
    rep = svc.month_report("2026-10")
    assert rep.doctor("501") is None
    assert rep.doctor("502").total == Decimal("1000000")


def test_installments_and_unassigned(svc):
    rep = svc.month_report("2026-11")
    assert rep.doctor("502").total == Decimal("1000000")
    assert rep.doctor("502").salary == Decimal("250000")  # o'zgarmas 25%
    assert rep.doctor("0").total == Decimal("50000")
    assert rep.doctor("0").salary == 0
    assert rep.doctors[-1].doctor_id == "0"
    assert rep.total == Decimal("1850000")
    assert rep.kassa_total == Decimal("2050000")
    assert rep.difference == Decimal("200000")


def test_debts(svc):
    groups = svc.debts("2026-11")
    left = {doc: sum(d.left for d in items) for doc, _, items in groups}
    assert left == {"502": Decimal("1000000"), "501": Decimal("100000")}


def test_duplicates_counted_once():
    item = ITEMS["INVOICED"][0]
    rep = build_report([item, dict(item)], "2026-11", STAFF, {"501": 25}, {})
    assert rep.doctor("501").total == Decimal("500000")


def test_month_ranges_cover_period():
    start, end = date(2024, 11, 1), date(2026, 11, 30)
    ranges = month_ranges(start, end)
    assert ranges[0][0] == start and ranges[-1][1] == end
    for (a, b), (c, _) in zip(ranges, ranges[1:]):
        assert (c - b).days == 1
    assert parse_month("2026-02") == (date(2026, 2, 1), date(2026, 2, 28))


def test_api_fail_raises():
    client = CliniccardsClient("test-token", base_url="https://cliniccards.test/api",
                               transport=httpx.MockTransport(fake_api), limiter=RateLimiter(1000, 1))
    with pytest.raises(CliniccardsError):
        client.get("/nomalum")


def test_excel(svc):
    from excel import report_xlsx
    from openpyxl import load_workbook
    import io
    wb = load_workbook(io.BytesIO(report_xlsx(svc.month_report("2026-11"))))
    assert wb.sheetnames[0] == "Jami" and len(wb.sheetnames) == 5


def _client(svc, monkeypatch):
    monkeypatch.setenv("HISOBOT_PAROL", "maxfiy")
    monkeypatch.setenv("HISOBOT_LOGIN", "admin")
    import app as webapp
    from fastapi.testclient import TestClient
    monkeypatch.setattr(webapp, "_service", svc)
    monkeypatch.setattr(webapp, "attempts", __import__("auth").Attempts())
    import sklad_routes
    from db import DB
    monkeypatch.setitem(sklad_routes._state, "db", DB(":memory:"))
    return TestClient(webapp.app)


def test_login_flow(svc, monkeypatch):
    c = _client(svc, monkeypatch)
    r = c.get("/shifokor/501?oy=2026-11", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/login?next=")
    r = c.get("/login")
    assert r.status_code == 200 and "Kirish" in r.text and "WWW-Authenticate" not in r.headers
    r = c.post("/login", data={"login": "admin", "parol": "xato", "next": "/"})
    assert r.status_code == 401 and "noto&#39;g&#39;ri" in r.text
    r = c.post("/login", data={"login": "admin", "parol": "maxfiy", "next": "/shifokor/501?oy=2026-11"},
               follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/shifokor/501?oy=2026-11"
    assert "httponly" in r.headers["set-cookie"].lower()
    r = c.get("/shifokor/501?oy=2026-11")   # alohida sahifa yo'q: jadvalda o'sha qator ochiladi
    assert "Karimova madina" in r.text and 'data-sub="501" >' in r.text.replace("  ", " ")
    c.post("/logout")
    assert c.get("/", follow_redirects=False).status_code == 303


def test_login_open_redirect_and_bruteforce(svc, monkeypatch):
    c = _client(svc, monkeypatch)
    r = c.post("/login", data={"login": "admin", "parol": "maxfiy", "next": "//evil.com"}, follow_redirects=False)
    assert r.headers["location"] == "/"
    c.cookies.clear()
    for _ in range(5):
        c.post("/login", data={"login": "admin", "parol": "xato"})
    r = c.post("/login", data={"login": "admin", "parol": "maxfiy"})
    assert r.status_code == 429


def test_forged_cookie_rejected(svc, monkeypatch):
    import auth
    c = _client(svc, monkeypatch)
    c.cookies.set(auth.COOKIE, "admin|9999999999|deadbeef")
    assert c.get("/", follow_redirects=False).status_code == 303


def test_web(svc, tmp_path, monkeypatch):
    c = _client(svc, monkeypatch)
    c.post("/login", data={"login": "admin", "parol": "maxfiy"})
    r = c.get("/shifokorlar?oy=2026-11")
    assert r.status_code == 200 and "125 000" in r.text and "Chiqish" in r.text
    r = c.get("/shifokor/501?oy=2026-11", follow_redirects=False)
    assert r.headers["location"] == "/shifokorlar?oy=2026-11&ochiq=501#d-501"
    assert c.get("/excel?oy=2026-11&shifokor=501").content[:2] == b"PK"
    assert "Qarzdorlar" not in c.get("/").text and ">Xodimlar<" not in c.get("/").text
    assert "🩺 Shifokorlar" in c.get("/shifokorlar?oy=2026-11").text and "👩‍⚕️ Hamshiralar" not in c.get("/shifokorlar?oy=2026-11").text
    # sozlamalar: klinika 20%, shifokorlar 25% (standart); o'zgartirilsa hisob shunga o'tadi
    r = c.get("/sozlamalar/xodimlar")
    assert r.status_code == 200 and 'name="klinika" value="20"' in r.text and 'name="doc_502"' not in r.text   # shifokorlar foizi ro'yxati yo'q
    assert "Investor ulushi" in r.text and "Klinika ulushi" in r.text
    assert "2. 💰 Moliya" not in c.get("/sozlamalar").text
    r = c.post("/sozlamalar", data={"klinika": "22,5", "doc_501": "25", "doc_502": "30",
                                    "new_name": "Malika", "new_daily": "120 000", "new_extra": "40000"},
               follow_redirects=True)
    assert "Saqlandi" in r.text and "1. 👥 Xodimlar" in r.text and "4. ⬇️ Dasturni yangilash" in r.text
    assert 'value="22.5"' in c.get("/sozlamalar/xodimlar").text
    r = c.post("/sozlamalar", data={"back": "xodimlar", "klinika": "22.5", "investor_pct": "0", "investor_name": ""})
    assert "/sozlamalar/xodimlar" in str(r.url)
    assert svc.month_report("2026-11").doctor("502").salary == Decimal("300000")
    assert "Davomat so'rovi" not in c.get("/sozlamalar").text
    import sklad_routes
    db = sklad_routes.get_db()
    db.run("INSERT INTO qurilma_users(serial,user_id,name,oylik_turi,fiks_oylik) VALUES('S','6','Havoxon','fiks',0)")
    assert 'name="u::S::6::fiks"' in c.get("/sozlamalar/xodimlar").text   # fiks oylik — Xodimlar jadvalida
    c.post("/sozlamalar", data={"klinika": "22,5", "fiks::S::6": "3 000 000"})
    assert db.one("SELECT fiks_oylik FROM qurilma_users WHERE user_id='6'")["fiks_oylik"] == 3000000
    assert svc.overview("2026-11").clinic_share == Decimal("461250")
    assert c.post("/sozlamalar", data={"klinika": "150"}).status_code == 400
    # investor: kassaning 10%; boshqa sozlamani saqlaganda o'chib ketmaydi
    before = svc.overview("2026-11").expense_budget
    c.post("/sozlamalar", data={"klinika": "22.5", "doc_501": "25", "doc_502": "30",
                                "investor_name": "Karim aka", "investor_pct": "10"})
    o = svc.overview("2026-11")
    assert o.investor_share == Decimal("205000") and o.expense_budget == before - 205000
    assert svc.percents.investor() == ("Karim aka", 10.0)
    svc.percents.save({"501": 25}, 25, clinic=22.5)
    assert svc.percents.investor() == ("Karim aka", 10.0)
    assert "Karim aka (10%)" in c.get("/xarajatlar?oy=2026-11").text and "Karim aka" in c.get("/foyda?oy=2026-11").text
    assert c.get("/?oy=2026-13").status_code == 400



def test_full_history_finds_old_work(svc):
    rep = svc.month_report("2026-11")
    old = rep.doctor("503")
    assert old is not None and old.name == "Eski Shifokor"
    assert old.rows[0].done_date == "2017-05-10" and old.total == Decimal("300000")


def test_start_date_env(monkeypatch):
    from service import start_date_from_env
    monkeypatch.delenv("BOSHLANISH_SANA", raising=False)
    assert start_date_from_env() == date(2015, 1, 1)
    monkeypatch.setenv("BOSHLANISH_SANA", "2012-03-01")
    assert start_date_from_env() == date(2012, 3, 1)
    monkeypatch.setenv("BOSHLANISH_SANA", "xato")
    with pytest.raises(ValueError):
        start_date_from_env()


def test_date_range(svc):
    from report import Period
    # 1-4 noyabr: madina (3-noyabr) va belgilanmagan rentgen (1-noyabr), Bobur (5-noyabr) kirmaydi
    rep = svc.month_report(Period(date(2026, 11, 1), date(2026, 11, 4)))
    assert rep.doctor("501").total == Decimal("500000")
    assert rep.doctor("502") is None
    assert rep.oy == "01.11.2026 – 04.11.2026"
    # oktabr-noyabr: Bobur ikki to'lovi
    rep = svc.month_report(Period(date(2026, 10, 1), date(2026, 11, 30)))
    assert rep.doctor("502").total == Decimal("2000000")
    assert Period.month("2026-11").label == "noyabr 2026" and Period.month("2026-11").query == "oy=2026-11"


def test_web_date_range(svc, monkeypatch):
    c = _client(svc, monkeypatch)
    c.post("/login", data={"login": "admin", "parol": "maxfiy"})
    r = c.get("/shifokorlar?dan=2026-10-01&gacha=2026-11-30")
    assert r.status_code == 200 and "01.10.2026 – 30.11.2026" in r.text
    assert "/shifokor/502/maosh.xlsx" not in r.text   # hali maosh berilmagan
    assert r.text.count('type="date"') == 3          # davr + «hisob qachondan boshlanadi»
    assert "2 000 000" in r.text
    r = c.get("/shifokor/502?dan=2026-10-01&gacha=2026-11-30", follow_redirects=False)
    assert r.headers["location"] == "/shifokorlar?dan=2026-10-01&gacha=2026-11-30&ochiq=502#d-502"
    x = c.get("/excel?dan=2026-10-01&gacha=2026-11-30")
    assert x.content[:2] == b"PK" and "2026-10-01_2026-11-30" in x.headers["content-disposition"]
    assert c.get("/?dan=2026-11-30&gacha=2026-11-01").status_code == 400
    assert c.get("/?dan=xato&gacha=2026-11-01").status_code == 400


def test_overview_numbers(svc):
    o = svc.overview("2026-11", staff_salary=200000)
    assert o.done_total == Decimal("150000") and o.done_count == 2   # Rentgen 50 000 + Konsultatsiya 100 000
    assert o.kassa_total == Decimal("2050000") and o.clinic_share == Decimal("410000")
    assert o.doctors_salary == Decimal("450000")   # 125 000 + 250 000 + 75 000 (har bir shifokor 25%)
    assert o.material_total == Decimal("900000") and o.material_count == 3
    assert o.clinic_paid == 0
    assert o.expenses_total == 410000 + 450000 + 200000 + 900000
    assert o.material_paid == 900000
    assert o.profit == 1190000 - 200000 - 900000



def test_details(svc):
    done = svc.done_detail("2026-11")
    assert {g.name: g.total for g in done} == {"Karimova madina": Decimal("100000"),
                                              "Shifokor belgilanmagan": Decimal("50000")}
    assert done[0].left_total == Decimal("100000")
    kassa = svc.kassa_detail("2026-11")
    assert {g.name: g.total for g in kassa} == {"Naqd so'm": Decimal("750000"), "Terminal": Decimal("1300000")}
    assert kassa[0].rows[0]["patient"] == "Rasulova Dilnoza"
    exp = svc.expenses_detail("2026-11")
    assert {g.name: g.total for g in exp} == {"Ijara": Decimal("600000"), "Materiallar": Decimal("300000")}


def test_salary_spendings_split_and_payouts():
    import finance
    staff = [{"doctor_id": "501", "lastname": "Karimova", "firstname": "madina"},
             {"doctor_id": "502", "lastname": "Aliyev", "firstname": "Bobur"}]
    spend = [
        {"amount": "100000", "paid": "100000", "member": {"id": 501, "lastname": "Karimova", "firstname": "madina"}},
        {"amount": "80000", "paid": "50000", "member": "Bobur Aliyev"},
        {"amount": "30000", "spendings_category": {"name": "Зарплата"}},
        {"amount": "400000", "spendings_category": {"name": "Materiallar"}},
    ]
    groups = finance.split_spendings(spend)
    assert len(groups["salary"]) == 3 and [m["amount"] for m in groups["material"]] == ["400000"]
    assert finance.payouts_by_doctor(groups["salary"], staff) == {"501": Decimal("100000"), "502": Decimal("50000")}



def test_dashboard_pages(svc, monkeypatch):
    c = _client(svc, monkeypatch)
    c.post("/login", data={"login": "admin", "parol": "maxfiy"})
    r = c.get("/?oy=2026-11")
    assert r.status_code == 200
    for text in ("Bajarilgan ishlar", "Kassaga tushgan", "Xarajatlar", "To'lovlar", "Klinika sof foydasi",
                 "150 000", "2 050 000", "1 760 000", "290 000", "/foyda?oy=2026-11", "/tolovlar?oy=2026-11"):
        assert text in r.text, text
    assert "Konsultatsiya" in c.get("/ishlar?oy=2026-11").text
    k = c.get("/kassa?oy=2026-11").text
    assert "Terminal" in k and "1 300 000" in k and "Naqd so&#39;m" in k and "&amp;#39;" not in k
    assert "Karimova madina" in k and "Aliyev Bobur" in k and "belgilanmagan" in k   # to'lov qaysi shifokor ishi uchun
    assert 'id="kdoc"' in k and 'id="kwho"' in k
    # kim qabul qilgani bo'yicha: filtr va har biri qancha qabul qilgani
    assert '<option value="Havoxon">Havoxon</option>' in k and 'data-who="Dilnoza"' in k
    assert '<b>Dilnoza</b><span class="num">1 000 000</span>' in k and '<b>—</b><span class="num">550 000</span>' in k
    assert 'id="kwexcel" href="/kassa/excel?oy=2026-11"' in k
    import io
    from openpyxl import load_workbook
    x = c.get("/kassa/excel?oy=2026-11")
    wb = load_workbook(io.BytesIO(x.content))
    assert x.status_code == 200 and wb.sheetnames == ["Jami", "Dilnoza", "Havoxon", "—"]
    assert [r for r in wb["Jami"].iter_rows(min_row=3, values_only=True)][-1] == ("JAMI", 5, 2050000)
    x = c.get("/kassa/excel?oy=2026-11&qabul=Havoxon")
    wb = load_workbook(io.BytesIO(x.content))
    assert wb.sheetnames == ["Jami", "Havoxon"] and "Havoxon" in x.headers["content-disposition"]
    assert wb["Havoxon"]["C3"].value == "Usmonov Akmal" and wb["Havoxon"]["D3"].value == "Karimova madina"
    assert wb["Havoxon"]["F4"].value == 500000
    assert "410 000" in c.get("/klinika?oy=2026-11").text
    x = c.get("/xarajatlar?oy=2026-11").text
    for text in ("Klinika ulushi (20%)", "Shifokorlar maoshi", "Hamshiralar maoshi", "Material rasxod", "900 000"):
        assert text in x, text
    assert "Ijara" not in x   # xarajatlar ro'yxati olib tashlangan, faqat 4 ta summa
    assert "/material?oy=2026-11" in x
    m = c.get("/material?oy=2026-11").text   # material rasxod qaysi xarajatlardan yig'ilgani
    for text in ("Ijara", "Bino ijarasi", "Dental Market", "02.11.2026", "-100 000", "900 000"):
        assert text in m, text
    assert 'id="mcat"' in m and "<option>Materiallar</option>" in m   # filtr: toifa, nima uchun, kimga, summa
    f = c.get("/foyda?oy=2026-11").text
    assert "Klinika sof foydasi" in f and "290 000" in f and "Klinika ulushi (20%)" in f
    d = c.get("/shifokorlar?oy=2026-11").text
    assert "Karimova madina" in d and "Berilgan summa" in d and "Berilmagan summa" in d
    assert c.get("/qanday-ishlaydi").status_code == 200


def test_material_groups_invoices_and_shows_signed_balances(svc, monkeypatch):
    def spending(recipient, amount, paid, purpose, payments=()):
        return {"supplier": {"name": recipient}, "amount": amount, "paid": paid,
                "spendings_category": {"name": "Material"}, "spendings_subcategory": {"name": purpose},
                "date_issued": "2026-11-05", "payments": payments}

    spendings = [
        spending("Dental Market", "100000", "0", "Yopilmagan"),
        spending(" dental  market ", "50000.50", "30000.25", "Qisman to'langan", [
            {"cash_desk_name": "Naqd", "amount": "-10000"},
            {"cash_desk_name": "Terminal", "amount": "-20000.25"},
        ]),
        spending("Dental Market", "-20000", "-20000", "Qaytarilgan", [{"cash_desk_name": "Naqd", "amount": "20000"}]),
        spending("Ortho Supply", "25000", "25000", "Yopilgan"),
        spending("Laboratoriya", "40000", "50000", "Ortiqcha to'lov"),
    ]
    monkeypatch.setattr(svc.client, "spendings", lambda start, end: spendings)
    c = _client(svc, monkeypatch)
    c.post("/login", data={"login": "admin", "parol": "maxfiy"})
    response = c.get("/material?oy=2026-11")
    assert response.status_code == 200
    groups = {group.name: group for group in response.context["groups"]}
    dental = groups["Dental Market"]
    assert len(dental.rows) == 3 and dental.balance == Decimal("-120000.25")
    assert [row["balance"] for row in dental.rows] == [-100000, Decimal("-20000.25"), 0]
    assert dental.rows[1]["payments"][1]["amount"] == Decimal("20000.25")
    assert dental.rows[2]["payments"][0]["amount"] == -20000
    assert groups["Ortho Supply"].balance == 0 and groups["Laboratoriya"].balance == 10000
    assert response.context["total"] == Decimal("195000.50")
    assert response.context["paid"] == Decimal("85000.25")
    for value in ("Schyot summasi", "-110 000.25", "-100 000", "-20 000.25", "+10 000", "Terminal <b>20 000.25"):
        assert value in response.text
    assert "Schyotlar jami" in c.get("/xarajatlar?oy=2026-11").text


def test_finance_shows_counterparties_without_salaries_and_office(svc, monkeypatch):
    """Kontragentlar: shifokor/assistent oyligi, xodimga berilgan pul va «Ishxona» chiqarib tashlanadi."""
    svc.start_date = date(2025, 1, 1)
    monkeypatch.setattr("db.today", lambda: "2026-11-20")
    old = {"id": 70, "date_issued": "2025-11-07", "supplier": {"name": "Yetkazib beruvchi A"},
           "spendings_category": {"name": "Material"}, "amount": "600000", "paid": "600000"}
    new = {"id": 71, "date_issued": "2026-11-09", "supplier": "Yetkazib beruvchi B",
           "spendings_category": {"name": "Material"}, "amount": "500000", "paid": "200000"}
    salary = {"id": 72, "date_issued": "2026-11-10", "member": {"name": "Xodim A"},
              "spendings_category": {"name": "Oyliklar"}, "amount": "100000", "paid": "100000"}
    unassigned = {"id": 73, "date_issued": "2026-11-12", "amount": "50000", "paid": "0"}
    office = {"id": 74, "date_issued": "2026-11-12", "supplier": "Klinika", "amount": "90000", "paid": "90000",
              "spendings_category": {"name": "Ishxona"}, "spendings_subcategory": {"name": "Oshxonaga"}}
    doctor = {"id": 75, "date_issued": "2026-11-12", "supplier": "Shifokor X", "amount": "70000", "paid": "70000",
              "spendings_category": {"name": "Oyliklar"}, "spendings_subcategory": {"name": "Shifokor oyligi"}}

    def spendings(start, end):
        rows = [bill for bill in (old, new, salary, unassigned, office, doctor) if start.isoformat() <= bill["date_issued"] <= end.isoformat()]
        if end.year == 2025:
            rows.append({**old, "id": "70"})
        return rows

    monkeypatch.setattr(svc.client, "spendings", spendings)
    monkeypatch.setattr(svc.client, "cash_flow_operations", lambda start, end: [])
    c = _client(svc, monkeypatch)
    assert c.get("/moliya", follow_redirects=False).status_code == 303
    c.post("/login", data={"login": "admin", "parol": "maxfiy"})
    res = c.get("/moliya")
    assert res.status_code == 200 and '<a href="/moliya" aria-current="page">Moliya</a>' in res.text
    assert 'data-toifa="Oylik"' in res.text and 'data-toifa="Laboratoriya"' in res.text
    # 25.12.2026 dan: Moliya — barcha oluvchilar (oylik va ishxona ham), 4 toifa filtri bilan
    # xodimga (clinic member) yozilgan va oluvchisiz schyotlar Cliniccards «Контрагенты»da yo'q — Moliya'da ham yo'q
    assert len(res.context["rows"]) == 4
    assert res.context["total"] == 1260000 and res.context["paid"] == 960000
    assert res.context["balance"] == -300000
    assert all(value in res.text for value in ("#70", "#71", "#74", "#75", "Shifokor X"))
    assert not any(value in res.text for value in ("#72", "#73", "Xodim A"))
    tt = res.context["toifa_totals"]
    assert tt["Material"]["balans"] == -300000 and tt["Boshqa"]["balans"] == 0 and tt["Laboratoriya"]["balans"] == 0
    assert sum(t["balans"] for t in tt.values()) == res.context["balance"]

    month = c.get("/moliya?oy=2026-11")
    assert month.status_code == 200 and month.context["total"] == 660000
    assert "#70" not in month.text and "Barcha davrlar" in month.text
    assert "Xodim A" not in c.get("/material?oy=2026-11").text


def test_finance_balance_matches_cliniccards(svc, monkeypatch):
    """Cliniccards «Контрагенты»: to'langan = kassadan berilgan barcha pul (dd.mm.yyyy sana, schyotsiz to'lov,
    qaytarish minus); aralash kontragentning «Oshxonaga» schyoti ham hisobda; faqat oylik oluvchi chiqadi."""
    svc.start_date = date(2026, 1, 1)
    monkeypatch.setattr("db.today", lambda: "2026-12-18")
    bills = [
        {"id": 1, "date_issued": "2026-02-20", "supplier": {"id": 9, "name": "Jahongir"}, "amount": "3370200", "paid": "3370200",
         "spendings_category": {"name": "Material"}, "spendings_subcategory": {"name": "Ortodontiya"},
         "payments": [{"amount": -3000000, "cash_desk_id": 2, "cash_desk_name": "Karta"},
                      {"amount": -370200, "cash_desk_id": 1, "cash_desk_name": "Naqd so'm"}]},
        {"id": 2, "date_issued": "2026-08-07", "supplier": {"id": 9, "name": "Jahongir"}, "amount": "14520000", "paid": "0",
         "spendings_category": {"name": "Material"}, "spendings_subcategory": {"name": "Ortodontiya"}},
        {"id": 3, "date_issued": "2026-10-29", "supplier": {"id": 9, "name": "Jahongir"}, "amount": "800000", "paid": "0",
         "spendings_category": {"name": "Ishxona"}, "spendings_subcategory": {"name": "Oshxonaga"}},
        {"id": 4, "date_issued": "2026-12-01", "supplier": {"id": 8, "name": "Havoxon"}, "amount": "1680000", "paid": "1680000",
         "spendings_category": {"name": "Oyliklar"}, "spendings_subcategory": {"name": "Asistentlar oyligi"}},
    ]
    ops = [  # Cliniccards kassa harakati: dd.mm.yyyy
        {"type": "SPENDING", "date_issued": "05.03.2026", "amount": "3000000", "cash_desk_id": "2", "cash_desk_name": "Karta",
         "currency": "UZS", "supplier": "Jahongir", "spendings_category": "Material"},
        {"type": "SPENDING", "date_issued": "11.03.2026", "amount": "370200", "cash_desk_id": "1",
         "cash_desk_name": "Naqd so'm", "currency": "UZS", "supplier": "Jahongir"},
        {"type": "SPENDING", "date_issued": "10.09.2026", "amount": "8000000", "cash_desk_id": "1",
         "cash_desk_name": "Naqd so'm", "currency": "UZS", "supplier": "Jahongir"},        # schyotga bog'lanmagan
        {"type": "MONEYBACK", "date_issued": "04.10.2026", "amount": "100000", "cash_desk_id": "1",
         "cash_desk_name": "Naqd so'm", "currency": "UZS", "supplier": "Jahongir"},        # qaytarish
        {"type": "SPENDING", "date_issued": "01.12.2026", "amount": "1680000", "cash_desk_id": "1",
         "cash_desk_name": "Naqd so'm", "currency": "UZS", "supplier": "Havoxon"},
    ]
    monkeypatch.setattr(svc.client, "spendings", lambda a, b: [x for x in bills if a.isoformat() <= x["date_issued"] <= b.isoformat()])
    monkeypatch.setattr(svc.client, "cash_flow_operations", lambda a, b: [
        o for o in ops if a.isoformat() <= f"{o['date_issued'][6:]}-{o['date_issued'][3:5]}-{o['date_issued'][:2]}" <= b.isoformat()])
    c = _client(svc, monkeypatch)
    c.post("/login", data={"login": "admin", "parol": "maxfiy"})
    res = c.get("/moliya")
    st = res.context["statements"]
    assert list(st) == ["havoxon", "jahongir"]                        # Havoxon (oylik) ham — «Oylik» toifasida
    j = st["jahongir"]
    assert j.invoices.total == 18690200 and j.paid_total == 11270200 and j.balance == -7420000
    assert sorted(p.date for p in j.payments) == ["2026-03-05", "2026-03-11", "2026-09-10", "2026-10-04"]
    mar = c.get("/moliya?oy=2026-03").context["statements"]["jahongir"]
    assert mar.paid_total == 3370200                                  # 05.03 va 11.03 — mart (may/noyabr emas)


def test_finance_shows_counterparty_payments_without_invoice(svc, monkeypatch):
    svc.start_date = date(2026, 2, 1)
    monkeypatch.setattr("db.today", lambda: "2026-03-10")
    invoice = {"id": "451", "date_issued": "2026-02-20", "supplier": {"name": "Oluvchi A"},
               "spendings_category": {"name": "Material"}, "amount": 1243000, "paid": 3000}
    operations = [
        {"type": "SPENDING", "date_issued": "02.25.2026", "supplier": "oluvchi  A", "amount": 1240000,
         "cash_desk_name": "Naqd", "currency": "UZS"},
        {"type": "SPENDING", "date_issued": "03.06.2026", "supplier": {"name": "Oluvchi A"}, "amount": 3000,
         "spending_id": "451"},
        {"type": "MONEYBACK", "date_issued": "02.28.2026", "supplier": "Oluvchi B", "amount": 7000},
        {"type": "PAYMENT", "date_issued": "02.25.2026", "patient_id": "123", "amount": 500000},
    ]
    monkeypatch.setattr(svc.client, "spendings", lambda start, end: [invoice])
    monkeypatch.setattr(svc.client, "cash_flow_operations", lambda start, end: operations)
    c = _client(svc, monkeypatch)
    assert c.get("/moliya/tolovlar", follow_redirects=False).status_code == 303
    c.post("/login", data={"login": "admin", "parol": "maxfiy"})
    invoices = c.get("/moliya?oy=2026-02")
    assert invoices.context["rows"][0]["paid"] == 3000
    assert invoices.context["statements"]["oluvchi a"].paid_total == 1240000
    assert invoices.context["statements"]["oluvchi a"].balance == -3000
    assert invoices.context["statements"]["oluvchi b"].paid_total == -7000
    assert "Kontragent to&#39;lovlari" not in invoices.text and "/moliya/tolovlar" not in invoices.text
    assert 'data-payment="1" data-date="2026-02-25"' in invoices.text
    assert "25.02.2026" in invoices.text and "1 240 000" in invoices.text and "Davr balansi" in invoices.text
    assert "06.03.2026" not in invoices.text and "500 000" not in invoices.text
    old_link = c.get("/moliya/tolovlar?oluvchi=Oluvchi+A&oy=2026-02", follow_redirects=False)
    assert old_link.status_code == 303 and old_link.headers["location"] == "/moliya?oy=2026-02&oluvchi=Oluvchi%20A"
    assert 'selected>Oluvchi A' in c.get(old_link.headers["location"]).text
    single_day = c.get("/moliya?dan=2026-02-25&gacha=2026-02-25")
    assert single_day.context["paid"] == 1240000 and not single_day.context["rows"]


def test_finance_combines_dated_payments_without_changing_invoice_balance(svc, monkeypatch):
    svc.start_date = date(2026, 2, 1)
    monkeypatch.setattr("db.today", lambda: "2026-03-10")
    invoice = {"id": "451", "date_issued": "2026-02-20", "supplier": {"id": 51, "name": "Oluvchi A"},
               "spendings_category": {"name": "Material"}, "amount": "1243000", "paid": "3000",
               "payments": [{"amount": "-3000", "cash_desk_id": 2, "cash_desk_name": "Naqd"}]}
    operations = [
        {"type": "SPENDING", "date_issued": "02.25.2026", "supplier_id": 51, "amount": "1240000",
         "currency": "UZS", "spending_id": None},
        {"type": "SPENDING", "date_issued": "03.06.2026", "supplier": "oluvchi a", "cash_desk_id": 2,
         "amount": "3000", "currency": "SOʻM", "payment_id": 80},
    ]
    monkeypatch.setattr(svc.client, "spendings", lambda start, end: [invoice])
    monkeypatch.setattr(svc.client, "cash_flow_operations", lambda start, end: [*operations, operations[1]])
    c = _client(svc, monkeypatch)
    c.post("/login", data={"login": "admin", "parol": "maxfiy"})
    page = c.get("/moliya")
    assert page.status_code == 200
    account = page.context["statements"]["oluvchi a"]
    assert account.invoices.balance == -1240000
    assert len(account.payments) == 2 and account.paid_total == account.invoices.total == 1243000
    assert account.balance == page.context["balance"] == 0 and page.context["paid"] == 1243000
    assert account.payments[0].invoice_id == "451" and account.payments[1].standalone
    assert page.text.index('data-date="2026-03-06"') < page.text.index('data-date="2026-02-25"') < page.text.index('data-date="2026-02-20"')
    assert "To'langan <b data-group-paid>1 243 000</b>" in page.text
    assert '<span id="mPaid">1 243 000</span>' in page.text
    assert "Balans <b><span data-balance-figure class=\"material-balance-ok\">0</span>" in page.text


def test_finance_excludes_staff_payments(svc, monkeypatch):
    """Xodimga (oylik) berilgan schyot va kassadan to'lovlar kontragentlarga kirmaydi; boshqa oluvchi qoladi."""
    svc.start_date = date(2026, 2, 1)
    monkeypatch.setattr("db.today", lambda: "2026-03-10")
    bill = {"id": "9", "date_issued": "2026-02-20", "member": {"id": 9, "name": "Xodim A"},
            "amount": "6000", "paid": "3000", "payments": [
                {"amount": "-1000", "date": "2026-02-20"},
                {"amount": "-2000"},
            ]}
    operation = {"type": "SPENDING", "date_issued": "02.21.2026", "spendings_clinicmember_id": 9,
                 "amount": "2000", "spending_id": None}
    office = {"type": "SPENDING", "date_issued": "02.21.2026", "supplier": "Klinika", "amount": "5000",
              "spendings_category": "Ishxona", "spendings_subcategory": "Ishxonaga"}
    lab = {"type": "SPENDING", "date_issued": "02.22.2026", "supplier": "Lab B", "amount": "4000"}
    monkeypatch.setattr(svc.client, "spendings", lambda start, end: [bill])
    monkeypatch.setattr(svc.client, "cash_flow_operations", lambda start, end: [operation, dict(operation), office, lab])
    c = _client(svc, monkeypatch)
    c.post("/login", data={"login": "admin", "parol": "maxfiy"})
    history = c.get("/moliya")
    assert set(history.context["statements"]) == {"lab b"}             # xodim (clinic member) — kontragent emas
    assert history.context["paid"] == 4000 and not history.context["rows"]


def test_material_payments_follow_payment_date_and_debt_follows_invoice(svc, monkeypatch):
    def invoice(id, day, amount, paid, category="Material", payments=()):
        return {"id": id, "date_issued": day, "amount": amount, "paid": paid,
                "spendings_category": {"name": category}, "supplier": {"name": "Dental Market"}, "payments": payments}

    invoices = [
        invoice("old", "2026-10-28", 700000, 300000, payments=[{"cash_desk_id": 1, "amount": -300000}]),
        invoice("new", "2026-11-10", 250000, 0),
        invoice("closed", "2026-09-01", 800000, 800000),
        invoice("salary", "2026-10-28", 100000, 0, "Oyliklar"),
    ]
    operations = [
        {"type": "SPENDING", "date_issued": "11.14.2026", "amount": 300000,
         "supplier": "Dental Market", "cash_desk_id": "1", "spendings_category": "Material", "currency": "UZS"},
        {"type": "SPENDING", "date_issued": "2026-11-15", "amount": 100000,
         "spendings_category": "Ishxona", "spendings_subcategory": "Ishxonaga"},
        {"type": "SPENDING", "date_issued": "2026-11-15", "amount": 120000,
         "spendings_category": "Oyliklar", "spendings_subcategory": "Shifokor oyligi"},
        {"type": "MONEYBACK", "date_issued": "2026-11-17", "amount": 10000, "patient_id": "125"},
        {"type": "SPENDING", "date_issued": "2026-10-20", "amount": 15000, "spendings_category": "Material"},
    ]
    monkeypatch.setattr(svc.client, "spendings", lambda start, end: [
        item for item in invoices if start.isoformat() <= item["date_issued"] <= end.isoformat()])
    monkeypatch.setattr(svc.client, "cash_flow_operations", lambda start, end: operations)
    november = svc.overview("2026-11")
    assert november.material_total == 250000 and november.material_paid == 300000
    assert november.profit == 1190000 - 300000
    assert svc.overview("2026-10").material_paid == 15000

    c = _client(svc, monkeypatch)
    assert c.get("/tolovlar", follow_redirects=False).status_code == 303
    c.post("/login", data={"login": "admin", "parol": "maxfiy"})
    page = c.get("/tolovlar?oy=2026-11")
    assert page.status_code == 200 and page.context["old_debt_paid"] == 300000
    assert "14.11.2026" in page.text and "28.10.2026" in page.text and "Eski qarz" in page.text
    assert "/tolovlar/qarz?oy=2026-11" in page.text
    # Qarz — balans bo'yicha (barcha schyotlar − barcha to'lovlar), to'lovlar eng eski schyotdan yopiladi
    svc.start_date = date(2026, 1, 1)        # soxta kassa API sanani hisobga olmaydi — bitta so'rov bo'lsin
    svc._cache.clear() if hasattr(svc, "_cache") else None
    debts = c.get("/tolovlar/qarz?oy=2026-11")
    assert debts.status_code == 200 and debts.context["total"] == 750000
    assert "#old" in debts.text and "#new" in debts.text and "#closed" not in debts.text
    invoices[0]["paid"] = 700000
    refreshed = c.post("/yangilash", headers={"referer": "http://testserver/tolovlar/qarz?oy=2026-11"})
    assert refreshed.context["total"] == 350000 and "#old" not in refreshed.text


def test_ambiguous_invoice_does_not_drop_material_payment():
    from material_payments import report
    from report import Period

    operation = {"type": "SPENDING", "date_issued": "2026-11-15", "amount": 200000,
                 "cash_desk_id": 1, "supplier": "Dental Market", "spendings_category": "Material"}
    invoice = {"supplier": {"name": "Dental Market"}, "date_issued": "2026-10-15",
               "spendings_category": {"name": "Material"}, "payments": [{"cash_desk_id": 1, "amount": -200000}]}
    result = report([operation], Period.month("2026-11"), [{**invoice, "id": "a"}, {**invoice, "id": "b"}])
    assert result.verified_total == 200000
    assert not result.rows[0].invoice_id and not result.rows[0].invoice_date


def test_unclassified_payment_leaves_profit_unverified(svc, monkeypatch):
    monkeypatch.setattr(svc.client, "cash_flow_operations", lambda start, end: [
        {"type": "SPENDING", "date_issued": "2026-11-15", "amount": 200000, "currency": "UZS"}])
    assert svc.overview("2026-11").profit is None
    c = _client(svc, monkeypatch)
    c.post("/login", data={"login": "admin", "parol": "maxfiy"})
    assert c.get("/?oy=2026-11").status_code == 200
    assert "Tekshirish kerak" in c.get("/tolovlar?oy=2026-11").text
    assert "material to'lovlarini" in c.get("/foyda?oy=2026-11").text


def test_audit_counts_paid_clinic_expense_once(svc, monkeypatch):
    def expense(category, subcategory, amount, paid, recipient):
        return {"spendings_category": {"id": category, "name": category},
                "spendings_subcategory": {"name": subcategory}, "supplier": {"name": recipient},
                "amount": str(amount), "paid": str(paid), "date_issued": "2026-11-05"}

    spendings = [
        expense(" Ishxona ", "ISHXONAGA", 300000, 250000, "Klinika"),
        expense("Ishxona", "Ishxonaga", 70000, 0, "To'lov kutilmoqda"),
        expense("Ishxona", "Ishxonaga", -10000, -10000, "Qaytarildi"),
        expense("Ishxona", "Oshxonaga", 70000, 70000, "Oshxona"),
        expense("Oyliklar", "Asistentlar oyligi", 90000, 90000, "Assistent"),
        expense("Oyliklar", "Shifokor oyligi", 120000, 120000, "Shifokor"),
        expense("Заработная плата", "Заработная плата ассистентов", 15000, 15000, "Eski yozuv"),
    ]
    spendings[3]["member"] = "Xarajat uchun mas'ul xodim"
    monkeypatch.setattr(svc.client, "spendings", lambda start, end: spendings)
    monkeypatch.setattr(svc.client, "cash_flow_operations", lambda start, end: [
        {"type": "SPENDING", "date_issued": "2026-11-05", "amount": 70000,
         "spendings_category": "Ishxona", "spendings_subcategory": "Oshxonaga"}])
    overview = svc.overview("2026-11")
    assert overview.clinic_share == 410000 and overview.clinic_paid == 240000
    assert overview.material_total == 70000
    assert overview.expenses_total == 410000 + 450000 + 70000
    assert overview.profit == 1120000

    c = _client(svc, monkeypatch)
    assert c.get("/audit", follow_redirects=False).status_code == 303
    c.post("/login", data={"login": "admin", "parol": "maxfiy"})
    audit = c.get("/audit?oy=2026-11")
    assert audit.status_code == 200
    assert 'href="/kassa?oy=2026-11">Kassaga tushgan <b>2 050 000 so\'m</b>' in audit.text
    for value in ("240 000", "105 000", "120 000", "410 000", "170 000", "300 000", "250 000", "05.11.2026"):
        assert value in audit.text
    assert "Ishxona → Oshxonaga" in audit.text
    assert all(row["sub"].casefold() != "oshxonaga"
               for group in audit.context["main"]["clinic"].recipients for row in group.rows)
    material = c.get("/material?oy=2026-11").text
    assert ">Oshxonaga<" in material and ">Ishxonaga<" not in material and "70 000" in material
    costs = c.get("/xarajatlar?oy=2026-11").text
    assert "/klinika?oy=2026-11" in costs and "410 000" in costs
    assert "1 120 000" in c.get("/foyda?oy=2026-11").text


def test_audit_groups_payees_and_discovers_new_categories(svc, monkeypatch):
    def expense(day, category_id, category, subcategory_id, subcategory, payee, paid):
        return {"spendings_category": {"id": category_id, "name": category},
                "spendings_subcategory": {"id": subcategory_id, "name": subcategory},
                "supplier": {"name": payee}, "amount": str(paid), "paid": str(paid), "date_issued": day}

    spendings = [
        expense("2026-11-04", 81, "Transport", 91, "Yoqilg‘i", "O&#39;ktam  Aliyev", 300000),
        expense("2026-11-05", "81", "Transport", "91", "Yoqilg‘i", "o‘ktam aliyev", -50000),
        expense("2026-11-06", 81, "Transport", 91, "Yoqilg‘i", "Boshqa oluvchi", 75000),
        expense("2026-11-07", 81, "Transport", 92, "Ta'mirlash", "O'ktam Aliyev", 140000),
        expense("2026-11-08", 82, "Sug'urta", None, "", "", 180000),
    ]
    monkeypatch.setattr(svc.client, "spendings", lambda start, end: spendings)
    c = _client(svc, monkeypatch)
    c.post("/login", data={"login": "admin", "parol": "maxfiy"})
    res = c.get("/audit?oy=2026-11")
    assert res.status_code == 200
    sections = {section.name: section for section in res.context["sections"]}
    fuel = sections["Transport → Yoqilg‘i"]
    assert fuel.count == 3 and fuel.paid_total == 325000
    assert len(fuel.recipients) == 2
    payee = next(group for group in fuel.recipients if len(group.rows) == 2)
    assert payee.name == "O'ktam Aliyev" and payee.paid_total == 250000
    assert [row["date"] for row in payee.rows] == ["2026-11-05", "2026-11-04"]
    assert "<details class=\"audit-recipient\">" in res.text
    assert "250 000 so'm" in res.text
    assert sections["Transport → Ta'mirlash"].paid_total == 140000
    assert sections["Sug'urta"].recipients[0].name == "Oluvchi ko'rsatilmagan"


def test_home_default_today_and_month_button(svc, monkeypatch):
    c = _client(svc, monkeypatch)
    c.post("/login", data={"login": "admin", "parol": "maxfiy"})
    from datetime import datetime
    from db import TZ
    from report import MONTH_NAMES
    t = datetime.now(TZ).date()
    d = c.get("/").text
    assert f'value="{t.isoformat()}"' in d
    assert f'href="/?oy={t:%Y-%m}"' in d and MONTH_NAMES[t.month - 1].capitalize() in d
    assert c.get(f"/?oy={t:%Y-%m}").status_code == 200


def test_move_payment_to_other_doctor(svc, monkeypatch):
    c = _client(svc, monkeypatch)
    c.post("/login", data={"login": "admin", "parol": "maxfiy"})
    before = svc.month_report("2026-11")
    assert before.doctor("501").total == Decimal("500000") and before.doctor("502").total == Decimal("1000000")
    done_before = len(svc.done_items(Period.month("2026-11")))
    page = c.get("/kassa?oy=2026-11").text
    assert 'data-move' in page and 'data-at="2026-11-03 10:00"' in page and "Aliyev Bobur" in page
    # Madinaning noyabrdagi 500 000 lik to'lovi aslida Boburniki
    r = c.post("/kassa/shifokor", data={"patient_id": "900", "at": "2026-11-03 10:00", "amount": "500000",
                                        "pay_id": "", "doctor_id": "502", "back": "/kassa?oy=2026-11"},
               follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/kassa?oy=2026-11"
    after = svc.month_report("2026-11")
    assert after.doctor("501") is None
    assert after.doctor("502").total == Decimal("1500000") and after.doctor("502").salary == Decimal("375000")
    assert after.total == before.total                                  # kassa jami o'zgarmaydi
    assert len(svc.done_items(Period.month("2026-11"))) == done_before  # bajarilgan ishlar ikkilanmaydi
    assert any(x["amount"] == Decimal("500000") for x in svc.doctor_lines("502", Period.month("2026-11")))
    assert "o'tkazilgan" in c.get("/kassa?oy=2026-11").text
    # noma'lum shifokorga o'tkazib bo'lmaydi
    assert c.post("/kassa/shifokor", data={"patient_id": "900", "at": "2026-11-03 10:00", "amount": "500000",
                                           "doctor_id": "999"}).status_code == 400
    # asl shifokorga qaytarish
    c.post("/kassa/shifokor", data={"patient_id": "900", "at": "2026-11-03 10:00", "amount": "500000", "doctor_id": ""})
    assert svc.month_report("2026-11").doctor("501").total == Decimal("500000")


def test_excel_from_kassa_and_home(svc, monkeypatch):
    c = _client(svc, monkeypatch)
    c.post("/login", data={"login": "admin", "parol": "maxfiy"})
    assert 'id="kexcel" href="/excel?oy=2026-11"' in c.get("/kassa?oy=2026-11").text
    assert 'href="/excel?' in c.get("/").text
    r = c.get("/excel?oy=2026-11&shifokor=502")
    assert r.content[:2] == b"PK" and "Aliyev_Bobur" in r.headers["content-disposition"]
    # o'tkazilgan to'lov shifokor Excel'iga ham kiradi
    c.post("/kassa/shifokor", data={"patient_id": "900", "at": "2026-11-03 10:00", "amount": "500000", "doctor_id": "502"})
    from openpyxl import load_workbook
    import io
    wb = load_workbook(io.BytesIO(c.get("/excel?oy=2026-11&shifokor=502").content))
    cells = [v for ws in wb for row in ws.iter_rows(values_only=True) for v in row]
    assert 500000 in cells or 500000.0 in cells


def test_excel_prints_landscape_one_page_wide(svc):
    import io
    from openpyxl import load_workbook
    from excel import report_xlsx
    wb = load_workbook(io.BytesIO(report_xlsx(svc.month_report("2026-11"))))
    for ws in wb.worksheets:
        assert ws.page_setup.orientation == "landscape" and ws.page_setup.fitToWidth == 1
        assert ws.page_setup.fitToHeight == 0 and ws.sheet_properties.pageSetUpPr.fitToPage
    assert wb.worksheets[1].print_title_rows == "$3:$3"


def test_doctor_excel_one_row_per_payment(svc):
    import io
    from openpyxl import load_workbook
    from excel import report_xlsx
    wb = load_workbook(io.BytesIO(report_xlsx(svc.month_report("2026-11"), "502")))
    ws = wb.worksheets[0]
    assert [c.value for c in ws[3]] == ["№", "Bemor", "To'lov sanasi", "To'langan", "Shifokor ulushi (30%)"] \
        or [c.value for c in ws[3]][:4] == ["№", "Bemor", "To'lov sanasi", "To'langan"]
    assert [c.value for c in ws[4]][1:4] == ["Rasulova Dilnoza", "05.11.2026", 1000000]
    assert ws[5][1].value == "JAMI" and ws[5][3].value == 1000000


def test_update_buttons(svc, tmp_path, monkeypatch):
    """Sozlamalar → Yangilash: Claude ma'lumoti (fonda) va dasturning o'zi (root xizmatiga so'rov fayli)."""
    import time
    import yangilash
    from mcp_server import mirror
    c = _client(svc, monkeypatch)
    c.post("/login", data={"login": "admin", "parol": "maxfiy"})
    monkeypatch.setattr(yangilash, "REQUEST", tmp_path / "yangilash.request")
    monkeypatch.setattr(yangilash, "LOG", tmp_path / "yangilash.log")
    monkeypatch.setattr(yangilash, "UNIT", tmp_path / "yo'q.path")
    monkeypatch.setenv("MCP_BAZA", str(tmp_path / "mcp" / "mirror.db"))
    monkeypatch.setenv("CLINICCARDS_TOKEN", "test-token")
    r = c.get("/sozlamalar")
    assert "4. ⬇️ Dasturni yangilash" in r.text and "server hali o'rnatilmagan" in r.text
    # o'rnatilmagan: so'rov fayli qo'yilmaydi
    r = c.post("/yangilash/dastur")
    assert "hali o&#39;rnatilmagan (bir marta" in r.text and not yangilash.REQUEST.exists()
    yangilash.UNIT.write_text("x")
    r = c.post("/yangilash/dastur")
    assert yangilash.REQUEST.exists() and "rov yuborildi" in r.text and "yangilanmoqda" in r.text
    assert "Dastur yangilanmoqda" in c.post("/yangilash/dastur").text
    yangilash.REQUEST.unlink()
    yangilash.LOG.write_text("=== 18.12.2026 18:00 BOSHLANDI ===\nAlready up to date.\n=== 18.12.2026 18:03 MUVAFFAQIYATLI ===\n")
    r = c.get("/sozlamalar")
    assert "muvaffaqiyatli: 18.12.2026 18:03" in r.text and "Already up to date." in r.text
    # Claude ma'lumoti: fonda yuklanadi, bir vaqtda bittasi
    (tmp_path / "mcp").mkdir()
    calls = []

    def fake_run(client, out, mode, wait=True, log=print):
        calls.append(mode)
        time.sleep(0.3)
        return {"patients": 5, "visits": 2, "payments": 1, "spendings": 0, "xatolar": 0}
    monkeypatch.setattr(mirror, "run", fake_run)
    r = c.post("/yangilash/malumot", data={"turi": "toliq"})
    assert "Yangilash boshlandi" in r.text and "Yangilanmoqda" in r.text
    assert "allaqachon" in c.post("/yangilash/malumot", data={"turi": "tez"}).text
    for _ in range(30):
        if not yangilash._state["running"]:
            break
        time.sleep(0.1)
    assert calls == ["toliq"] and "5 bemor, 2 qabul" in c.get("/sozlamalar").text


def test_finance_payment_day_before_invoice_counted_once(svc, monkeypatch):
    """Kassa to'lovi schyotdan 1 kun oldin yozilgan (06.08 pul, 07.08 schyot) — bir marta sanaladi, balans 0."""
    svc.start_date = date(2026, 8, 1)
    monkeypatch.setattr("db.today", lambda: "2026-08-20")
    bills = [{"id": "4390760", "date_issued": "2026-08-07", "supplier": {"id": 5, "name": "Abdulatif"},
              "amount": "1770000", "paid": "1770000", "spendings_category": {"name": "Oyliklar"},
              "spendings_subcategory": {"name": "Shifokor oyligi"},
              "payments": [{"amount": -1770000, "cash_desk_id": 1, "cash_desk_name": "Naqd so'm"}]},
             {"id": "4412608", "date_issued": "2026-08-13", "supplier": {"id": 5, "name": "Abdulatif"},
              "amount": "3790000", "paid": "3790000", "spendings_category": {"name": "Oyliklar"},
              "spendings_subcategory": {"name": "Shifokor oyligi"},
              "payments": [{"amount": -3790000, "cash_desk_id": 1, "cash_desk_name": "Naqd so'm"}]}]
    ops = [{"type": "SPENDING", "date_issued": "06.08.2026", "amount": "1770000", "cash_desk_id": "1",
            "cash_desk_name": "Naqd so'm", "currency": "UZS", "supplier": "Abdulatif",
            "spendings_category": "Oyliklar", "spendings_subcategory": "Shifokor oyligi"},
           {"type": "SPENDING", "date_issued": "13.08.2026", "amount": "3790000", "cash_desk_id": "1",
            "cash_desk_name": "Naqd so'm", "currency": "UZS", "supplier": "Abdulatif",
            "spendings_category": "Oyliklar", "spendings_subcategory": "Shifokor oyligi"}]
    monkeypatch.setattr(svc.client, "spendings", lambda a, b: [x for x in bills if a.isoformat() <= x["date_issued"] <= b.isoformat()])
    monkeypatch.setattr(svc.client, "cash_flow_operations", lambda a, b: [
        o for o in ops if a.isoformat() <= f"{o['date_issued'][6:]}-{o['date_issued'][3:5]}-{o['date_issued'][:2]}" <= b.isoformat()])
    c = _client(svc, monkeypatch)
    c.post("/login", data={"login": "admin", "parol": "maxfiy"})
    st = c.get("/moliya").context["statements"]["abdulatif"]
    assert st.invoices.total == 5560000 and st.paid_total == 5560000 and st.balance == 0
