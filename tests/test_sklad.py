"""Sklad va Telegram bot: soxta Cliniccards va soxta Telegram bilan to'liq zanjir."""
import json
import sys
from datetime import date
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import stock  # noqa: E402
from bot import Bot, TelegramAPI  # noqa: E402
from client import CliniccardsClient, RateLimiter  # noqa: E402
from db import DB, new_token  # noqa: E402

PRODUCTS = [
    {"product_id": "1", "product_name": "Kompozit plomba A2", "category_name": "Terapiya", "measure_name": "dona"},
    {"product_id": "2", "product_name": "Anestetik Ubistezin", "category_name": "Anesteziya", "measure_name": "karpula"},
]
INVOICES = [
    {"invoice_id": "10", "invoice_number": "0001", "type": "INCOME", "date": "2025-03-01", "supplier_id": "77",
     "supplier_name": "Dental Market", "invoice_items": [
         {"product_id": 1, "count": 10, "price": 45000}, {"product_id": 2, "count": 50, "price": 9000}]},
    {"invoice_id": "11", "invoice_number": "0002", "type": "OUTCOME", "date": "2025-04-01", "invoice_items": [
        {"product_id": 1, "count": 3}]},
    {"invoice_id": "12", "invoice_number": "0003", "type": "MOVE", "date": "2025-04-02", "invoice_items": [
        {"product_id": 2, "count": 20}]},
]
NEW_INVOICES = []


def fake_cc(request: httpx.Request) -> httpx.Response:
    path = request.url.path.removeprefix("/api")
    ok = lambda d: httpx.Response(200, json={"data": d, "result": "success", "error": None})  # noqa: E731
    if path == "/stock-products":
        return ok(PRODUCTS)
    if path == "/spendings/":
        if not (request.url.params["from"] <= "2025-03-05" <= request.url.params["to"]):
            return ok([])
        return ok([{"amount": "900000", "paid": "500000", "date_issued": "2025-03-05", "supplier": {"id": 77, "name": "Dental Market"},
                    "spendings_category": {"name": "Materiallar"}, "note": "nakladnoy 0001 uchun"}])
    if path == "/stock-invoices":
        frm, to = request.url.params["from"], request.url.params["to"]
        return ok([i for i in INVOICES + NEW_INVOICES if frm <= i["date"] <= to])
    return httpx.Response(404, json={"data": None, "result": "fail", "error": "nf"})


class FakeTG:
    def __init__(self):
        self.sent = []   # (chat_id, text, buttons)
        self.n = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        method = request.url.path.rsplit("/", 1)[-1]
        body = json.loads(request.content or b"{}")
        if method == "getMe":
            return httpx.Response(200, json={"ok": True, "result": {"username": "biodent_test_bot"}})
        if method == "sendMessage":
            self.n += 1
            buttons = [b["callback_data"] for row in (body.get("reply_markup") or {}).get("inline_keyboard", []) for b in row if "callback_data" in b]
            self.sent.append((body["chat_id"], body["text"], buttons))
            return httpx.Response(200, json={"ok": True, "result": {"message_id": self.n}})
        return httpx.Response(200, json={"ok": True, "result": True})

    def last(self, chat_id):
        return [m for m in self.sent if m[0] == chat_id][-1]


@pytest.fixture
def env():
    db = DB(":memory:")
    client = CliniccardsClient("t", base_url="https://cc.test/api", transport=httpx.MockTransport(fake_cc),
                               limiter=RateLimiter(1000, 1))
    tg = FakeTG()
    bot = Bot(db, TelegramAPI("x", transport=httpx.MockTransport(tg)), "Biodent")
    bot.identify()
    NEW_INVOICES.clear()
    return db, client, tg, bot


def msg(chat, text):
    return {"update_id": 1, "message": {"chat": {"id": chat}, "text": text, "from": {}}}


def btn(chat, data):
    return {"update_id": 1, "callback_query": {"id": "q", "data": data, "message": {"chat": {"id": chat}, "message_id": 1}}}


def add_person(db, name, taker=0, checker=0, admin=0, chat=None):
    tok = new_token()
    # «admin» vazifasi hozircha o'chirilgan: admin xabarlari super adminga boradi
    db.run("INSERT INTO people(name, is_taker, is_checker, is_admin, is_super, token) VALUES(?,?,?,?,?,?)",
           (name, taker, checker, admin, admin, tok))
    return tok


def test_opening_balance_and_new_income(env):
    db, client, tg, bot = env
    res = stock.sync(db, client, date(2015, 1, 1), date(2026, 11, 8))
    assert res["first"]
    q = {r["id"]: r["qty"] for r in db.q("SELECT id, qty FROM products")}
    assert q == {"1": 7, "2": 50}          # 10 − 3 chiqim; ko'chirish hisobga olinmaydi
    p1 = db.one("SELECT * FROM products WHERE id='1'")
    assert p1["last_price"] == 45000 and p1["supplier_id"] is not None
    assert db.one("SELECT name FROM suppliers")["name"] == "Dental Market"
    # yangi kirim qo'shiladi, Cliniccards spisaniyesi ayriladi (dastur — Cliniccards «datchigi»)
    NEW_INVOICES.extend([
        {"invoice_id": "20", "type": "INCOME", "date": "2026-11-05", "supplier_name": "Dental Market",
         "invoice_items": [{"product_id": 1, "count": 5, "price": 47000}]},
        {"invoice_id": "21", "type": "OUTCOME", "date": "2026-11-06", "invoice_items": [{"product_id": 1, "count": 2}]},
    ])
    res = stock.sync(db, client, date(2015, 1, 1), date(2026, 11, 8))
    assert not res["first"] and res["new_income_items"] == 1
    p1 = db.one("SELECT * FROM products WHERE id='1'")
    assert p1["qty"] == 10 and p1["last_price"] == 47000          # 7 + 5 − 2
    # takroriy sinxron hech narsani o'zgartirmaydi
    stock.sync(db, client, date(2015, 1, 1), date(2026, 11, 8))
    assert db.one("SELECT qty FROM products WHERE id='1'")["qty"] == 10


def test_full_flow(env):
    db, client, tg, bot = env
    stock.sync(db, client, date(2015, 1, 1), date(2026, 11, 8))
    db.run("UPDATE products SET min_qty=5, order_qty=10 WHERE id='1'")
    t_ali = add_person(db, "Ali", taker=1)
    t_vali = add_person(db, "Vali", checker=1)
    t_boss = add_person(db, "Bosh shifokor", admin=1)
    sup = db.one("SELECT * FROM suppliers")

    # hammasi havoladan /start bosadi
    for chat, tok in ((101, t_ali), (102, t_vali), (103, t_boss), (200, sup["token"])):
        bot.handle(msg(chat, f"/start {tok}"))
    assert "ulandingiz" in tg.last(101)[1]
    bot.handle(msg(999, "/start notanish"))
    assert tg.last(999)[1] == "Siz ro'yxatdan o'tmagansiz."

    # kunlik so'rov: ismi bilan, raqamlangan ro'yxat namunasi → bitta xabarda ro'yxat
    assert bot.ask_takers() == 1 and bot.ask_takers() == 0   # bir kunda bir marta
    chat, text, buttons = tg.last(101)
    assert text.startswith("Ali, bugun") and "skladdan nima oldingiz" in text and "1. Mikroimplant 2 ta" in text
    assert buttons == [f"r:no:{db.one('SELECT id FROM reports')['id']}"]
    bot.handle(msg(101, "1. Kompozit plomba 3 ta\n2) Ubistezin 2\n3. Noma'lum narsa 1 ta"))
    assert tg.last(101)[1] == "Rahmat, sog' bo'ling! 🙏"
    lines = db.q("SELECT name, qty, product_id FROM report_lines ORDER BY id")
    assert [(r["name"], r["qty"], r["product_id"]) for r in lines] == [
        ("Kompozit plomba", 3, "1"), ("Ubistezin", 2, "2"), ("Noma'lum narsa", 1, None)]
    assert db.one("SELECT qty FROM products WHERE id='1'")["qty"] == 7        # bot qoldiqni o'zi kamaytirmaydi

    # ro'yxat to'g'ridan-to'g'ri super adminga (tekshiruvchi bosqichi yo'q)
    chat, text, buttons = tg.last(103)
    assert "📦 Ali" in text and "skladdan oldi" in text and "Kompozit plomba — 3 dona" in text
    assert buttons == [] and not [m for m in tg.sent if m[0] == 102 and "Tekshiring" in m[1]]
    assert db.one("SELECT status FROM reports")["status"] == "adminda"

    # Cliniccards'da spisat qilinmagan → ogohlantirish; spisat qilingach yo'qoladi
    un = {u["name"]: u["missing"] for u in stock.unwritten(db)}
    assert un == {"Kompozit plomba A2": 3, "Anestetik Ubistezin": 2}
    assert bot.remind_unwritten() == 2 and "spisat qilinmagan" in tg.last(103)[1]
    NEW_INVOICES.append({"invoice_id": "40", "type": "OUTCOME", "date": "2026-11-08",
                         "invoice_items": [{"product_id": 1, "count": 3}, {"product_id": 2, "count": 1}]})
    stock.sync(db, client, date(2015, 1, 1), date(2026, 11, 8))
    assert {u["name"]: u["missing"] for u in stock.unwritten(db)} == {"Anestetik Ubistezin": 1}
    assert db.one("SELECT qty FROM products WHERE id='1'")["qty"] == 4

    # buyurtma taklifi (4 ≤ 5) → sotuvchi
    assert bot.propose_orders() == 1 and bot.propose_orders() == 0
    offer = [m for m in tg.sent if m[0] == 103 and "Kam qoldi, olish kerak" in m[1]][0]
    assert "10 dona × 45 000 = ~450 000 so'm" in offer[1]
    bot.handle(btn(103, offer[2][0]))  # Yuborish
    chat, text, buttons = tg.last(200)
    assert "buyurtma" in text and "Kompozit plomba A2 — 10 dona" in text
    bot.handle(btn(200, buttons[0]))   # sotuvchi: qabul qildim
    assert db.one("SELECT status FROM orders")["status"] == "qabul"
    assert "qabul qildi" in tg.last(103)[1]

    # begona odam tugmani bossa ham hech narsa bo'lmaydi
    bot.handle(btn(999, "ord:send:1"))
    assert db.one("SELECT status FROM orders")["status"] == "qabul"

    # Claude uchun: sklad_holati (ichki API)
    import ichki
    import bot as botmod
    d = ichki.sklad_status(db, botmod.today(), None)
    rep = d["hisobotlar"][0]
    assert rep["xodim"] == "Ali" and rep["holat"] == "yozdi"
    assert rep["qatorlar"][0] == {"yozgani": "Kompozit plomba 3 ta", "nomi": "Kompozit plomba", "soni": 3,
                                  "skladdagi_mahsulot": "Kompozit plomba A2", "birlik": "dona"}
    assert [p["nomi"] for p in d["kam_qolgan"]] == ["Kompozit plomba A2"]
    assert d["spisat_qilinmagan"][0]["nomi"] == "Anestetik Ubistezin"


def test_ask_only_when_clinic_worked_and_taker_came(env, monkeypatch):
    db, client, tg, bot = env
    import staff
    monkeypatch.setattr("bot.today", lambda: "2026-11-13")
    w = db.run("INSERT INTO workers(full_name, daily_rate, extra_rate, created_at) VALUES('Ali Valiyev', 1, 1, '2026-11-01')")
    t_ali, t_ziyo = add_person(db, "Ali", taker=1), add_person(db, "Ziyo", taker=1)
    db.run("UPDATE people SET worker_id=? WHERE name='Ali'", (w,))
    bot.handle(msg(101, f"/start {t_ali}"))
    bot.handle(msg(102, f"/start {t_ziyo}"))
    staff.save_day(db, "2026-11-13", False, [], [], None)      # klinika ishlamadi
    assert bot.ask_takers() == 0
    staff.save_marks(db, "2026-11-13", {w: "yoq"}, None)       # ishladi, lekin Ali kelmadi
    assert bot.ask_takers() == 1 and tg.last(102)[1].startswith("Ziyo, bugun (13.11.2026)")
    assert not [m for m in tg.sent if m[0] == 101 and "skladdan" in m[1]]


def test_manual_report_and_unmatched_line(env, tmp_path, monkeypatch):
    db, client, tg, bot = env
    stock.sync(db, client, date(2015, 1, 1), date(2026, 11, 8))
    t_ali, t_boss = add_person(db, "Ali", taker=1), add_person(db, "Boss", admin=1)
    for chat, tok in ((101, t_ali), (103, t_boss)):
        bot.handle(msg(chat, f"/start {tok}"))
    bot.handle(msg(101, "/oldim"))
    bot.handle(msg(101, "..."))
    assert "Tushunmadim" in tg.last(101)[1]
    bot.handle(msg(101, "Paxta 2 ta"))
    assert "Rahmat" in tg.last(101)[1]
    assert "📦 Ali" in tg.last(103)[1] and "Paxta" in tg.last(103)[1]
    # saytda qo'lda bog'lash
    monkeypatch.setenv("HISOBOT_PAROL", "maxfiy")
    import app as webapp
    import sklad_routes
    from fastapi.testclient import TestClient
    monkeypatch.setitem(sklad_routes._state, "db", db)
    monkeypatch.setattr(webapp, "attempts", __import__("auth").Attempts())
    c = TestClient(webapp.app)
    c.post("/login", data={"login": "admin", "parol": "maxfiy"})
    r = c.get("/sklad/hisobotlar")
    assert "Paxta — 2" in r.text and "skladda topilmadi" in r.text and "spisat qilinmagan" not in r.text
    lid = db.one("SELECT id FROM report_lines")["id"]
    r = c.post(f"/sklad/qator/{lid}", data={"product_id": "2"}, follow_redirects=True)
    assert "→ Anestetik Ubistezin" in r.text and "spisat qilinmagan" in r.text
    assert "spisat qilinmagan" in c.get("/sklad").text


def test_no_and_unlinked_supplier(env):
    db, client, tg, bot = env
    stock.sync(db, client, date(2015, 1, 1), date(2026, 11, 8))
    t_ali, t_boss = add_person(db, "Ali", taker=1), add_person(db, "Boss", admin=1)
    bot.handle(msg(101, f"/start {t_ali}"))
    bot.handle(msg(103, f"/start {t_boss}"))
    bot.ask_takers()
    bot.handle(btn(101, tg.last(101)[2][0]))   # Hech narsa olmadim
    assert db.one("SELECT status FROM reports")["status"] == "olinmadi"
    assert db.state(101) == {}
    bot.handle(btn(101, "r:no:1"))
    assert "allaqachon" in tg.last(101)[1]
    # sotuvchi botga ulanmagan → admin ogohlantiriladi, yuborish tugmasi yo'q
    db.run("UPDATE products SET min_qty=100 WHERE id='2'")
    assert bot.propose_orders() == 1
    text, buttons = tg.last(103)[1], tg.last(103)[2]
    assert "Kam qoldi, olish kerak" in text and all(not b.startswith("ord:send") for b in buttons)


def test_sklad_pages(env, tmp_path, monkeypatch):
    db, client, tg, bot = env
    monkeypatch.setenv("HISOBOT_PAROL", "maxfiy")
    import app as webapp
    import sklad_routes
    from fastapi.testclient import TestClient
    from service import Percents, Service
    svc = Service(client, Percents(tmp_path / "f.json"), start_date=date(2015, 1, 1))
    monkeypatch.setattr(webapp, "_service", svc)
    monkeypatch.setitem(sklad_routes._state, "db", db)
    monkeypatch.setitem(sklad_routes._state, "bot", bot)
    monkeypatch.setattr(webapp, "attempts", __import__("auth").Attempts())
    c = TestClient(webapp.app)
    c.post("/login", data={"login": "admin", "parol": "maxfiy"})
    r = c.post("/sklad/sinxron", follow_redirects=True)
    assert "Boshlang" in r.text and "Kompozit plomba A2" in r.text
    r = c.post("/sklad/mahsulot/1", data={"min_qty": "8", "order_qty": "0", "supplier_id": "", "actual": "6"},
               follow_redirects=True)
    assert "Saqlandi" in r.text and db.one("SELECT qty FROM products WHERE id='1'")["qty"] == 6
    assert "kam" in c.get("/sklad?f=kam").text
    c.post("/bot/xodimlar", data={"name": "Ali", "is_taker": "1"})
    r = c.get("/bot/xodimlar")
    assert "https://t.me/biodent_test_bot?start=" in r.text
    c.post("/sotuvchilar", data={"name": "Ortho Supply", "contact": "Nodira", "phone": "+998901234567"})
    r = c.get("/sotuvchilar")
    assert "Ortho Supply" in r.text and "Nodira" in r.text
    # Dental Market: kirim 10×45 000 + 50×9 000 = 900 000, to'langan 500 000 → qarz 400 000
    assert "900 000" in r.text and "500 000" in r.text and "400 000" in r.text
    sid = db.one("SELECT id FROM suppliers WHERE name='Dental Market'")["id"]
    r = c.get(f"/sotuvchi/{sid}")
    assert "Nima oldik" in r.text and "Kompozit plomba A2" in r.text and "Qancha berdik" in r.text and "400 000" in r.text
    c.post(f"/sotuvchilar/{sid}", data={"name": "Dental Market", "contact": "Sherzod", "phone": "+998901112233"})
    assert db.one("SELECT contact FROM suppliers WHERE id=?", (sid,))["contact"] == "Sherzod"
    # kartochka ko'rinishi va filtr
    r = c.get("/sklad?v=cards&f=kam")
    assert 'class="pcard"' in r.text and "Kompozit plomba A2" in r.text and "Anestetik" not in r.text
    assert c.cookies.get("sklad_view") == "cards"
    # mahsulot rasmi
    import base64
    png = base64.b64encode(bytes.fromhex("89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4890000000d49444154789c6360000002000154a24f5d0000000049454e44ae426082")).decode()
    assert c.post("/sklad/rasm/1", data={"data": "data:image/png;base64," + png}).status_code == 200
    img = c.get("/sklad/rasm/1")
    assert img.status_code == 200 and img.headers["content-type"] == "image/png" and img.content[:4] == b"\x89PNG"
    assert '/sklad/rasm/1"' in c.get("/sklad?v=list").text
    assert c.post("/sklad/rasm/1", data={"data": "javascript:alert(1)"}).status_code == 400
    c.post("/sklad/rasm/1/ochirish")
    assert c.get("/sklad/rasm/1").status_code == 404
    for path in ("/sklad/hisobotlar", "/buyurtmalar"):
        assert c.get(path).status_code == 200
    assert c.post("/bot/buyurtma-tekshir", follow_redirects=False).status_code == 303


def test_order_becomes_arrived_on_income(env):
    db, client, tg, bot = env
    stock.sync(db, client, date(2015, 1, 1), date(2026, 11, 8))
    from db import now
    db.run("INSERT INTO orders(product_id, qty, price, status, created_at) VALUES('1', 10, 45000, 'qabul', ?)", (now(),))
    NEW_INVOICES.append({"invoice_id": "30", "type": "INCOME", "date": "2026-11-07", "supplier_name": "Dental Market",
                         "invoice_items": [{"product_id": 1, "count": 10, "price": 45000}]})
    stock.sync(db, client, date(2015, 1, 1), date(2026, 11, 8))
    assert db.one("SELECT status FROM orders")["status"] == "keldi"


def test_reset_from_date(env, tmp_path, monkeypatch):
    db, client, tg, bot = env
    stock.sync(db, client, date(2015, 1, 1))
    assert db.one("SELECT qty FROM products WHERE id='1'")["qty"] == 7
    # bugun: skladni nollab, real qoldiq kirim nakladnoy bilan kiritildi (va eski narsa chiqim bilan nollandi)
    NEW_INVOICES.extend([
        {"invoice_id": "30", "invoice_number": "0030", "type": "OUTCOME", "date": "2026-12-16", "invoice_items": [
            {"product_id": 1, "count": 7}]},
        {"invoice_id": "31", "invoice_number": "0031", "type": "INCOME", "date": "2026-12-16", "supplier_name": "Dental Market",
         "invoice_items": [{"product_id": 1, "count": 4, "price": 46000}]},
    ])
    stock.reset(db, date(2026, 12, 16))
    res = stock.sync(db, client, stock.start_date(db, date(2015, 1, 1)), date(2026, 12, 16))
    assert res["invoices"] == 2 and not res["first"]
    rows = {r["id"]: r for r in stock.products(db)}
    assert list(rows) == ["1"] and rows["1"]["qty"] == 4          # 2-mahsulot kirimi yo'q → ko'rinmaydi
    assert db.one("SELECT qty FROM products WHERE id='2'")["qty"] == 0
    # yangi kirim keyin ham qo'shiladi, takror sinxron ikki marta qo'shmaydi
    NEW_INVOICES.append({"invoice_id": "32", "type": "INCOME", "date": "2026-12-17",
                         "invoice_items": [{"product_id": 2, "count": 5}]})
    stock.sync(db, client, stock.start_date(db, date(2015, 1, 1)), date(2026, 12, 17))
    stock.sync(db, client, stock.start_date(db, date(2015, 1, 1)), date(2026, 12, 17))
    rows = {r["id"]: r for r in stock.products(db)}
    assert rows["1"]["qty"] == 4 and rows["2"]["qty"] == 5


def test_reset_route(env, tmp_path, monkeypatch):
    db, client, tg, bot = env
    monkeypatch.setenv("HISOBOT_PAROL", "maxfiy")
    import app as webapp
    import sklad_routes
    from fastapi.testclient import TestClient
    from service import Percents, Service
    svc = Service(client, Percents(tmp_path / "f.json"), start_date=date(2015, 1, 1))
    monkeypatch.setattr(webapp, "_service", svc)
    monkeypatch.setitem(sklad_routes._state, "db", db)
    monkeypatch.setitem(sklad_routes._state, "bot", bot)
    monkeypatch.setattr(webapp, "attempts", __import__("auth").Attempts())
    c = TestClient(webapp.app)
    c.post("/login", data={"login": "admin", "parol": "maxfiy"})
    c.post("/sklad/sinxron")
    r = c.post("/sklad/qayta-boshlash", data={"sana": "2025-04-01"}, follow_redirects=True)
    assert "qayta boshlandi" in r.text and "01.04.2025" in r.text
    assert stock.products(db) == []        # 01.04.2025 dan keyin kirim yo'q
    assert db.meta("sklad_boshi") == "2025-04-01"


def test_people_page_connect_and_suppliers(env, tmp_path, monkeypatch):
    db, client, tg, bot = env
    monkeypatch.setenv("HISOBOT_PAROL", "maxfiy")
    import app as webapp
    import sklad_routes
    from fastapi.testclient import TestClient
    from service import Percents, Service
    svc = Service(client, Percents(tmp_path / "f.json"), start_date=date(2015, 1, 1))
    monkeypatch.setattr(webapp, "_service", svc)
    monkeypatch.setitem(sklad_routes._state, "db", db)
    monkeypatch.setitem(sklad_routes._state, "bot", bot)
    monkeypatch.setattr(webapp, "attempts", __import__("auth").Attempts())
    c = TestClient(webapp.app)
    c.post("/login", data={"login": "admin", "parol": "maxfiy"})
    db.run("UPDATE people SET chat_id=500 WHERE token=?", (add_person(db, "Havoxon", admin=1),))
    r = c.post("/sotuvchilar", data={"name": "Ortho Supply", "contact": "Ismoiljon aka", "back": "/bot/xodimlar"},
               follow_redirects=True)
    assert r.url.path == "/bot/xodimlar" and "Ismoiljon aka" in r.text
    assert "t.me/share/url?url=https%3A//t.me/biodent_test_bot%3Fstart%3D" in r.text and "Ulanmagan" in r.text
    s = db.one("SELECT * FROM suppliers WHERE name='Ortho Supply'")
    bot.handle({"update_id": 2, "message": {"chat": {"id": 777}, "text": f"/start {s['token']}",
                                             "from": {"id": 777, "first_name": "Ismoil", "username": "ismoil_dental"}}})
    assert any("✅ Sotuvchi botga ulandi: Ortho Supply — Ismoiljon aka" in m[1] for m in tg.sent if m[0] == 500)
    r = c.get("/bot/xodimlar")
    assert "✓ Ulangan" in r.text and "Ismoil @ismoil_dental" in r.text
    r = c.post(f"/sotuvchilar/{s['id']}", data={"name": "Ortho Supply", "contact": "Ismoiljon aka", "unlink": "1",
                                               "back": "/bot/xodimlar"}, follow_redirects=True)
    assert r.url.path == "/bot/xodimlar" and db.one("SELECT chat_id FROM suppliers WHERE id=?", (s["id"],))["chat_id"] is None


def test_settings_shows_telegram_status(env, tmp_path, monkeypatch):
    db, client, tg, bot = env
    monkeypatch.setenv("HISOBOT_PAROL", "maxfiy")
    import app as webapp
    import sklad_routes
    from fastapi.testclient import TestClient
    from service import Percents, Service
    svc = Service(client, Percents(tmp_path / "f.json"), start_date=date(2015, 1, 1))
    svc.treating_doctors = lambda: {}
    svc.staff = lambda: []
    monkeypatch.setattr(webapp, "_service", svc)
    monkeypatch.setitem(sklad_routes._state, "db", db)
    monkeypatch.setitem(sklad_routes._state, "bot", bot)
    monkeypatch.setattr(webapp, "attempts", __import__("auth").Attempts())
    c = TestClient(webapp.app)
    c.post("/login", data={"login": "admin", "parol": "maxfiy"})
    add_person(db, "Havoxon", admin=1, taker=1)
    tok = add_person(db, "Sevinch", taker=1)
    db.run("UPDATE people SET chat_id=5, tg_name='Sevinch @sevi' WHERE token=?", (tok,))
    db.run("INSERT INTO suppliers(name, contact, token) VALUES('Ortho', 'Ismoiljon aka', ?)", (new_token(),))
    r = c.get("/sozlamalar")
    assert r.status_code == 200 and "Adminlar" in r.text and "Havoxon" in r.text and 'name="sklad_vaqti"' in r.text
    assert "Ismoiljon aka" not in r.text and "davomat_vaqti" not in r.text          # faqat sklad vaqti va adminlar
    # yangi admin: ulangan akkaunt (Sevinch) — o'sha odam admin ham bo'ladi
    sev = db.one("SELECT id FROM people WHERE chat_id=5")["id"]
    r = c.post("/sozlamalar/admin/qosh", data={"ism": "", "person": str(sev)})
    assert db.one("SELECT is_admin, is_super, is_taker FROM people WHERE id=?", (sev,))[:] == (1, 1, 1)
    r = c.post("/sozlamalar/admin/qosh", data={"ism": "Yangi Admin", "person": ""})
    assert "bir martalik havola" in r.text and db.one("SELECT is_super FROM people WHERE name='Yangi Admin'")["is_super"] == 1
    c.post(f"/sozlamalar/admin/{sev}/olib")
    assert db.one("SELECT is_admin, is_super FROM people WHERE id=?", (sev,))[:] == (0, 0)
    # sklad so'rovi: ro'yxat, olib tashlash / qo'shish (botda tugma), hozir jo'natish
    assert "📦 Sklad so'rovi" in r.text or "Sklad so" in c.get("/sozlamalar").text
    c.post(f"/sozlamalar/sklad/{sev}/olib")
    assert db.one("SELECT is_taker FROM people WHERE id=?", (sev,))["is_taker"] == 0 and "sizdan olindi" in str(tg.sent[-1])
    page = c.get("/sozlamalar").text
    assert f'<option value="{sev}">' in page and "Hozir jo'natish" in page
    c.post("/sozlamalar/sklad/qosh", data={"person": str(sev)})
    assert db.one("SELECT is_taker FROM people WHERE id=?", (sev,))["is_taker"] == 1 and "Sklad so'rovi" in str(tg.sent[-1])
    n = len(tg.sent)
    r = c.post("/sozlamalar/sklad/hozir")
    assert "1 ta xodimga yuborildi" in r.text and "skladdan nima oldingiz" in str(tg.sent[n:])
    bot.handle({"update_id": 999, "message": {"message_id": 1, "chat": {"id": 5, "type": "private"}, "from": {"id": 5},
                                              "text": "📦 Sklad so'rovi"}})
    assert "Ro'yxatni raqamlab" in str(tg.sent[-1])


def test_owner_photos_cloud_and_excel(env, tmp_path, monkeypatch):
    db, client, tg, bot = env
    stock.sync(db, client, date(2015, 1, 1), date(2026, 11, 8))
    monkeypatch.setenv("HISOBOT_PAROL", "maxfiy")
    import app as webapp
    import sklad_routes
    from fastapi.testclient import TestClient
    from service import Percents, Service
    svc = Service(client, Percents(tmp_path / "f.json"), start_date=date(2015, 1, 1))
    svc.treating_doctors = lambda: {}
    svc.staff = lambda: []
    monkeypatch.setattr(webapp, "_service", svc)
    monkeypatch.setitem(sklad_routes._state, "db", db)
    monkeypatch.setitem(sklad_routes._state, "bot", bot)
    monkeypatch.setattr(webapp, "attempts", __import__("auth").Attempts())
    c = TestClient(webapp.app)
    c.post("/login", data={"login": "admin", "parol": "maxfiy"})
    assert "Bosh admin belgilanmagan" in c.get("/sklad/bulut").text
    # sozlamalarda bosh admin → Telegram havolasi
    r = c.post("/sozlamalar", data={"klinika": "20", "owner_name": "Baxtishod"}, follow_redirects=True)
    owner = db.one("SELECT * FROM people WHERE is_owner=1")
    assert owner["name"] == "Baxtishod" and owner["is_admin"] == 1 and "🔗 Havola" in r.text
    c.post("/sozlamalar", data={"klinika": "20", "owner_name": "Baxtishod aka"})
    assert db.one("SELECT COUNT(*) n FROM people WHERE is_owner=1")["n"] == 1
    bot.handle(msg(300, f"/start {owner['token']}"))
    # rasm: begona odam yuborsa qabul qilinmaydi, bosh admin yuborsa bulutchaga tushadi
    png = bytes.fromhex("89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4890000000d49444154789c6360000002000154a24f5d0000000049454e44ae426082")
    bot.api.download = lambda fid: png
    photo = lambda chat, cap="": {"update_id": 9, "message": {"chat": {"id": chat}, "photo": [{"file_id": "a"}, {"file_id": "b"}],
                                                              "caption": cap, "from": {"id": chat}}}
    bot.handle(photo(999))
    assert "ro'yxatdan o'tmagansiz" in tg.last(999)[1] and db.one("SELECT COUNT(*) n FROM photo_inbox")["n"] == 0
    bot.handle(photo(300, "plomba"))
    bot.handle(photo(300))
    assert "bulutchaga tushdi (jami 2 ta)" in tg.last(300)[1]
    r = c.get("/sklad/bulut")
    assert r.text.count('class="cph"') == 2 and r.text.count('class="cpr"') == 2 and ">plomba<" in r.text
    ids = [x["id"] for x in db.q("SELECT id FROM photo_inbox ORDER BY id")]
    assert c.get(f"/sklad/bulut/rasm/{ids[0]}").content == png
    assert c.post("/sklad/bulut/biriktir", data={"photo_id": ids[0], "product_id": "1"}).json() == {"ok": True}
    assert c.get("/sklad/rasm/1").content == png
    r = c.get("/sklad/bulut")
    assert r.text.count('class="cph"') == 1 and r.text.count('class="cpr"') == 1
    # mahsulot rasmi o'chirilsa — bulutchaga qaytadi
    c.post("/sklad/rasm/1/ochirish")
    assert c.get("/sklad/rasm/1").status_code == 404
    assert db.one("SELECT COUNT(*) n FROM photo_inbox")["n"] == 2
    c.post(f"/sklad/bulut/{ids[1]}/ochirish")
    assert db.one("SELECT COUNT(*) n FROM photo_inbox")["n"] == 1
    # Excel
    x = c.get("/sklad/excel")
    assert x.status_code == 200 and x.content[:2] == b"PK" and "Sklad_" in x.headers["content-disposition"]
    import io
    from openpyxl import load_workbook
    ws = load_workbook(io.BytesIO(x.content)).active
    assert ws["B1"].value == "Mahsulot" and {ws["B2"].value, ws["B3"].value} == {"Kompozit plomba A2", "Anestetik Ubistezin"}


def _init(user_id, token="x"):
    import hashlib
    import hmac
    import time
    from urllib.parse import urlencode
    d = {"auth_date": str(int(time.time())), "user": json.dumps({"id": user_id, "first_name": "A"})}
    check = "\n".join(f"{k}={v}" for k, v in sorted(d.items()))
    key = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    d["hash"] = hmac.new(key, check.encode(), hashlib.sha256).hexdigest()
    return urlencode(d)


def test_tortma_mini_app_and_photo_tool(env, monkeypatch):
    import ichki
    import sklad_mini
    db, client, tg, bot = env
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "x")
    for pid, name in (("p1", "Kompozit A2"), ("p2", "ICC"), ("p3", "Mikroimplant")):
        db.run("INSERT INTO products(id, name, unit, qty) VALUES(?,?,?,10)", (pid, name, "ta"))
    # tortmalar: standart 4 ta; ro'yxatni o'zgartirish va mahsulotga qo'yish
    assert sklad_mini.tortmalar(db) == ["1-tortma", "2-tortma", "3-tortma", "4-tortma", "5-tortma"]
    sklad_mini.set_tortmalar(db, "1-tortma\n2-tortma\n\n5-tortma ")
    assert sklad_mini.tortmalar(db) == ["1-tortma", "2-tortma", "5-tortma"]
    sklad_mini.set_tortma(db, "p1", "1-tortma")
    sklad_mini.set_tortma(db, "p2", "5-tortma")
    # initData imzosi
    assert sklad_mini.check_init(_init(101))["id"] == 101
    assert sklad_mini.check_init(_init(101, "boshqa")) is None
    assert sklad_mini.check_init(_init(101).replace("101", "102")) is None
    # rasm: Claude URL bilan qo'yadi (jurnal, eski rasm bulutchaga, bekor qilish)
    png = b"\x89PNG\r\n\x1a\n" + b"0" * 50
    with pytest.raises(sklad_mini.PhotoError):
        sklad_mini.set_photo(db, "p1", "http://x/a.png", "Claude", get=lambda u: png)
    with pytest.raises(sklad_mini.PhotoError):
        sklad_mini.set_photo(db, "p1", "https://x/a.html", "Claude", get=lambda u: b"<html>")
    r1 = sklad_mini.set_photo(db, "p1", "https://x/a.png", "Claude", get=lambda u: png)
    r2 = sklad_mini.set_photo(db, "p1", "https://x/b.jpg", "Claude", get=lambda u: b"\xff\xd8\xff" + b"1" * 20)
    assert r2["eski_rasm_bulutchada"] and db.one("SELECT mime FROM product_photos")["mime"] == "image/jpeg"
    assert ichki.undo(db, None, r2["jurnal_id"], "admin").startswith("Rasm olib tashlandi, eski rasm qaytarildi")
    assert db.one("SELECT mime FROM product_photos")["mime"] == "image/png"
    assert db.one("SELECT COUNT(*) n FROM photo_inbox")["n"] == 0 and r1["jurnal_id"]
    import base64 as _b
    r3 = sklad_mini.set_photo(db, "p2", None, "Claude", b64="data:image/png;base64," + _b.b64encode(png).decode())
    assert r3["mahsulot_id"] == "p2" and db.one("SELECT mime FROM product_photos WHERE product_id='p2'")["mime"] == "image/png"
    for bad in ("!!!", _b.b64encode(b"<svg>").decode()):
        with pytest.raises(sklad_mini.PhotoError):
            sklad_mini.set_photo(db, "p2", None, "Claude", b64=bad)
    with pytest.raises(sklad_mini.PhotoError):
        sklad_mini.set_photo(db, "p2", None, "Claude")
    assert ichki.undo(db, None, r3["jurnal_id"], "admin") == "Rasm olib tashlandi"
    # katalog: rasm havolasi imzolangan
    cat = sklad_mini.catalog(db)
    it = {i["id"]: i for i in cat["items"]}
    assert it["p1"]["tortma"] == "1-tortma" and it["p3"]["tortma"] == "" and it["p1"]["rasm"].startswith("/mini/rasm/p1?k=")
    assert sklad_mini.photo_ok("p1", it["p1"]["rasm"].split("k=")[1]) and not sklad_mini.photo_ok("p2", it["p1"]["rasm"].split("k=")[1])
    # Mini App'dan tanlash → hisobot va admin xabari
    t_ali, t_boss = add_person(db, "Ali", taker=1), add_person(db, "Boss", admin=1)
    bot.handle(msg(101, f"/start {t_ali}"))
    bot.handle(msg(103, f"/start {t_boss}"))
    bot.ask_takers()
    p = db.one("SELECT * FROM people WHERE name='Ali'")
    rid, ids = sklad_mini.save_picked(db, p, [{"id": "p1", "qty": 2}, {"id": "p2", "qty": "1"}, {"id": "yoq", "qty": 1},
                                             {"id": "p3", "qty": 0}])
    bot.after_picked(p, rid, ids)
    assert len(ids) == 2 and db.one("SELECT status FROM reports WHERE id=?", (rid,))["status"] == "adminda"
    assert db.one("SELECT COUNT(*) n FROM reports")["n"] == 1          # so'rov hisobotiga qo'shildi, yangisi ochilmadi
    assert "Kompozit A2 — 2 ta" in tg.last(103)[1] and "rasmli" in tg.last(103)[1]
    assert tg.last(101)[1].startswith("Rahmat") and db.state(101) == {}
    with pytest.raises(ValueError):
        sklad_mini.save_picked(db, p, [])


def test_mini_routes(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "x")
    import app as appmod
    import sklad_routes
    db = DB(":memory:")
    monkeypatch.setitem(sklad_routes._state, "db", db)
    monkeypatch.setitem(sklad_routes._state, "bot", None)
    c = TestClient(appmod.app)
    db.run("INSERT INTO products(id, name, unit, qty, tortma) VALUES('p1','Kompozit','ta',5,'1-tortma')")
    db.run("INSERT INTO people(name, is_taker, token, chat_id) VALUES('Ali',1,'t',555)")
    assert c.post("/mini/sklad/data", json={"init": "yomon"}).status_code == 403
    assert c.post("/mini/sklad/data", json={"init": _init(999)}).status_code == 403
    d = c.post("/mini/sklad/data", json={"init": _init(555)}).json()
    assert d["ism"] == "Ali" and d["items"][0]["tortma"] == "1-tortma"
    assert "Skladdan" in c.get("/mini/sklad").text or c.get("/mini/sklad").status_code == 200
    r = c.post("/mini/sklad/yuborish", json={"init": _init(555), "items": [{"id": "p1", "qty": 3}]})
    assert r.status_code == 200 and r.json()["soni"] == 1
    assert c.get("/mini/rasm/p1?k=notogri").status_code == 404


def test_oylik_solishtiruv_rows(env):
    import barmoq
    import oylik_xabar
    db, client, tg, bot = env
    db.run("INSERT INTO qurilma_users(serial,user_id,name,oylik_turi,fiks_oylik) VALUES('S','6','Havoxon','fiks',2700000)")
    for d in ("2026-12-21", "2026-12-28", "2026-12-29"):   # 21.12 — hisob boshidan (27.12) oldin, hisoblanmaydi
        db.run("INSERT INTO qurilma_loglari(serial,user_id,vaqt,real_vaqt,keldi_at) VALUES('S','6',?,?,'x')", (d + " 08:00:00",) * 2)
    rows = {r["user_id"]: r for r in oylik_xabar.rows(db, "2026-12-18", "2026-12-31")}
    assert rows["6"]["summa"] == 200000 and "2 kun keldi" in rows["6"]["izoh"]
    assert not hasattr(oylik_xabar, "send")                        # «Oylik berildi» olib tashlangan
    bot.handle(msg(201, "x"))
    bot.handle(btn(201, "ol:ok:1"))                                 # eski tugma — hech narsa qilmaydi
    assert barmoq.work_days(2026, 12) == 27


def test_oylik_check():
    import sqlite3
    import oylik_xabar as o
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE spendings (id TEXT, date TEXT, amount REAL, supplier TEXT, period_from TEXT, period_to TEXT)")
    conn.execute("INSERT INTO spendings VALUES('1','2026-12-24',400000,'Havoxon','2026-12-18','2026-12-24')")
    assert o.cc_written(conn, "Havoxon", "2026-12-18", "2026-12-24") == 400000
    assert o.cc_written(conn, "Senich", "2026-12-18", "2026-12-24") == 0
    r = {"turi": "fiks", "summa": 490000, "kontragent": "Havoxon", "cc": 400000}
    assert o.check(r).startswith("Mos emas: hisob 490 000, Cliniccards'da 400 000") and "kam yozilgan" in o.check(r)
    assert o.check({**r, "cc": 489500}) == ""
    assert "hali yozilmagan" in o.check({**r, "cc": 0.0})
    assert "Kontragent tanlanmagan" in o.check({**r, "kontragent": None, "cc": None})
