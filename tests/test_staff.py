"""Shifokor bo'lmagan xodimlar: maosh shabloni, davomat boti, grafik va 20/25/55 taqsimoti."""
import sys
from datetime import date
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import staff  # noqa: E402
from bot import Bot, TelegramAPI  # noqa: E402
from db import DB, new_token, now  # noqa: E402
from test_sklad import FakeTG, btn, msg  # noqa: E402


def add_worker(db, name, daily, extra, position="Assistent"):
    return db.run("INSERT INTO workers(full_name, position, daily_rate, extra_rate, created_at) VALUES(?,?,?,?,?)",
                  (name, position, daily, extra, now()))


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("DAM_OLISH_KUNLARI", "6")  # yakshanba
    db = DB(":memory:")
    tg = FakeTG()
    bot = Bot(db, TelegramAPI("x", transport=httpx.MockTransport(tg)), "Biodent")
    bot.identify()
    return db, tg, bot


def test_payroll_rules(env):
    db, tg, bot = env
    a = add_worker(db, "Aziza", 150000, 50000)
    b = add_worker(db, "Bekzod", 120000, 40000, "Haydovchi")
    # 2026-11-13 juma (oddiy kun), 2026-11-15 yakshanba (dam olish kuni)
    staff.save_day(db, "2026-11-13", True, [a, b], [b], None)   # Bekzod normadan ko'p
    staff.save_day(db, "2026-11-15", True, [a], [], None)       # dam olish kuni ishladi → qo'shimcha
    staff.save_day(db, "2026-11-14", False, [], [], None)
    pays = {w.worker["full_name"]: w for w in staff.payroll(db, date(2026, 11, 1), date(2026, 11, 30))}
    assert pays["Aziza"].worked == ["2026-11-13", "2026-11-15"] and pays["Aziza"].extra_days == ["2026-11-15"]
    assert pays["Aziza"].total == 2 * 150000 + 50000
    assert pays["Bekzod"].total == 120000 + 40000
    assert staff.payroll_total(db, date(2026, 11, 1), date(2026, 11, 30)) == 510000
    # dam olish kunida "normadan ko'p" ham belgilansa, qo'shimcha baribir bir marta
    staff.set_mark(db, "2026-11-15", a, "qoshimcha")
    assert staff.payroll(db, date(2026, 11, 15), date(2026, 11, 15))[0].total == 200000
    staff.set_mark(db, "2026-11-15", a, "yoq")
    assert staff.payroll_total(db, date(2026, 11, 15), date(2026, 11, 15)) == 0
    # faol bo'lmagan va ishlamagan xodim ro'yxatdan chiqadi, ishlagani qoladi
    db.run("UPDATE workers SET active=0")
    assert [w.worker["full_name"] for w in staff.payroll(db, date(2026, 11, 1), date(2026, 11, 30))] == ["Aziza", "Bekzod"]
    assert staff.payroll(db, date(2026, 12, 1), date(2026, 12, 31)) == []


def test_attendance_bot(env, monkeypatch):
    """12:00 da «klinika ishladimi?» → har xodim: ✅ Keldi · ❌ Kelmadi · ➕ Qo'shimcha; natija super adminga."""
    db, tg, bot = env
    a, b, c = add_worker(db, "Aziza", 150000, 50000), add_worker(db, "Bekzod", 120000, 40000), add_worker(db, "Dilshod", 100000, 30000)
    tok, boss, sup, tok2 = new_token(), new_token(), new_token(), new_token()
    db.run("INSERT INTO people(name, is_attendance, token) VALUES(?,?,?)", ("Ma'mura", 1, tok))
    db.run("INSERT INTO people(name, is_attendance, token) VALUES(?,?,?)", ("Havoxon", 1, tok2))
    db.run("INSERT INTO people(name, is_admin, token) VALUES(?,?,?)", ("Bosh shifokor", 1, boss))
    db.run("INSERT INTO people(name, is_super, token) VALUES(?,?,?)", ("Men", 1, sup))
    for chat, t in ((301, tok), (302, boss), (303, sup), (304, tok2)):
        bot.handle(msg(chat, f"/start {t}"))
    assert "kunlik davomat" in tg.last(301)[1]
    monkeypatch.setattr("bot.today", lambda: "2026-11-13")
    day = "2026-11-13"
    assert bot.ask_attendance() == 2
    chat, text, buttons = tg.last(301)
    assert "klinika ishladimi" in text and "13.11.2026" in text
    assert buttons == [f"att:w:{day}:1", f"att:w:{day}:0"]
    bot.handle(btn(301, f"att:w:{day}:1"))                # ishladi → xodimlar ro'yxati
    chat, text, buttons = tg.last(301)
    assert "Qaysi xodim ishga keldi" in text
    assert f"att:s:{day}:{a}:keldi" in buttons and f"att:s:{day}:{a}:qoshimcha" in buttons
    assert not any(x.endswith(":kam") for x in buttons) and f"att:save:{day}" in buttons
    assert not any(x.startswith("att:off") for x in buttons)
    bot.handle(btn(301, f"att:s:{day}:{c}:yoq"))         # Dilshod kelmadi
    bot.handle(btn(301, f"att:s:{day}:{b}:qoshimcha"))   # Bekzod qo'shimcha
    bot.handle(btn(301, f"att:s:{day}:{a}:kam"))         # eski tugma — oddiy «keldi» bo'ladi
    assert db.state(301)["marks"] == {str(a): "keldi", str(b): "qoshimcha", str(c): "yoq"}
    bot.handle(btn(301, f"att:save:{day}"))
    final = [m for m in tg.sent if m[0] == 301][-1][1]
    assert "Aziza: ✅ keldi — 150 000" in final and "Bekzod: ➕ ko'proq ishladi — 160 000" in final
    assert "Dilshod: ❌ kelmadi" in final and "Jami: 310 000" in final
    assert {r["worker_id"]: r["extra"] for r in db.q("SELECT * FROM attendance")} == {a: 0, b: 1}
    assert not [m for m in tg.sent if m[0] == 302 and "Davomat" in m[1]]   # admin vazifasi hozircha o'chirilgan
    assert tg.last(303)[2] == [f"att:e:{day}"] and "Yubordi: Ma'mura" in tg.last(303)[1]
    assert bot.ask_attendance() == 0                                     # bugun allaqachon javob berilgan
    # ikkinchi davomatchi kechroq bossa — o'zgartirmaydi
    bot.handle(btn(304, f"att:w:{day}:1"))
    assert "allaqachon yubordi" in tg.last(304)[1]
    bot.handle(btn(304, f"att:w:{day}:0"))
    assert db.one("SELECT worked FROM clinic_days WHERE day=?", (day,))["worked"] == 1
    # oddiy xodim tahrirlay olmaydi, super admin tahrirlaydi
    bot.handle(btn(301, f"att:e:{day}"))
    assert "faqat super admin" in tg.last(301)[1]
    bot.handle(btn(303, f"att:e:{day}"))
    assert "klinika ishladimi" in tg.last(303)[1] and tg.last(303)[2] == [f"att:w:{day}:1", f"att:w:{day}:0"]
    bot.handle(btn(303, f"att:w:{day}:1"))
    assert "tahrirlash" in tg.last(303)[1] and db.state(303)["marks"][str(c)] == "yoq"
    bot.handle(btn(303, f"att:s:{day}:{c}:keldi"))
    bot.handle(btn(303, f"att:save:{day}"))
    assert {r["worker_id"]: r["extra"] for r in db.q("SELECT * FROM attendance")} == {a: 0, b: 1, c: 0}
    assert "Kerak bo'lsa yana tahrirlang" in tg.last(303)[1]
    # boshqa kuni: klinika ishlamadi — shu bilan tugaydi
    monkeypatch.setattr("bot.today", lambda: "2026-11-14")
    bot.ask_attendance()
    bot.handle(btn(301, "att:w:2026-11-14:0"))
    assert "ishlamadi" in [m for m in tg.sent if m[0] == 301][-1][1]
    assert db.one("SELECT worked FROM clinic_days WHERE day='2026-11-14'")["worked"] == 0
    assert "ishlamadi" in tg.last(303)[1] and tg.last(303)[2] == ["att:e:2026-11-14"]
    # davomat vazifasi yo'q odam tugmani bossa — hech narsa
    bot.handle(btn(302, "att:save:2026-11-15"))
    assert not db.one("SELECT 1 FROM clinic_days WHERE day='2026-11-15'")
    # dam olish kuni kamroq ishlagan (faqat dasturda) — qo'shimcha yo'q, ayriladi
    staff.set_mark(db, "2026-11-15", a, "kam")
    assert staff.payroll(db, date(2026, 11, 15), date(2026, 11, 15))[0].total == 100000


def test_staff_pages(env, tmp_path, monkeypatch):
    db, tg, bot = env
    monkeypatch.setenv("HISOBOT_PAROL", "maxfiy")
    import app as webapp
    import sklad_routes
    from fastapi.testclient import TestClient
    from test_hisobot import fake_api
    from client import CliniccardsClient, RateLimiter
    from service import Percents, Service
    client = CliniccardsClient("test-token", base_url="https://cliniccards.test/api",
                               transport=httpx.MockTransport(fake_api), limiter=RateLimiter(1000, 1))
    p = Percents(tmp_path / "f.json")
    p.save({"501": 25, "502": 25})
    monkeypatch.setattr(webapp, "_service", Service(client, p, start_date=date(2015, 1, 1)))
    monkeypatch.setitem(sklad_routes._state, "db", db)
    monkeypatch.setitem(sklad_routes._state, "bot", bot)
    monkeypatch.setattr(webapp, "attempts", __import__("auth").Attempts())
    c = TestClient(webapp.app)
    c.post("/login", data={"login": "admin", "parol": "maxfiy"})

    # ⚙ oynasi: barcha xodimlar bir yo'la saqlanadi
    form = {"id": ["", ""], "name": ["Aziza Karimova", "Bekzod Aliyev"], "pos": ["Assistent", "Haydovchi"],
            "daily": ["150000", "120000"], "extra": ["50000", "40000"], "tg": ["@aziza_k", ""]}
    r = c.post("/xodimlar/saqlash", data=form, follow_redirects=True)
    assert "Aziza Karimova" in r.text and "Saqlandi" in r.text
    assert db.one("SELECT tg FROM workers WHERE full_name='Aziza Karimova'")["tg"] == "@aziza_k"
    wid = db.one("SELECT id FROM workers WHERE full_name='Aziza Karimova'")["id"]
    bid = db.one("SELECT id FROM workers WHERE full_name='Bekzod Aliyev'")["id"]
    bad = {"id": [""], "name": ["X"], "pos": [""], "daily": ["100000"], "extra": ["0"], "tg": ["abc"]}
    assert c.post("/xodimlar/saqlash", data=bad).status_code == 400            # noto'g'ri Telegram
    assert c.post("/xodimlar/saqlash", data={**bad, "tg": [""], "daily": ["-5"]}).status_code == 400
    # Bekzod ro'yxatdan olib tashlansa — faol emas, lekin o'chmaydi
    c.post("/xodimlar/saqlash", data={"id": [str(wid)], "name": ["Aziza Karimova"], "pos": ["Assistent"],
                                     "daily": ["150000"], "extra": ["50000"], "tg": ["@aziza_k"]})
    assert db.one("SELECT active FROM workers WHERE id=?", (bid,))["active"] == 0
    assert c.get("/maosh-xodimlar?oy=2026-11", follow_redirects=False).headers["location"] == "/xodimlar?oy=2026-11"

    for day, state in (("2026-11-13", "keldi"), ("2026-11-15", "keldi"), ("2026-11-10", "qoshimcha")):
        c.post("/grafik/belgi", data={"day": day, "worker_id": wid, "state": state, "back": "/grafik?oy=2026-11"})
    r = c.get("/grafik?oy=2026-11")
    assert r.status_code == 200 and "550 000" in r.text      # 3 × 150 000 + 2 × 50 000 (yakshanba va qo'shimcha)
    assert c.get("/grafik?dan=2026-01-01&gacha=2026-12-31").status_code == 400
    assert "550 000" in c.get("/xodimlar?oy=2026-11").text
    assert "🩺 Shifokorlar" in c.get("/xodimlar?oy=2026-11").text

    # xarajatlarda klinika 410 000 + shifokorlar 450 000 + xodimlar 550 000 + material 900 000
    x = c.get("/xarajatlar?oy=2026-11").text
    assert "550 000" in x and "Hamshiralar maoshi" in x
    assert "2 310 000" in c.get("/?oy=2026-11").text

    # xodim vazifalari: ish vazifalari va botdagi vazifa
    c.post(f"/vazifalar/{wid}/qosh", data={"text": "Asboblarni sterilizatsiya qilish"})
    r = c.get("/vazifalar")
    assert "Asboblarni sterilizatsiya qilish" in r.text
    tid = db.one("SELECT id FROM worker_tasks")["id"]
    c.post(f"/vazifalar/{wid}/rol", data={"role": "is_attendance", "on": "1"})
    person = db.one("SELECT * FROM people WHERE worker_id=?", (wid,))
    assert person["is_attendance"] == 1 and person["name"] == "Aziza Karimova"
    assert "https://t.me/biodent_test_bot?start=" in c.get("/vazifalar").text
    c.post(f"/vazifalar/{wid}/rol", data={"role": "is_attendance"})
    assert db.one("SELECT is_attendance FROM people WHERE worker_id=?", (wid,))["is_attendance"] == 0
    assert c.post(f"/vazifalar/{wid}/rol", data={"role": "chat_id", "on": "1"}).status_code == 400
    c.post(f"/vazifalar/ochir/{tid}")
    assert db.one("SELECT count(*) AS n FROM worker_tasks")["n"] == 0

    # Telegram bot bo'limi
    assert "Suhbatlar" in c.get("/bot").text and "Davomat" in c.get("/bot?chat=Davomat").text
    c.post("/bot/xodimlar", data={"name": "Ma'mura", "is_attendance": "1"})
    assert db.one("SELECT is_attendance FROM people WHERE name=?", ("Ma'mura",))["is_attendance"] == 1
    assert "Davomat so'rovini hozir yuborish" in c.get("/bot/xodimlar").text


def test_diagnostics_page(env, monkeypatch, tmp_path):
    db, tg, bot = env
    monkeypatch.setenv("HISOBOT_PAROL", "maxfiy")
    import app as webapp
    import sklad_routes
    from fastapi.testclient import TestClient
    from test_sklad import fake_cc
    from client import CliniccardsClient, RateLimiter
    from service import Percents, Service
    client = CliniccardsClient("t", base_url="https://cc.test/api", transport=httpx.MockTransport(fake_cc),
                               limiter=RateLimiter(1000, 1))
    monkeypatch.setattr(webapp, "_service", Service(client, Percents(tmp_path / "f.json"), start_date=date(2015, 1, 1)))
    monkeypatch.setitem(sklad_routes._state, "db", db)
    monkeypatch.setitem(sklad_routes._state, "bot", bot)
    monkeypatch.setattr(webapp, "attempts", __import__("auth").Attempts())
    c = TestClient(webapp.app)
    c.post("/login", data={"login": "admin", "parol": "maxfiy"})
    r = c.get("/sklad/diagnostika?oy=36")
    assert r.status_code == 200
    for text in ("INCOME", "OUTCOME", "MOVE", "Dental Market", "Misol: INCOME", "Kompozit plomba A2"):
        assert text in r.text, text


def test_worker_links_by_telegram_id_or_username(env):
    db, tg, bot = env
    a = add_worker(db, "Dilnoza", 100000, 50000)
    b = add_worker(db, "Sevinch", 100000, 50000)
    db.run("UPDATE workers SET tg='5012345678' WHERE id=?", (a,))
    db.run("UPDATE workers SET tg='@Sevinch_M' WHERE id=?", (b,))
    bot.handle({"update_id": 1, "message": {"chat": {"id": 5012345678}, "text": "/start", "from": {"id": 5012345678}}})
    assert "Dilnoza, siz Biodent botiga ulandingiz" in tg.last(5012345678)[1]
    assert db.one("SELECT chat_id FROM people WHERE worker_id=?", (a,))["chat_id"] == 5012345678
    bot.handle({"update_id": 2, "message": {"chat": {"id": 777}, "text": "/start", "from": {"id": 777, "username": "sevinch_m"}}})
    assert db.one("SELECT chat_id FROM people WHERE worker_id=?", (b,))["chat_id"] == 777
    # yana /start — ikkinchi people yozuvi yaratilmaydi
    bot.handle({"update_id": 3, "message": {"chat": {"id": 777}, "text": "/start", "from": {"id": 777, "username": "sevinch_m"}}})
    assert db.one("SELECT COUNT(*) n FROM people WHERE worker_id=?", (b,))["n"] == 1
    # notanish odam
    bot.handle({"update_id": 4, "message": {"chat": {"id": 999}, "text": "/start", "from": {"id": 999}}})
    assert "Siz kimsiz" in tg.last(999)[1]   # bot tanimagan odamdan ismini so'raydi
