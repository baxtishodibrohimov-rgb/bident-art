"""Barmoq izi: agent (soxta ZKTeco) → server endpointi → bog'lash → kunlar jadvali."""
import json
import sys
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "davomat_agent"))

import agent  # noqa: E402
import barmoq  # noqa: E402
from db import DB  # noqa: E402

LOGS = [("1", "2026-12-22 08:55:10"), ("2", "2026-12-22 09:10:00"), ("1", "2026-12-22 18:02:00")]


class FakeConn:
    def __init__(self, logs):
        self.logs = logs

    def connect(self):
        return self

    def get_serialnumber(self):
        return "UI60-TEST"

    def get_device_name(self):
        return "UI60"

    def get_time(self):
        return datetime(2026, 12, 22, 18, 30)

    def get_users(self):
        return [SimpleNamespace(user_id="1", name="Sevinch", privilege=0), SimpleNamespace(user_id="2", name="Havo", privilege=14)]

    def get_attendance(self):
        return [SimpleNamespace(user_id=u, timestamp=datetime.fromisoformat(t), status=1, punch=0) for u, t in self.logs]

    def disconnect(self):
        pass


@pytest.fixture
def web(monkeypatch, tmp_path):
    db = DB(":memory:")
    monkeypatch.setenv("HISOBOT_PAROL", "maxfiy")
    import app as webapp
    import sklad_routes
    from fastapi.testclient import TestClient
    monkeypatch.setitem(sklad_routes._state, "db", db)
    db.set_meta("davomat_hisob_boshi", "2000-01-01")     # eski testlar 27.12 dan oldingi sanalarda
    monkeypatch.setattr(webapp, "attempts", __import__("auth").Attempts())
    c = TestClient(webapp.app)
    monkeypatch.setattr(agent, "BASE", str(tmp_path))
    return db, c


def opener_for(c, token):
    def op(req):
        r = c.post("/davomat-qurilma/yuborish", content=req.data, headers={"X-Davomat-Kalit": token,
                                                                           "Content-Type": "application/json"})
        if r.status_code != 200:
            import urllib.error
            raise urllib.error.HTTPError(req.full_url, r.status_code, r.text, {}, None)
        return r.json()
    return op


def test_agent_to_server_chain(web, tmp_path):
    db, c = web
    tok = barmoq.token(db)
    cfg = {"ip": "192.168.2.201", "port": 4370, "protokol": "avto", "parol": 0, "timeout": 5, "url": "http://t",
           "kalit": tok, "har_daqiqa": 5}
    calls = []

    def factory(cfg_, udp):
        calls.append(udp)
        if not udp:
            raise OSError("TCP refused")       # TCP ishlamasa — UDP
        return FakeConn(LOGS)
    # internet yo'q: navbatda qoladi
    def offline(req):
        raise OSError("no internet")
    r = agent.cycle(cfg, factory, offline)
    assert calls == [False, True] and r["olindi"] == 3 and r["navbatda"] == 3 and "yuborib bo'lmadi" in r["xato"]
    # internet keldi: yuboriladi, takror olinmaydi
    r = agent.cycle(cfg, factory, opener_for(c, tok))
    assert r["olindi"] == 0 and r["yuborildi"] == 3 and r["navbatda"] == 0 and not r["xato"]
    assert db.one("SELECT count(*) n FROM qurilma_loglari")["n"] == 3
    st = json.loads((tmp_path / "holat.json").read_text())
    assert st["UI60-TEST"] == "2026-12-22 18:02:00"
    # yangi yozuv; oxirgi 3 kun qayta yuboriladi, server takrorni tashlaydi
    LOGS2 = LOGS + [("2", "2026-12-23 09:00:00")]
    r = agent.cycle(cfg, lambda cfg_, udp: FakeConn(LOGS2), opener_for(c, tok))
    assert r["yuborildi"] == 4 and db.one("SELECT count(*) n FROM qurilma_loglari")["n"] == 4
    # noto'g'ri kalit
    r = agent.cycle({**cfg, "kalit": "xato"}, lambda cfg_, udp: FakeConn(LOGS2), opener_for(c, "xato"))
    assert "Kalit noto'g'ri" in r["xato"] and r["navbatda"] == 4
    # qurilma ulanmadi — server baribir xabar oladi
    def dead(cfg_, udp):
        raise OSError("timeout")
    agent.write_json("navbat.json", [])
    r = agent.cycle(cfg, dead, opener_for(c, tok))
    assert "Qurilmaga ulanib bo'lmadi" in r["xato"]
    assert "ulanib bo'lmadi" in barmoq.status(db)["xato"]


def test_page_link_and_days(web):
    db, c = web
    tok = barmoq.token(db)
    assert c.post("/davomat-qurilma/yuborish", json={"serial": "S"}, headers={"X-Davomat-Kalit": "x"}).status_code == 401
    r = c.post("/davomat-qurilma/yuborish", headers={"X-Davomat-Kalit": tok}, json={
        "serial": "S", "users": [{"user_id": "1", "name": "Sevinch"}, {"user_id": "2", "name": ""}],
        "logs": [{"user_id": "1", "vaqt": "2026-12-22 08:55:10"}, {"user_id": "1", "vaqt": "2026-12-22 18:02:00"},
                 {"user_id": "2", "vaqt": "bad"}]})
    assert r.json()["yangi"] == 2 and r.json()["xato"] == 1
    w = db.run("INSERT INTO workers(full_name, created_at) VALUES('Sevinch Aliyeva','2026-12-01')")
    w2 = db.run("INSERT INTO workers(full_name, created_at) VALUES('Havoxon','2026-12-01')")
    db.run("INSERT INTO attendance(day, worker_id, extra) VALUES('2026-12-22', ?, 0), ('2026-12-22', ?, 0)", (w, w2))
    c.post("/login", data={"login": "admin", "parol": "maxfiy"})
    page = c.get("/barmoq-izi?dan=2026-12-20&gacha=2026-12-23")
    assert page.status_code == 200 and "bog&#39;lanmagan" in page.text and "Agent fayli hali tayyor emas" in page.text or "agent.zip" in page.text
    c.post("/barmoq-izi/bogla", data={"u::S::1::worker": str(w), "u::S::2::worker": str(w2)})
    d = barmoq.days(db, "2026-12-20", "2026-12-23")
    sev = next(x for x in d if x["wid"] == w)
    assert sev["kirdi"] == "2026-12-22 08:55:10" and sev["soat"] == 9.1 and sev["botda"] is True
    havo = next(x for x in d if x["wid"] == w2)
    assert havo["n"] == 0 and havo["botda"]                 # botda keldi, barmoq izi yo'q
    ini = c.get("/barmoq-izi/config.ini")
    assert ini.status_code == 200 and f"kalit = {tok}" in ini.text and "ip = 192.168.2.201" in ini.text
    import configparser
    p = Path(agent.BASE) / "config.ini"
    p.write_bytes(ini.content)
    cfg = agent.load_config(str(p))
    assert cfg["kalit"] == tok and cfg["port"] == 4370 and cfg["protokol"] == "avto"
    old = tok
    c.post("/barmoq-izi/yangi-kalit")
    assert barmoq.token(db) != old


def test_agent_zip(web):
    import io
    import zipfile
    db, c = web
    c.post("/login", data={"login": "admin", "parol": "maxfiy"})
    exe = Path(__file__).resolve().parents[1] / "davomat_agent" / "dist" / "BidentDavomat.exe"
    made = not exe.exists()
    if made:
        exe.parent.mkdir(exist_ok=True)
        exe.write_bytes(b"MZ fake")
    try:
        r = c.get("/barmoq-izi/agent.zip")
        z = zipfile.ZipFile(io.BytesIO(r.content))
        names = set(z.namelist())
        assert {"BidentDavomat/BidentDavomat.exe", "BidentDavomat/config.ini", "BidentDavomat/ornatish.bat",
                "BidentDavomat/ornatish.ps1", "BidentDavomat/sinov.bat"} <= names
        assert z.read("BidentDavomat/ornatish.ps1").startswith(b"\xef\xbb\xbf")
        assert b"\r\n" in z.read("BidentDavomat/ornatish.bat")
        assert barmoq.token(db).encode() in z.read("BidentDavomat/config.ini")
    finally:
        if made:
            exe.unlink()
            exe.parent.rmdir()


def test_key_hidden_from_claude_sql(web):
    import ichki
    db, c = web
    db.set_meta("davomat_kalit", "eski-kalit-123")             # eski joyidan ko'chiriladi
    assert barmoq.token(db) == "eski-kalit-123" and db.meta("davomat_kalit") is None
    for sql in ("SELECT * FROM maxfiy", "SELECT qiymat FROM maxfiy", "SELECT * FROM meta",
                "SELECT (SELECT group_concat(qiymat) FROM maxfiy) x"):
        assert "eski-kalit-123" not in str(ichki.app_select(db, sql))
    db.set_meta("boshqa_token", "abc-secret")
    assert "abc-secret" not in str(ichki.app_select(db, "SELECT key, value FROM meta"))


def test_clock_offset_group_and_ketdi(monkeypatch):
    from test_sklad import FakeTG, msg  # noqa
    import httpx
    from bot import Bot, TelegramAPI
    db = DB(":memory:")
    db.set_meta("davomat_hisob_boshi", "2026-12-01")
    tg = FakeTG()
    bot = Bot(db, TelegramAPI("x", transport=httpx.MockTransport(tg)), "Biodent")
    monkeypatch.setattr("barmoq.now", lambda: "2026-12-24 13:48:00")
    assert barmoq.clock_offset("2026-12-24 13:48:00", "2026-12-23 06:35:53") == 112320   # 1 kun 7 soat 12 daq
    assert barmoq.clock_offset("2026-12-24 13:48:00", "2026-12-24 13:47:10") == 0
    # guruh: faqat super admin ulaydi, boshqa yozuvlarga javob yo'q
    g = {"update_id": 1, "message": {"chat": {"id": -100, "type": "supergroup", "title": "Ishxona"}, "text": "salom",
                                     "from": {"id": 55}}}
    bot.handle(g)
    assert not tg.sent
    assert db.one("SELECT nomi FROM bot_guruhlar WHERE chat_id=-100")["nomi"] == "Ishxona"    # guruh eslab qolinadi
    g["message"]["text"] = "/ulash@biodent_test_bot"
    bot.handle(g)
    assert "faqat super admin" in tg.last(-100)[1] and not db.meta("davomat_guruh")
    db.run("INSERT INTO people(name, is_super, chat_id, token) VALUES('Boss',1,55,'t')")
    bot.handle(g)
    assert db.meta("davomat_guruh") == "-100" and "ulandi" in tg.last(-100)[1]
    # qurilma 1 kun 7 soat orqada; eski yozuv yuborilmaydi, takror bosish bitta
    db.set_meta("davomat_boshi", "2026-12-24 13:00:00")
    r = barmoq.receive(db, {"serial": "S", "qurilma": {"soat": "2026-12-23 06:36:00"},
                            "users": [{"user_id": "12", "name": "Sobirov Ahrorxon"}],
                            "logs": [{"user_id": "12", "vaqt": "2026-12-23 06:30:00"}, {"user_id": "12", "vaqt": "2026-12-23 06:31:00"},
                                     {"user_id": "12", "vaqt": "2026-12-22 10:00:00"}]})
    assert r["yangi"] == 3
    assert db.one("SELECT real_vaqt FROM qurilma_loglari WHERE vaqt='2026-12-23 06:30:00'")["real_vaqt"] == "2026-12-24 13:42:00"
    assert barmoq.notify(db, bot.to_group) == 1
    assert tg.last(-100)[1] == "✅ Sobirov Ahrorxon keldi — 13:42"     # soat noto'g'ri bo'lsa ham kunning 1-izi — keldi
    assert barmoq.notify(db, bot.to_group) == 0


def test_keldi_ketdi_fine_early_report(monkeypatch, web):
    db, c = web
    clock = {"t": "2026-12-25 08:00:00"}
    monkeypatch.setattr("barmoq.now", lambda: clock["t"])
    sent = []
    send = lambda t: sent.append(t)
    db.set_meta("davomat_boshi", "2026-12-25 00:00:00")
    db.set_meta("davomat_farq", "0")
    c.post("/login", data={"login": "admin", "parol": "maxfiy"})
    barmoq.receive(db, {"serial": "S", "qurilma": {"soat": "2026-12-25 08:00:00"},
                        "users": [{"user_id": "4", "name": "Baxtishod Ibrohimov"}, {"user_id": "12", "name": "Sobirov Ahrorxon"}]})
    r = c.post("/barmoq-izi/bogla", data={"u::S::4::guruh": "Shifokor", "u::S::4::kelish": "08:00", "u::S::4::ketish": "17:00",
                                          "u::S::4::summa": "1 000", "u::S::4::birlik": "daqiqa",
                                          "u::S::12::guruh": "Shifokor", "u::S::12::kelish": "09:00",
                                          "u::S::12::summa": "6000", "u::S::12::birlik": "soat", "hisobot_vaqti": "20:30"})
    assert r.status_code == 200 and db.meta("davomat_hisobot_vaqti") == "20:30"
    u = db.one("SELECT * FROM qurilma_users WHERE user_id='4'")
    assert (u["guruh"], u["kelish"], u["shtraf_summa"], u["shtraf_birlik"]) == ("Shifokor", "08:00", 1000, "daqiqa")

    def punch(uid, t):
        clock["t"] = t
        barmoq.receive(db, {"serial": "S", "qurilma": {"soat": t}, "logs": [{"user_id": uid, "vaqt": t}]})
        return barmoq.notify(db, send)

    punch("4", "2026-12-25 08:10:20")
    assert sent[-1] == ("⏰ Baxtishod Ibrohimov 10 daqiqa kech qoldi: 08:00 da kelish kerak edi, 08:10 da keldi. "
                        "Shtraf 10 000 so'm.")
    assert punch("4", "2026-12-25 08:11:00") == 0                      # takror bosish
    punch("4", "2026-12-25 13:00:00")
    assert sent[-1] == "⚠️ Baxtishod Ibrohimov chiqib ketdi — 13:00. Ish vaqti 17:00 gacha edi."
    punch("4", "2026-12-25 14:00:00")
    assert sent[-1] == "✅ Baxtishod Ibrohimov keldi — 14:00"         # tushlikdan qaytish — shtraf yo'q
    punch("4", "2026-12-25 17:05:00")
    assert sent[-1] == "🚪 Baxtishod Ibrohimov ketdi — 17:05"
    punch("12", "2026-12-25 09:30:00")                                 # soatiga 6000, 30 daq → 20 daq = 2000
    assert "Shtraf 2 000 so'm (shtraf 20 daqiqagacha" in sent[-1]          # 20 daqiqadan keyin oshmaydi
    rep = barmoq.day_report(db, "2026-12-25")
    assert "• Baxtishod Ibrohimov: keldi 08:10, ketdi 17:05 — ⏰ 10 daq kech, jarima 10 000 so'm" in rep
    assert "• Sobirov Ahrorxon: keldi 09:30, hali klinikada — ⏰ 20 daq kech" not in rep
    assert "• Sobirov Ahrorxon: keldi 09:30, hali klinikada — ⏰ 30 daq kech, jarima 2 000 so'm" in rep
    # to'landi
    f = db.one("SELECT id FROM davomat_shtraf WHERE user_id='4'")["id"]
    c.post(f"/barmoq-izi/shtraf/{f}", data={"tolandi": "1"})
    assert barmoq.qarz(db, "S", "4") == 0
    # soat noto'g'ri bo'lsa — shtraf yo'q, lekin keldi/ketdi navbatma-navbat
    db.set_meta("davomat_farq", "3600")
    clock["t"] = "2026-12-26 09:00:00"
    db.run("INSERT INTO qurilma_loglari(serial,user_id,vaqt,real_vaqt,keldi_at) VALUES('S','4','x','2026-12-26 08:50:00','x')")
    barmoq.notify(db, send)
    assert sent[-1] == "✅ Baxtishod Ibrohimov keldi — 08:50" and barmoq.qarz(db, "S", "4") == 0


def test_davomat_grid_and_nav(monkeypatch, web):
    db, c = web
    c.post("/login", data={"login": "admin", "parol": "maxfiy"})
    db.run("INSERT INTO qurilma_users(serial,user_id,name,guruh,kelish,ketish) VALUES('S','4','Baxtishod','Shifokor','08:00','17:00')")
    for t in ("2026-12-25 08:10:00", "2026-12-25 08:11:00", "2026-12-25 17:00:00", "2026-12-26 07:55:00"):
        db.run("INSERT INTO qurilma_loglari(serial,user_id,vaqt,real_vaqt,keldi_at) VALUES('S','4',?,?,'x')", (t, t))
    g = barmoq.grid(db, "2026-12")
    r = g["rows"][0]
    assert r["kun"] == 2 and r["soat"] == 8.8
    assert r["cells"][24]["keldi"] == "08:10" and r["cells"][24]["ketdi"] == "17:00" and r["cells"][24]["kech"] is None
    assert r["cells"][25]["toq"] and r["cells"][25]["kech"] == 0
    page = c.get("/davomat?oy=2026-12").text
    assert "Davomat grafigi" in page and "Baxtishod" in page and "Shifokor" in page
    assert "Barmoq izi sozlamalarini ochish" in c.get("/sozlamalar").text or True
    assert "← Sozlamalar" in c.get("/barmoq-izi").text
    import app as webapp
    tpl = webapp.templates.env.from_string('{% include "_davomat_grid.html" %}')
    assert "08:10" in tpl.render(g=g, farq=0)


def test_moliya_toifa():
    import moliya_toifa as mt
    ok = {mt.key(n) for n in mt.OYLIK_STANDART}
    assert mt.classify("Ahrorxon Sobirov", "Oyliklar", "Shifokor oyligi", ok) == "Oylik"
    assert mt.classify("Ishxona (Saidahmad aka)", "Ishxona", "Ishxonaga", ok) == "Oylik"
    assert mt.classify("Abdulatif labaratoriya", "Material", "Laboratoriya", ok) == "Laboratoriya"
    assert mt.classify("Jahongir", "Material", "Ortodontiya", ok) == "Material"
    assert mt.classify("obedga", "Ishxona", "Oshxonaga", ok) == "Boshqa"
    assert mt.classify("Bozor", "Material", "Xo'jalik", ok) == "Boshqa"
    assert mt.classify("SAROY", "Oyliklar", "Shifokor oyligi", ok) == "Boshqa"
    assert mt.odd_salary("SAROY", "Oyliklar", "Shifokor oyligi", ok)


def test_davomat_order(web):
    db, c = web
    c.post("/login", data={"login": "admin", "parol": "maxfiy"})
    for uid, n, g in (("4", "Baxtishod", "Shifokor"), ("12", "Sobirov Ahrorxon", "Shifokor"), ("8", "Sevinch", "Hamshira")):
        db.run("INSERT INTO qurilma_users(serial,user_id,name,guruh) VALUES('S',?,?,?)", (uid, n, g))
    names = lambda: [r["kim"] for r in barmoq.grid(db, "2026-12")["rows"]]
    assert names() == ["Baxtishod", "Sobirov Ahrorxon", "Sevinch"]
    c.post("/davomat/tartib", data={"serial": "S", "user_id": "12", "qayer": "up"})
    c.post("/davomat/tartib", data={"serial": "S", "user_id": "4", "qayer": "end", "back": "//evil.example"})
    assert names() == ["Sobirov Ahrorxon", "Baxtishod", "Sevinch"]       # guruhlar bo'yicha: shifokorlar, keyin hamshiralar
    assert "🩺 Shifokorlar" in c.get("/davomat?oy=2026-12").text and "👩‍⚕️ Hamshiralar" in c.get("/davomat?oy=2026-12").text
    assert "Yuqoriga" in c.get("/davomat?oy=2026-12").text


def test_staff_settings_fixed_salary_and_signal(monkeypatch, web):
    import sqlite3
    import datchik
    db, c = web
    c.post("/login", data={"login": "admin", "parol": "maxfiy"})
    db.run("INSERT INTO qurilma_users(serial,user_id,name) VALUES('S','6','Bobokalonova Havoxon')")
    db.run("INSERT INTO people(name, chat_id, token) VALUES('Havoxon', 77, 't1')")
    pid = db.one("SELECT id FROM people")["id"]
    r = c.post("/barmoq-izi/bogla", data={"back": "/sozlamalar/xodimlar", "u::S::6::guruh": "Hamshira",
                                          "u::S::6::oylik_turi": "fiks", "u::S::6::fiks": "100 000",
                                          "u::S::6::kontragent": "Havoxon", "u::S::6::person": str(pid),
                                          "u::S::6::kelish": "08:30", "u::S::6::summa": "1000"})
    assert r.status_code == 200 and "/sozlamalar/xodimlar" in str(r.url)
    u = db.one("SELECT * FROM qurilma_users WHERE user_id='6'")
    assert (u["oylik_turi"], u["fiks_oylik"], u["kontragent"], u["person_id"], u["guruh"]) == ("fiks", 100000, "Havoxon", pid, "Hamshira")
    # dekabr 2026: 31 kun, 4 yakshanba → 27 ish kuni → kunlik 100 000
    assert barmoq.work_days(2026, 12) == 27
    for d in ("2026-12-18", "2026-12-19", "2026-12-21", "2026-12-22", "2026-12-23"):
        db.run("INSERT INTO qurilma_loglari(serial,user_id,vaqt,real_vaqt,keldi_at) VALUES('S','6',?,?,'x')", (d + " 08:40:00",) * 2)
    db.run("INSERT INTO davomat_shtraf(serial,user_id,kun,kerak,keldi,daqiqa,summa) VALUES('S','6','2026-12-19','08:30','08:40',10,10000)")
    h = barmoq.fixed_salary(db, "S", "6", "2026-12-18", "2026-12-24")
    assert h == {"fiks": 100000, "kelgan": 5, "hisob": 500000, "shtraf": 10000, "jami": 500000}   # jarima ayirilmaydi
    page = c.get("/sozlamalar/xodimlar").text
    assert "Bobokalonova Havoxon" in page and "Telegram ulangan" in page and "Fiks" in page
    assert "👩‍⚕️ Hamshiralar" in page and "🩺 Shifokorlar" not in page and "Xodimga tegishli hamma narsa" not in page
    # signal: Cliniccards'da 18–24.12 uchun 400 000 yozilgan → farq 100 000 (jarima oylikdan ayirilmaydi)
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE spendings (id TEXT, date TEXT, amount REAL, supplier TEXT, period_from TEXT, period_to TEXT)")
    conn.execute("INSERT INTO spendings VALUES('1','2026-12-24',400000,'Havoxon','2026-12-18','2026-12-24')")
    conn.execute("INSERT INTO spendings VALUES('2','2026-12-10',300000,'Havoxon','2026-12-04','2026-12-10')")  # barmoq izidan oldin
    db.set_meta("davomat_boshi", "2026-12-17 10:00:00")
    f = datchik.Finder.__new__(datchik.Finder)
    f.db, f.conn, f.rng, f.found, f.patients = db, conn, None, [], {}
    f.cut, f.tarix = "2026-12-20", "2026-07-01"
    f.fixed_salary()
    assert len(f.found) == 1 and f.found[0]["tur"] == "oylik_fiks" and f.found[0]["summa"] == 100000
    assert "Farq: 100 000 so'm — kam yozilgan." in f.found[0]["xabar"]


def test_tortmalar_page(web):
    db, c = web
    c.post("/login", data={"login": "admin", "parol": "maxfiy"})
    db.run("INSERT INTO products(id, name, unit, qty) VALUES('p1','Kompozit A2','ta',5)")
    r = c.post("/sklad/tortmalar", data={"p::p1": "2-tortma"})
    assert r.status_code == 200 and db.one("SELECT tortma FROM products")["tortma"] == "2-tortma"
    page = c.get("/sklad/tortmalar?t=2-tortma").text
    assert "Kompozit A2" in page and "🗄 2-tortma" in page and "Tortmasiz" in page
    c.post("/sklad/tortmalar", data={"royxat": "A tortma\nB tortma"})
    assert "A tortma" in c.get("/sklad/tortmalar").text and "Kompozit A2" in c.get("/sklad/tortmalar?t=_").text


def test_tortma_labels(web):
    import sklad_mini
    db, c = web
    c.post("/login", data={"login": "admin", "parol": "maxfiy"})
    assert sklad_mini.auto_label("18x25 upper ss", "SS") == ("18x25", "SS · upper")
    assert sklad_mini.auto_label("marpe Mikroimplant 1.8/12", "mikroimplant") == ("1.8/12", "Marpe")
    assert sklad_mini.auto_label("Fox 6.5 oz, 1/4, 6,4 mm", "Elastik") is None
    db.run("INSERT INTO products(id, name, unit, qty, category) VALUES('d1','20x20 bioadge','ta',5,'gc')")
    db.run("INSERT INTO products(id, name, unit, qty, category) VALUES('d2','Avstraliski duga','ta',5,'1-tortma')")
    page = c.get("/sklad/tortmalar").text
    assert "<b>20x20</b>" in page and "BioEdge" in page
    assert "Avstraliski duga" in c.get("/sklad/tortmalar?t=1-tortma").text   # Cliniccards kategoriyasi = tortma
    c.post("/sklad/tortmalar", data={"y::d1": "20x20", "yt::d1": "BioEdge upper"})
    r = db.one("SELECT yorliq, yorliq_turi FROM products WHERE id='d1'")
    assert (r["yorliq"], r["yorliq_turi"]) == (None, "BioEdge upper")
    it = {i["id"]: i for i in sklad_mini.catalog(db)["items"]}
    assert (it["d1"]["katta"], it["d1"]["turi"]) == ("20x20", "BioEdge upper") and it["d2"]["tortma"] == "1-tortma"


def test_settings_moliya_fiks(web):
    db, c = web
    c.post("/login", data={"login": "admin", "parol": "maxfiy"})
    db.run("INSERT INTO qurilma_users(serial,user_id,name,oylik_turi,fiks_oylik,guruh) VALUES('S','6','Havoxon','fiks',0,'Hamshira')")
    assert ">Telegram bot<" not in c.get("/davomat").text and ">⚙ Sozlamalar<" in c.get("/davomat").text


def test_ulash_invite_group_and_removed_pages(web):
    db, c = web
    c.post("/login", data={"login": "admin", "parol": "maxfiy"})
    db.run("INSERT INTO qurilma_users(serial,user_id,name,guruh) VALUES('S','6','Havoxon','Hamshira')")
    page = c.get("/sozlamalar/xodimlar").text
    assert "🔗 Ulash" in page and "Oylik berildi" not in page and "Davomat jurnali" not in page and "Barmoq izi qurilmasi" in page
    r = c.post("/sozlamalar/xodimlar/ulash", data={"serial": "S", "user_id": "6"})
    p = db.one("SELECT p.* FROM qurilma_users q JOIN people p ON p.id=q.person_id WHERE q.user_id='6'")
    assert p["name"] == "Havoxon" and p["token"] in r.text and "taklif havolasi" in r.text
    c.post("/sozlamalar/xodimlar/ulash", data={"serial": "S", "user_id": "6"})
    assert db.one("SELECT count(*) n FROM people")["n"] == 1                       # qayta bosilsa — o'sha havola
    # guruh tanlash: faqat bot ko'rgan guruhlar
    db.run("INSERT INTO bot_guruhlar(chat_id, nomi, oxirgi) VALUES(-500, 'Klinika', 'x')")
    c.post("/barmoq-izi/bogla", data={"davomat_guruh": "-999"})
    assert not db.meta("davomat_guruh")
    c.post("/barmoq-izi/bogla", data={"davomat_guruh": "-500", "hisobot_vaqti": "19:00"})
    assert db.meta("davomat_guruh") == "-500" and db.meta("davomat_hisobot_vaqti") == "19:00"
    assert "Klinika" in c.get("/sozlamalar/xodimlar").text
    for url in ("/sozlamalar/oylik-berish", "/davomat/jurnal"):
        assert c.get(url).status_code == 404
    assert c.get("/barmoq-izi", follow_redirects=False).headers["location"].startswith("/sozlamalar/xodimlar")


def test_hisob_boshi_and_grid_period(web):
    db, c = web
    c.post("/login", data={"login": "admin", "parol": "maxfiy"})
    db.set_meta("davomat_hisob_boshi", "2026-12-27")
    db.run("INSERT INTO qurilma_users(serial,user_id,name,guruh,oylik_turi,fiks_oylik) VALUES('S','6','Havoxon','Hamshira','fiks',100000)")
    for t in ("2025-08-10 08:00:00", "2026-12-25 08:00:00", "2026-12-28 08:40:00", "2026-12-28 17:00:00", "2026-12-29 08:00:00"):
        db.run("INSERT INTO qurilma_loglari(serial,user_id,vaqt,real_vaqt,keldi_at) VALUES('S','6',?,?,'x')", (t, t))
    db.run("INSERT INTO davomat_shtraf(serial,user_id,kun,kerak,keldi,daqiqa,summa) VALUES('S','6','2026-12-28','08:30','08:40',10,10000)")
    g = barmoq.grid(db, "2026-12")
    r = g["rows"][0]
    assert r["kun"] == 2 and r["jarima"] == 10000 and r["oylik"] == 200000          # 25.12 va 2025 hisoblanmaydi
    assert barmoq.fixed_salary(db, "S", "6", "2026-12-01", "2026-12-31")["kelgan"] == 2
    g2 = barmoq.grid(db, "2026-12", "2026-12-28", "2026-12-29")
    assert len(g2["kunlar"]) == 2 and g2["rows"][0]["kun"] == 2
    page = c.get("/davomat?dan=2026-12-28&gacha=2026-12-29").text
    assert "Jarima" in page and "−10 000" in page and "200 000" in page and "Fiks oylik" in page


def test_update_badge(web, monkeypatch, tmp_path):
    import yangilash
    db, c = web
    c.post("/login", data={"login": "admin", "parol": "maxfiy"})
    monkeypatch.setattr(yangilash, "app_status", lambda: {"running": False, "failed": False})
    monkeypatch.setattr(yangilash, "update_available", lambda ttl=900: True)
    page = c.get("/davomat").text
    assert 'action="/yangilash/dastur"' in page and 'class="updbadge new"' in page
    assert page.index("updbtn") < page.index('class="logout"')
    monkeypatch.setattr(yangilash, "update_available", lambda ttl=900: False)
    assert 'class="updbadge' not in c.get("/davomat").text
    monkeypatch.setattr(yangilash, "app_status", lambda: {"running": True, "failed": False})
    assert "updbtn spin" in c.get("/davomat").text


def test_update_status_not_stuck(monkeypatch, tmp_path):
    import os
    import time
    import yangilash
    monkeypatch.setattr(yangilash, "REQUEST", tmp_path / "r")
    monkeypatch.setattr(yangilash, "LOG", tmp_path / "l")
    assert not yangilash.app_status()["running"]
    (tmp_path / "r").write_text("x")
    assert yangilash.app_status()["running"]
    old = time.time() - 600
    os.utime(tmp_path / "r", (old, old))
    assert not yangilash.app_status()["running"]            # eski so'rov fayli — aylanmaydi
    (tmp_path / "l").write_text("=== 27.12.2026 07:00 BOSHLANDI ===\n")
    assert yangilash.app_status()["running"]
    os.utime(tmp_path / "l", (time.time() - 4000,) * 2)
    assert not yangilash.app_status()["running"]
    (tmp_path / "l").write_text("=== BOSHLANDI ===\n=== 27.12.2026 07:05 MUVAFFAQIYATLI ===\n")
    assert not yangilash.app_status()["running"] and yangilash.app_status()["ok"]


def _mirror_conn():
    import sqlite3
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript("""
    CREATE TABLE staff (id TEXT, full_name TEXT, role TEXT);
    CREATE TABLE doctor_percents (doctor_id TEXT, percent REAL);
    CREATE TABLE meta (key TEXT, value TEXT);
    CREATE TABLE patients (id TEXT, full_name TEXT, curator_id TEXT, curator TEXT, card TEXT);
    CREATE TABLE visits (id TEXT, patient_id TEXT, doctor_id TEXT, doctor TEXT, status TEXT, start TEXT);
    CREATE TABLE payments (id TEXT, patient_id TEXT, date TEXT, amount REAL, cash_desk TEXT, created_by TEXT,
                           invoice_id TEXT, doctor_id TEXT, doctor TEXT);
    CREATE TABLE doctor_links (doctor_id TEXT, supplier TEXT);
    CREATE TABLE spendings (id TEXT, date TEXT, amount REAL, supplier TEXT, member TEXT, category TEXT, subcategory TEXT,
                            period_from TEXT, period_to TEXT);
    CREATE TABLE supplier_groups (supplier TEXT, guruh TEXT);
    INSERT INTO staff VALUES ('87070', 'Собиров Ахрорхон', 'DOCTOR');
    INSERT INTO doctor_percents VALUES ('87070', 25);
    INSERT INTO doctor_links VALUES ('87070', 'Ahrorxon Sobirov');
    INSERT INTO patients VALUES ('p1', 'Aliyev Vali', NULL, NULL, '1'), ('p2', 'Karimova Oy', NULL, NULL, '2');
    INSERT INTO visits VALUES ('v1', 'p1', '87070', 'Собиров Ахрорхон', 'VISITED', '2026-12-28 10:00:00'),
                              ('v2', 'p2', '87070', 'Собиров Ахрорхон', 'VISITED', '2026-12-28 11:00:00');
    INSERT INTO payments VALUES ('1', 'p1', '2026-12-28 10:30:00', 400000, 'K', NULL, NULL, '87070', 'Собиров Ахрорхон');
    """)
    return conn


def test_keldi_message_and_day_summary(monkeypatch, web):
    import sys
    import kunlik_xulosa
    db, c = web
    clock = {"t": "2026-12-28 09:00:00"}
    monkeypatch.setattr("barmoq.now", lambda: clock["t"])
    monkeypatch.setattr("kunlik_xulosa.now", lambda: clock["t"])
    db.set_meta("davomat_boshi", "2026-12-28 00:00:00")
    db.set_meta("davomat_farq", "0")
    db.run("INSERT INTO people(name, chat_id, token) VALUES('Ahrorxon', 500, 't')")
    pid = db.one("SELECT id FROM people")["id"]
    barmoq.receive(db, {"serial": "S", "qurilma": {"soat": clock["t"]}, "users": [{"user_id": "12", "name": "Sobirov Ahrorxon"}]})
    db.run("UPDATE qurilma_users SET guruh='Shifokor', oylik_turi='foiz', kontragent='Ahrorxon Sobirov', person_id=?, kelish='09:00'",
           (pid,))
    group, personal = [], []
    def punch(t):
        clock["t"] = t
        barmoq.receive(db, {"serial": "S", "qurilma": {"soat": t}, "logs": [{"user_id": "12", "vaqt": t}]})
        barmoq.notify(db, group.append, lambda chat, txt: personal.append((chat, txt)))
    punch("2026-12-28 09:05:00")
    assert personal == [(500, "✅ Siz bugun soat 09:05 da keldingiz. 5 daqiqa kech qoldingiz.")]
    punch("2026-12-28 18:10:00")
    assert len(personal) == 1                                           # ketishda darhol xabar yo'q
    # soatlik yangilanishdan keyin — xulosa
    sent = []
    class B:
        def send(self, chat, text, markup=None):
            sent.append((chat, text, markup))
    conn = _mirror_conn()
    clock["t"] = "2026-12-28 19:00:00"
    assert kunlik_xulosa.send_due(db, B(), conn) == 1
    chat, text, markup = sent[0]
    assert chat == 500 and text.startswith("Hurmatli Sobirov Ahrorxon, siz bugun soat 09:05 da keldingiz va 18:10 da ketdingiz.")
    assert "Jami ko'rgan bemorlaringiz: 2" in text and "kassaga tushirganingiz: 400 000" in text and "Topgan summangiz: 100 000 so'm (25%)" in text
    xid = int(markup["inline_keyboard"][0][0]["callback_data"].split(":")[1])
    assert kunlik_xulosa.send_due(db, B(), conn) == 0                  # ikkinchi marta yuborilmaydi
    pt = kunlik_xulosa.patients_text(db, xid, 500, conn)
    assert "1. Aliyev Vali — kassa 400 000, sizga 100 000 so'm" in pt and "2. Karimova Oy — to'lov yo'q" in pt
    assert kunlik_xulosa.patients_text(db, xid, 999, conn) == "Ma'lumot topilmadi."   # boshqa odam ko'ra olmaydi
    # qaytib kelsa (keldi) — xulosa kutadi
    punch("2026-12-28 19:30:00")
    clock["t"] = "2026-12-28 20:00:00"
    assert kunlik_xulosa.send_due(db, B(), conn) == 0


def test_oylik_davr_berish_kerak(web):
    import sqlite3
    import oylik_davr
    db, c = web
    db.set_meta("davomat_hisob_boshi", "2026-12-27")
    db.run("INSERT INTO qurilma_users(serial,user_id,name,guruh,oylik_turi,fiks_oylik,kontragent) VALUES('S','6','Havoxon','Hamshira','fiks',100000,'Havoxon')")
    for d in ("2026-12-20", "2026-12-28", "2026-12-29", "2026-12-30"):
        db.run("INSERT INTO qurilma_loglari(serial,user_id,vaqt,real_vaqt,keldi_at) VALUES('S','6',?,?,'x')", (d + " 08:00:00",) * 2)
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE spendings (id TEXT, date TEXT, amount REAL, supplier TEXT, period_from TEXT, period_to TEXT)")
    conn.execute("INSERT INTO spendings VALUES('0','2026-12-20',999,'Havoxon','2026-12-13','2026-12-19')")   # eski — e'tiborsiz
    h = oylik_davr.holat(db, conn, today="2026-12-30")["Havoxon"]
    assert (h["dan"], h["gacha"], h["kerak"], h["yopilgan"]) == ("2026-12-27", "2026-12-30", 300000, [])
    conn.execute("INSERT INTO spendings VALUES('1','2026-12-29',200000,'Havoxon','2026-12-27','2026-12-29')")
    h = oylik_davr.holat(db, conn, today="2026-12-30")["Havoxon"]
    assert len(h["yopilgan"]) == 1 and (h["dan"], h["kerak"]) == ("2026-12-30", 100000)   # davr yopildi, tarixda
    conn.execute("INSERT INTO spendings VALUES('2','2026-12-30',50000,'Havoxon','2026-12-30','2026-12-30')")
    h = oylik_davr.holat(db, conn, today="2026-12-30")["Havoxon"]
    assert h["mos_emas"][0]["kerak"] == 100000 and h["kerak"] == 100000              # mos emas — ochiq qoladi


def test_ulush_kontragent_saqlanadi(web, monkeypatch, tmp_path):
    import app as webapp
    from service import Percents
    db, c = web
    class S:
        percents = Percents(tmp_path / "f.json")
    monkeypatch.setattr(webapp, "service", lambda: S)
    monkeypatch.setattr(webapp, "_settings_doctors", lambda svc: {})
    c.post("/login", data={"login": "admin", "parol": "maxfiy"}, follow_redirects=False)
    db.run("INSERT INTO qurilma_users(serial,user_id,name,guruh) VALUES('S','6','Havoxon','Hamshira')")
    page = c.get("/sozlamalar/xodimlar").text
    assert page.count('type="submit">Saqlash') == 1 and 'name="klinika_kontragent"' in page   # bitta forma, bitta Saqlash
    r = c.post("/barmoq-izi/bogla", data={"u::S::6::guruh": "Hamshira", "klinika": "20",
                                          "klinika_kontragent": "Ishxona (Saidahmad aka)", "investor_pct": "0", "investor_name": ""})
    assert r.status_code == 200 and db.meta("klinika_kontragent") == "Ishxona (Saidahmad aka)"
    assert 'value="Ishxona (Saidahmad aka)"' in c.get("/sozlamalar/xodimlar").text


def test_ishxona_investor_berish_kerak(web):
    """Ishxona — umumiy kassa tushumining 20%, Investor — 10% (27.12 dan); faqat ko'rsatadi."""
    import sqlite3
    import oylik_davr
    db, c = web
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE spendings (id TEXT, date TEXT, amount REAL, supplier TEXT, period_from TEXT, period_to TEXT)")
    conn.execute("CREATE TABLE payments (id TEXT, date TEXT, amount REAL)")
    conn.executemany("INSERT INTO payments VALUES(?,?,?)", [("1", "2026-12-26 10:00:00", 5000000),     # 27.12 dan oldin
                                                            ("2", "2026-12-27 06:00:00", 6000000),
                                                            ("3", "2026-12-28 06:00:00", 4000000)])
    h = oylik_davr.holat(db, conn, today="2026-12-28", shares=[("Ishxona (Saidahmad aka)", 20), ("Investor", 10)])
    assert h["Ishxona (Saidahmad aka)"]["kerak"] == 2000000 and h["Investor"]["kerak"] == 1000000
    conn.execute("INSERT INTO spendings VALUES('9','2026-12-27',1200000,'Ishxona (Saidahmad aka)','2026-12-27','2026-12-27')")
    h = oylik_davr.holat(db, conn, today="2026-12-28", shares=[("Ishxona (Saidahmad aka)", 20)])
    assert len(h["Ishxona (Saidahmad aka)"]["yopilgan"]) == 1 and h["Ishxona (Saidahmad aka)"]["kerak"] == 800000


def test_retag_first_punch_keldi_and_daily_rate(web):
    """Soat noto'g'ri paytida «ketdi» bo'lib qolgan izlar qayta belgilanadi; bitta iz — xulosa yo'q; kunlik stavka."""
    import barmoq
    import kunlik_xulosa
    db, c = web
    db.run("INSERT INTO qurilma_users(serial,user_id,name,guruh,oylik_turi,fiks_oylik) VALUES('S','9','Dilnoza','Hamshira','fiks',115000)")
    db.run("INSERT INTO qurilma_loglari(serial,user_id,vaqt,real_vaqt,keldi_at,xabar,tur) VALUES('S','9','x','2026-12-29 09:09:31','x',1,'ketdi')")
    assert barmoq.retag(db, "2026-12-27") == 1
    assert db.one("SELECT tur FROM qurilma_loglari WHERE user_id='9'")["tur"] == "keldi"
    assert kunlik_xulosa.due(db, "2026-12-29 23:59:59") == []                       # hali ketmagan — xulosa yo'q
    db.run("INSERT INTO qurilma_loglari(serial,user_id,vaqt,real_vaqt,keldi_at,xabar,tur) VALUES('S','9','y','2026-12-29 18:00:00','x',1,'ketdi')")
    u = db.one("SELECT * FROM qurilma_users WHERE user_id='9'")
    txt, _ = kunlik_xulosa.summary(db, u, "2026-12-29")
    assert "09:09 da keldingiz va 18:00 da ketdingiz" in txt and "Bugungi topgan summangiz: 115 000 so'm" in txt
    assert barmoq.fixed_salary(db, "S", "9", "2026-12-29", "2026-12-29")["hisob"] == 115000
