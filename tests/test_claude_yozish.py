"""Bot xabarlari jurnali, Claude'ning ikki yozish amali (jurnal + bekor qilish) va shifokor oyligi hisobi."""
import io
import sqlite3
import sys
from datetime import date, timedelta
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import botlog  # noqa: E402
import ichki  # noqa: E402
from bot import Bot, TelegramAPI  # noqa: E402
from client import CliniccardsError  # noqa: E402
from db import DB  # noqa: E402
from mcp_server import mirror, oylik  # noqa: E402
from test_hisobot import svc  # noqa: E402,F401
from test_sklad import FakeTG  # noqa: E402

from db import TZ as _TZ  # noqa: E402
from datetime import datetime as _dt  # noqa: E402
_TODAY = _dt.now(_TZ).date()      # dastur Toshkent sanasi bilan ishlaydi (UTC yarim tunida farq qiladi)
YESTERDAY = (_TODAY - timedelta(days=1)).isoformat()
TOMORROW = (_TODAY + timedelta(days=1)).isoformat()


def make_mirror(path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(mirror.SCHEMA)
    conn.executemany("INSERT INTO staff(id, full_name, role) VALUES(?,?,?)", [
        ("87756", "Rasuljonov Abdulatif", "DOCTOR"), ("87070", "Собиров Ахрорхон", "MANAGER"),
        ("90001", "Karimova Madina", "NURSE")])
    conn.executemany("INSERT INTO patients(id, full_name, curator_id, curator) VALUES(?,?,?,?)", [
        ("1", "Bemor Bir", "87070", "Собиров Ахрорхон"),   # kurator Ahror, lekin 2-dekabr Abdulatif qabul qilgan
        ("2", "Bemor Ikki", "87756", "Rasuljonov Abdulatif"),
        ("3", "Bemor Uch", None, None)])
    conn.executemany("INSERT INTO visits(id, patient_id, doctor_id, doctor, cabinet_id, status, start, end, note) "
                     "VALUES(?,?,?,?,?,?,?,?,?)", [
        ("500", "1", "87756", "Rasuljonov Abdulatif", "3", "PLANNED", "2026-12-02 10:00:00", "2026-12-02 10:30:00", ""),
        ("501", "2", "87070", "Собиров Ахрорхон", "3", "CANCELLED", "2026-12-03 09:00:00", "2026-12-03 09:30:00", ""),
        ("600", "1", "87756", "Rasuljonov Abdulatif", "3", "PLANNED", f"{YESTERDAY} 10:00:00", f"{YESTERDAY} 10:30:00", "izoh"),
        ("601", "2", "87756", "Rasuljonov Abdulatif", "3", "PLANNED", f"{TOMORROW} 10:00:00", f"{TOMORROW} 10:30:00", "")])
    conn.executemany("INSERT INTO payments(id, patient_id, date, amount) VALUES(?,?,?,?)", [
        ("p1", "1", "2026-12-02 11:00:00", 1_000_000),   # qabul bo'yicha → Abdulatif
        ("p2", "1", "2026-12-09 11:00:00", 400_000),     # qabul yo'q → kurator Ahror
        ("p3", "2", "2026-12-03 10:00:00", 2_000_000),   # qabul bekor qilingan → kurator Abdulatif
        ("p4", "3", "2026-12-04 10:00:00", 300_000),     # hech kim
        ("p5", "2", f"{YESTERDAY} 12:00:00", 750_000)])
    conn.executemany("INSERT INTO cash_flow(id, date, type, amount, member_id, member, supplier, patient_id, cash_desk) "
                     "VALUES(?,?,?,?,?,?,?,?,?)", [
        (1, "2026-12-05", "SPENDING", -500_000, "87756", "Rasuljonov Abdulatif", "", None, "Asosiy"),
        (2, "2026-12-10", "SPENDING", -100_000, None, "", "Абдулатиф Расулжонов", None, "Asosiy"),
        (3, "2026-12-10", "MONEYBACK", 50_000, None, "", "", "2", "Asosiy")])   # bemorga qaytgan — hisobga kirmaydi
    conn.execute("INSERT INTO doctor_percents VALUES('87756', 25)")
    conn.execute("INSERT INTO meta VALUES('foiz_standart', '20')")
    conn.commit()
    conn.close()


@pytest.fixture
def mirror_db(tmp_path, monkeypatch):
    path = tmp_path / "mirror.db"
    make_mirror(path)
    monkeypatch.setenv("MCP_BAZA", str(path))
    return path


class FakeCC:
    """Cliniccards: GET /visits va PUT /visits."""

    def __init__(self, status="PLANNED", fail=False):
        self.status, self.fail, self.puts = status, fail, []

    def get(self, path, params=None):
        assert path == "/visits"
        return [{"visit_id": "600", "status": self.status, "patient_id": "1", "cabinet_id": "3", "doctor_id": "87756",
                 "note": "izoh &amp; x", "visit_start": f"{params['from']} 10:00:00", "visit_end": f"{params['from']} 10:30:00"}]

    def put(self, path, body):
        if self.fail:
            raise CliniccardsError("Bu vaqtda kabinet band")
        self.puts.append(body)
        self.status = body["status"]
        return {}


# --- bot xabarlari -----------------------------------------------------------------
def test_amounts_and_classify():
    assert botlog.amounts("bugun 3 500 000 tushdi") == [(3_500_000, False)]
    assert [a for a, _ in botlog.amounts("1.2 mln va 850 ming, 850k")] == [1_200_000, 850_000, 850_000]
    assert botlog.amounts("5 ta bemor") == []
    assert botlog.tushum_summa("naqd 1 000 000, karta 500 000, jami 1 500 000") == 1_500_000
    assert botlog.tushum_summa("naqd 1 000 000, karta 500 000") == 1_500_000
    assert botlog.classify("Bugungi tushum 2 mln")[0] == "tushum"
    assert botlog.classify("anestetik tugadi")[0] == "material"
    assert botlog.classify("bemor kelmadi")[0] == "qabul"
    assert botlog.classify("salom")[0] == "boshqa"
    assert botlog.classify("2 ta", "list")[0] == "material"


def test_bot_logs_messages_and_replies(mirror_db):
    db = DB(":memory:")
    tg = FakeTG()
    bot = Bot(db, TelegramAPI("x", transport=httpx.MockTransport(tg)), "Biodent")
    bot.identify()
    db.run("INSERT INTO people(name, chat_id, token) VALUES(?,?,?)", ("Madina", 77, "t"))
    bot.handle({"update_id": 1, "message": {"chat": {"id": 77}, "text": "Bugungi kassa: jami 3 200 000",
                                             "from": {"id": 77, "first_name": "Madina", "last_name": "Karimova"}}})
    bot.handle({"update_id": 2, "message": {"chat": {"id": 88}, "text": "salom", "from": {"id": 88, "first_name": "Notanish"}}})
    rows = db.q("SELECT * FROM bot_xabarlari ORDER BY id")
    assert [r["tur"] for r in rows] == ["tushum", "boshqa"]
    assert rows[0]["summa"] == 3_200_000 and rows[0]["xodim"] == "Karimova Madina"
    assert rows[0]["staff_id"] == "90001"     # ism bo'yicha avtomatik bog'landi
    assert "Tushum: 3 200 000" in rows[0]["javob"]
    assert rows[1]["javob"]                   # notanishga ham javob yozildi
    # qo'lda boshqa xodimga bog'lash eski xabarlarni ham yangilaydi
    ichki.link_staff(db, 77, "87070")
    assert db.one("SELECT staff_ism FROM bot_xabarlari WHERE tg_id=77")["staff_ism"] == "Собиров Ахрорхон"
    day = rows[0]["vaqt"][:10]
    out = ichki.bot_messages(db, day, day, None, None)
    assert out["daily"][day]["Собиров Ахрорхон"] == {"xabarlar": 1, "tushum_xabarlari": 1, "aytilgan_tushum": 3_200_000}
    assert len(ichki.bot_messages(db, day, day, "madina", "tushum")["rows"]) == 1
    assert ichki.bot_messages(db, day, day, None, "qabul")["rows"] == []


# --- yozish amallari ------------------------------------------------------------------
def test_confirm_revenue_and_undo(mirror_db):
    db = DB(":memory:")
    r = ichki.confirm_revenue(db, YESTERDAY, "750000", "Bosh shifokor")
    assert r["kassa_summa"] == 750_000 and r["farq"] == 0 and r["tasdiqladi"] == "Bosh shifokor"
    with pytest.raises(ichki.WriteError):
        ichki.confirm_revenue(db, TOMORROW, 1, "x")
    with pytest.raises(ichki.WriteError):
        ichki.confirm_revenue(db, YESTERDAY, "-5", "x")
    j = db.one("SELECT * FROM yozuv_jurnali WHERE id=?", (r["jurnal_id"],))
    assert j["amal"] == "tushum_tasdiq" and j["manba"] == "claude"
    assert ichki.bot_messages(db, YESTERDAY, YESTERDAY, None, None)["tasdiqlar"][YESTERDAY]["summa"] == 750_000
    ichki.undo(db, None, r["jurnal_id"], "admin (veb)")
    assert db.one("SELECT bekor_vaqt FROM tushum_tasdiqlari")["bekor_vaqt"]
    assert ichki.bot_messages(db, YESTERDAY, YESTERDAY, None, None)["tasdiqlar"] == {}
    with pytest.raises(ichki.WriteError):
        ichki.undo(db, None, r["jurnal_id"], "admin")


def test_mark_visit_writes_cliniccards_and_undo(mirror_db):
    db = DB(":memory:")
    cc = FakeCC()
    r = ichki.mark_visit(db, cc, "600", "keldi", "Claude")
    assert r["cliniccards"] == "yozildi" and r["yangi_holat"] == "keldi"
    body = cc.puts[-1]
    assert body["status"] == "VISITED" and body["note"] == "izoh & x" and body["visit_id"] == "600"
    assert {"patient_id", "cabinet_id", "doctor_id", "date", "time_start", "time_end"} <= set(body)
    conn = sqlite3.connect(mirror_db)
    assert conn.execute("SELECT status FROM visits WHERE id='600'").fetchone()[0] == "VISITED"
    assert ichki.mark_visit(db, cc, "600", "keldi", "Claude")["ozgarmadi"]
    # bekor qilish Cliniccards'da eski holatni qaytaradi
    msg = ichki.undo(db, cc, r["jurnal_id"], "admin (veb)")
    assert "qaytarildi" in msg and cc.puts[-1]["status"] == "PLANNED"
    assert conn.execute("SELECT status FROM visits WHERE id='600'").fetchone()[0] == "PLANNED"
    # cheklovlar
    for vid, holat in (("601", "keldi"), ("abc", "keldi"), ("600", "keyin"), ("999", "keldi")):
        with pytest.raises(ichki.WriteError):
            ichki.mark_visit(db, cc, vid, holat, "x")
    with pytest.raises(ichki.WriteError):
        ichki.mark_visit(db, FakeCC(status="CANCELLED"), "600", "kelmadi", "x")
    # Cliniccards rad etsa — jurnalga xato bilan tushadi, ko'zgu o'zgarmaydi
    r = ichki.mark_visit(db, FakeCC(fail=True), "600", "kelmadi", "x")
    assert r["cliniccards"].startswith("xato") and "band" in r["cliniccards"]
    assert conn.execute("SELECT status FROM visits WHERE id='600'").fetchone()[0] == "PLANNED"


def _web(monkeypatch, svc=None):
    monkeypatch.setenv("HISOBOT_PAROL", "maxfiy")
    monkeypatch.setenv("HISOBOT_LOGIN", "admin")
    import app as webapp
    import sklad_routes
    from fastapi.testclient import TestClient
    monkeypatch.setattr(webapp, "attempts", __import__("auth").Attempts())
    if svc is not None:
        monkeypatch.setattr(webapp, "_service", svc)
    db = DB(":memory:")
    monkeypatch.setitem(sklad_routes._state, "db", db)
    return webapp, db, TestClient(webapp.app)


def test_internal_api_guard(mirror_db, monkeypatch, svc):
    webapp, db, c = _web(monkeypatch, svc)
    key = "k" * 40
    monkeypatch.setenv("ICHKI_KALIT", key)
    # TestClient manzili 127.0.0.1 emas → 404 (kalit to'g'ri bo'lsa ham)
    assert c.get("/ichki/jurnal", headers={"x-ichki-kalit": key}).status_code == 404

    class Req:
        def __init__(self, host, headers):
            self.client = type("C", (), {"host": host})()
            self.headers = headers

    ichki.check_internal(Req("127.0.0.1", {"x-ichki-kalit": key}))
    for host, headers in (("127.0.0.1", {"x-ichki-kalit": "yomon"}), ("127.0.0.1", {}),
                          ("10.0.0.5", {"x-ichki-kalit": key}),
                          ("127.0.0.1", {"x-ichki-kalit": key, "x-forwarded-for": "1.2.3.4"}),
                          ("127.0.0.1", {"x-ichki-kalit": key, "x-real-ip": "1.2.3.4"})):
        with pytest.raises(Exception):
            ichki.check_internal(Req(host, headers))
    monkeypatch.setenv("ICHKI_KALIT", "qisqa")
    with pytest.raises(Exception):
        ichki.check_internal(Req("127.0.0.1", {"x-ichki-kalit": "qisqa"}))
    # ichki API ning o'zi (himoyani chetlab) — to'g'ri ishlaydi
    monkeypatch.setattr(ichki, "check_internal", lambda request: None)
    r = c.post("/ichki/tushum-tasdiq", json={"sana": YESTERDAY, "summa": 700000, "kim": "Ali"}).json()
    assert r["farq"] == -50_000
    assert c.post("/ichki/tushum-tasdiq", json={"sana": "x", "summa": 1}).json()["xato"]
    monkeypatch.setattr(webapp, "_client_or_none", lambda: FakeCC())
    r = c.post("/ichki/qabul-holati", json={"qabul_id": "600", "holat": "kelmadi", "kim": "Ali"}).json()
    assert r["cliniccards"] == "yozildi" and r["yangi_holat"] == "kelmadi"
    assert len(c.get("/ichki/jurnal").json()["rows"]) == 2
    # veb: jurnal ko'rinadi va bekor qilinadi (faqat kirgan foydalanuvchi)
    jid = db.one("SELECT id FROM yozuv_jurnali WHERE amal='tushum_tasdiq'")["id"]
    assert c.post(f"/jurnal/{jid}/bekor", follow_redirects=False).status_code in (302, 303, 401)
    c.post("/login", data={"login": "admin", "parol": "maxfiy"})
    page = c.get("/sozlamalar").text
    assert "Claude yozuvlari jurnali" in page and "Bekor qilish" in page
    r = c.post(f"/jurnal/{jid}/bekor")
    assert "bekor qilindi" in r.text
    assert db.one("SELECT bekor_qilingan FROM yozuv_jurnali WHERE id=?", (jid,))["bekor_qilingan"] == 1


# --- shifokor oyligi -----------------------------------------------------------------
def test_doctor_pay_rules(mirror_db):
    conn = sqlite3.connect(mirror_db)
    conn.row_factory = sqlite3.Row
    res = oylik.compute(conn, "2026-12-01", "2026-12-14")
    by = {d["id"]: d for d in res["doctors"]}
    ab, ah = by["87756"], by["87070"]
    assert ab["tushum"] == 3_000_000 and ab["qabul_boyicha"] == 1_000_000 and ab["kurator_boyicha"] == 2_000_000
    assert ab["percent"] == 25 and ab["ulush"] == 750_000
    assert ab["berilgan"] == 600_000 and ab["qoldiq"] == 150_000           # id va kirillcha ism bo'yicha
    assert ah["tushum"] == 400_000 and ah["percent"] == 20 and ah["ulush"] == 80_000 and ah["berilgan"] == 0
    assert res["unassigned"]["tolovlar"] == 1 and res["unassigned"]["tushum"] == 300_000
    weeks = {w["dan"]: w for w in ab["weekly"]}
    assert weeks["2026-11-30"]["tushum"] == 3_000_000 and weeks["2026-11-30"]["berilgan"] == 500_000
    assert weeks["2026-12-07"]["berilgan"] == 100_000 and weeks["2026-12-07"]["qoldiq"] == -100_000
    days = {d["kun"]: d for d in ab["daily"]}
    assert days["2026-12-02"]["ulush"] == 250_000 and days["2026-12-10"]["jami_qoldiq"] == 150_000
    assert [p["asos"] for p in ab["payments"]] == ["qabul", "kurator"]
    only = oylik.compute(conn, "2026-12-01", "2026-12-14", oylik.find_doctors(conn, "abdulatif"))
    assert [d["id"] for d in only["doctors"]] == ["87756"]

    from excel import doctor_pay_xlsx
    from openpyxl import load_workbook
    data = doctor_pay_xlsx(res, "01.12.2026 – 14.12.2026")
    wb = load_workbook(io.BytesIO(data))
    assert wb.sheetnames[:3] == ["Jami", "Haftalar", "Oylik davrlari"] and len(wb.sheetnames) == 5


def test_doctor_pay_page(mirror_db, monkeypatch):
    webapp, db, c = _web(monkeypatch)
    c.post("/login", data={"login": "admin", "parol": "maxfiy"})
    r = c.get("/oylik?dan=2026-12-01&gacha=2026-12-14")
    assert r.status_code == 200
    assert "Rasuljonov Abdulatif" in r.text and "750 000" in r.text and "hech kimga yozilmadi" in r.text
    r = c.get("/oylik/excel?dan=2026-12-01&gacha=2026-12-14")
    assert r.status_code == 200 and r.content[:2] == b"PK"
    monkeypatch.setenv("MCP_BAZA", str(mirror_db.parent / "yoq.db"))
    assert "hali yuklanmagan" in c.get("/oylik").text
    assert c.get("/oylik/excel").status_code == 503


# --- Telegram: har kim o'z ismi bilan ---------------------------------------------------------
def _bot():
    db = DB(":memory:")
    tg = FakeTG()
    bot = Bot(db, TelegramAPI("x", transport=httpx.MockTransport(tg)), "Biodent")
    bot.identify()
    return db, tg, bot


def _m(uid, text, **user):
    return {"update_id": 1, "message": {"chat": {"id": uid, "type": "private"}, "text": text, "from": {"id": uid, **user}}}


def test_wrong_name_bug_fixed(mirror_db):
    """«Aziza» xatosi: bitta havola ikki telefonda ochilsa yoki bitta chat ikki xodimga ulansa, xabar boshqa nom bilan
    saqlanardi. Endi havola boshqa akkauntga o'tmaydi va bitta akkaunt — bitta xodim."""
    import tgusers
    from db import new_token
    db, tg, bot = _bot()
    ta, ts = new_token(), new_token()
    db.run("INSERT INTO people(name, is_taker, token) VALUES('Aziza', 1, ?)", (ta,))
    db.run("INSERT INTO people(name, is_taker, token) VALUES('Sevinch', 1, ?)", (ts,))
    bot.handle(_m(100, f"/start {ta}", first_name="Aziza"))
    # Aziza havolasi Sevinchga yuborildi — Sevinch uni ochdi: ulanmaydi, Aziza o'z akkauntida qoladi
    bot.handle(_m(200, f"/start {ta}", first_name="Sevinch"))
    assert tg.last(200)[1] == "Siz ro'yxatdan o'tmagansiz."          # havola bir martalik
    assert db.one("SELECT chat_id FROM people WHERE name='Aziza'")["chat_id"] == 100
    bot.handle(_m(200, f"/start {ts}", first_name="Sevinch"))
    bot.handle(_m(200, "Mikroimplant 2 ta", first_name="Sevinch"))
    assert db.one("SELECT xodim FROM bot_xabarlari ORDER BY id DESC")["xodim"] == "Sevinch"
    # eski xato natijasi: bitta chat ikki xodimda — oxirgi ulangani olinadi, admin tuzatadi
    db.run("UPDATE people SET chat_id=200, linked_at='2026-01-01 00:00:00' WHERE name='Aziza'")
    assert [c["chat_id"] for c in tgusers.conflicts(db)] == [200]
    assert tgusers.identity(db, 200)["ism"] == "Sevinch"
    tgusers.link_person(db, 200, db.one("SELECT id FROM people WHERE name='Sevinch'")["id"])
    assert tgusers.conflicts(db) == [] and db.one("SELECT chat_id FROM people WHERE name='Aziza'")["chat_id"] is None
    # ishlatilgan havola qayta ishlamaydi
    bot.handle(_m(300, f"/start {ts}", first_name="Boshqa"))
    assert tg.last(300)[1] == "Siz ro'yxatdan o'tmagansiz." and not db.one("SELECT 1 FROM people WHERE chat_id=300")


def test_unregistered_gets_only_notice(mirror_db):
    db, tg, bot = _bot()
    db.run("INSERT INTO workers(full_name, position, created_at) VALUES('Nodira Aliyeva', 'Assistent', '2026-12-01')")
    db.run("INSERT INTO people(name, is_super, chat_id, token) VALUES('Boss', 1, 1, 'tk')")
    for t in ("salom", "/start", "/start notogri", "/oldim"):
        bot.handle(_m(300, t, first_name="N", username="nodi"))
        assert tg.last(300)[1] == "Siz ro'yxatdan o'tmagansiz." and not tg.last(300)[2]
    bot.handle({"update_id": 2, "callback_query": {"id": "q", "data": "nm:w:1", "from": {"id": 300},
                                                    "message": {"chat": {"id": 300}, "message_id": 1}}})
    assert tg.last(300)[1] == "Siz ro'yxatdan o'tmagansiz." and not db.one("SELECT 1 FROM people WHERE chat_id=300")
    # muddati o'tgan havola (1 kundan eski) ishlamaydi
    db.run("INSERT INTO people(name, token, token_vaqt) VALUES('Eski', 'eski1', '2000-01-01 00:00:00')")
    bot.handle(_m(300, "/start eski1"))
    assert tg.last(300)[1] == "Siz ro'yxatdan o'tmagansiz."
    db.run("INSERT INTO people(name, token) VALUES('Yangi', 'yangi1')")
    bot.handle(_m(300, "/start yangi1"))
    assert "ulandingiz" in tg.last(300)[1] and db.one("SELECT token FROM people WHERE name='Yangi'")["token"] != "yangi1"


def test_staff_overview_and_app_sql(mirror_db):
    import tgusers
    db, tg, bot = _bot()
    wid = db.run("INSERT INTO workers(full_name, position, active, created_at) VALUES('Karimova Madina','Assistent',1,'2026-11-01')")
    db.run("INSERT INTO workers(full_name, position, active, created_at) VALUES('Eski Xodim','Hamshira',0,'2026-01-01')")
    db.run("INSERT INTO people(name, worker_id, is_taker, chat_id, token) VALUES('Karimova Madina', ?, 1, 55, 'secret-tok')", (wid,))
    db.run("INSERT INTO people(name, is_admin, is_owner, token) VALUES('Bosh', 1, 1, 'tok2')")
    tgusers.touch(db, {"id": 55, "first_name": "Madina", "username": "madi"})
    tgusers.touch(db, {"id": 66, "first_name": "Kimdir"})
    tgusers.set_name(db, 66, "Gulnoza", "ozi")
    o = ichki.staff_overview(db)
    by = {x["ism"]: x for x in o["xodimlar"]}
    m = by["Karimova Madina"]
    assert m["vazifa"] == "assistent" and m["cliniccards_staff_id"] == "90001" and m["faol"]
    assert m["telegram"]["id"] == 55 and m["telegram"]["username"] == "@madi" and m["bot_vazifalari"] == ["sklad: oladi"]
    assert by["Eski Xodim"]["faol"] is False
    assert by["Bosh"]["vazifa"] == "bosh admin" and by["Bosh"]["qoshilgan"]
    assert by["Rasuljonov Abdulatif"]["vazifa"] == "shifokor" and by["Rasuljonov Abdulatif"]["manba"] == "Cliniccards"
    assert "Karimova Madina" not in [x["ism"] for x in o["xodimlar"] if x["manba"] == "Cliniccards"]
    assert [(u["telegram_id"], u["dasturdagi_ismi"]) for u in o["boglanmagan_telegram"]] == [(66, "Gulnoza")]
    # sxema: maxfiy ustunlar belgilangan
    sx = {t["jadval"]: t for t in ichki.app_schema(db)["jadvallar"]}
    assert "token TEXT (yashirin)" in sx["people"]["ustunlar"] and sx["workers"]["qatorlar"] == 2
    assert sx["tg_users"]["izoh"]
    # SELECT: maxfiy ustun NULL, yozish va boshqa amallar rad etiladi
    r = ichki.app_select(db, "SELECT name, token, token AS t FROM people ORDER BY id")
    assert r["ustunlar"] == ["name", "token", "t"] and r["qatorlar"][0] == ["Karimova Madina", None, None]
    allp = ichki.app_select(db, "SELECT * FROM people")
    ti = allp["ustunlar"].index("token")
    assert all(row[ti] is None for row in allp["qatorlar"])
    assert "secret-tok" not in str(ichki.app_select(db, "SELECT * FROM people"))
    assert "secret-tok" not in str(ichki.app_select(db, "SELECT group_concat(token) FROM people"))
    for bad in ("DELETE FROM people", "UPDATE people SET name='x'", "SELECT 1; DELETE FROM people",
                "WITH x AS (SELECT 1) DELETE FROM people", "PRAGMA table_info(people)",
                "SELECT load_extension('x')", "ATTACH 'x.db' AS y", "SELECT * FROM people; DROP TABLE people"):
        with pytest.raises(ichki.WriteError):
            ichki.app_select(db, bad)
    assert db.one("SELECT COUNT(*) n FROM people")["n"] == 2
    db.run("UPDATE people SET name='yoziladi' WHERE id=2")      # asosiy ulanish yozishda davom etadi
    assert ichki.app_select(db, "WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x+1 FROM c LIMIT 900) SELECT x FROM c") \
        ["kesildi"] is True
    ichki.SQL_TIMEOUT, old = 0.05, ichki.SQL_TIMEOUT
    try:
        with pytest.raises(ichki.WriteError, match="soniyadan"):
            ichki.app_select(db, "WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x+1 FROM c) SELECT count(*) FROM c")
    finally:
        ichki.SQL_TIMEOUT = old


def test_app_sql_file_db_readonly(tmp_path):
    db = DB(tmp_path / "app.db")
    db.run("INSERT INTO people(name, token) VALUES('A', 'maxfiy')")
    r = ichki.app_select(db, "SELECT name, token FROM people")
    assert r["qatorlar"] == [["A", None]]
    with pytest.raises(ichki.WriteError):
        ichki.app_select(db, "DELETE FROM people")
    assert db.one("SELECT token FROM people")["token"] == "maxfiy"


def test_settings_tg_accounts(mirror_db, monkeypatch, svc):
    import tgusers
    webapp, db, c = _web(monkeypatch, svc)
    db.run("INSERT INTO people(name, is_taker, chat_id, token) VALUES('Aziza', 1, 77, 't1')")
    db.run("INSERT INTO people(name, is_taker, chat_id, token) VALUES('Sevinch', 1, 77, 't2')")
    tgusers.touch(db, {"id": 77, "first_name": "Sevi", "username": "sev"})
    c.post("/login", data={"login": "admin", "parol": "maxfiy"})
    page = c.get("/sozlamalar").text
    assert "Adminlar" in page and "Yangi admin qo&#39;shish" in page or "Yangi admin qo'shish" in page
    form = {"klinika": "22.5"}
    sev = db.one("SELECT id FROM people WHERE name='Sevinch'")["id"]
    r = c.post("/sozlamalar", data={**form, "tgname_77": "Sevinch Murodova", "tgperson_77": str(sev), "tgstaff_77": "90001"})
    assert r.status_code == 200
    assert db.one("SELECT chat_id FROM people WHERE name='Aziza'")["chat_id"] is None
    i = tgusers.identity(db, 77)
    assert i["ism"] == "Sevinch Murodova" and i["person"] == "Sevinch" and i["staff_id"] == "90001"
    # bot so'rov vaqtlari
    c.post("/sozlamalar", data={**form, "davomat_vaqti": "12:30", "sklad_vaqti": "18:45"})
    assert db.meta("davomat_vaqti") == "12:30" and db.meta("sklad_vaqti") == "18:45"
    assert c.post("/sozlamalar", data={**form, "davomat_vaqti": "25:00"}).status_code == 400
    # shifokor ↔ oylik kontragenti
    c.post("/sozlamalar", data={**form, "oylik_87756": "Abdulatif", "oylik_87070": "-"})
    assert svc.percents.salary_links() == {"87756": ["Abdulatif"], "87070": []}
    c.post("/sozlamalar", data={**form, "investor_name": "X", "oylik_87756": "avto"})
    assert svc.percents.salary_links() == {"87070": []}
    assert "Oylik kontragenti" not in c.get("/sozlamalar/xodimlar").text and svc.percents.salary_links() == {"87070": []}
    assert db.meta("davomat_vaqti") == "12:30"


def test_doctor_pay_accepted_by_salary_counterparty_and_periods(tmp_path, monkeypatch):
    """«Платёж принял» (created_by) bo'yicha; oylik kontragenti «Abdulatif» (laboratoriya emas); oylik davrlari;
    schyotga bog'lanmay berilgan pul to'lanmagan schyotga."""
    monkeypatch.setenv("FOIZLAR_FAYL", str(tmp_path / "f.json"))
    path = tmp_path / "m.db"
    conn = sqlite3.connect(path)
    conn.executescript(mirror.SCHEMA)
    conn.executemany("INSERT INTO staff(id, full_name, role) VALUES(?,?,?)", [
        ("87756", "Rasuljonov Abdulatif", "DOCTOR"), ("87070", "Собиров Ахрорхон", "MANAGER")])
    conn.executemany("INSERT INTO patients(id, full_name, curator_id, curator) VALUES(?,?,?,?)", [
        ("1", "Bemor Bir", "87070", "Собиров Ахрорхон"), ("2", "Bemor Ikki", "87070", "Собиров Ахрорхон"),
        ("9", "Bemor To'qqiz", "87284", "Mamatxonov Abdulmalik")])   # «Abdu…» — Abdulatif bilan adashmasin
    conn.execute("INSERT INTO visits(id, patient_id, doctor_id, doctor, status, start) VALUES"
                 "('v1','2','87070','Собиров Ахрорхон','PLANNED','2026-09-26 09:00:00')")
    conn.executemany("INSERT INTO payments(id, patient_id, date, amount, created_by) VALUES(?,?,?,?,?)", [
        ("p1", "1", "2026-09-25 10:00:00", 2_000_000, "Rasuljonov Abdulatif"),   # kurator Ahror, lekin Abdulatif qabul qildi
        ("p2", "2", "2026-09-26 10:00:00", 3_000_000, "Rasuljonov Abdulatif"),   # qabul Ahrorda — baribir Abdulatif
        ("p3", "1", "2026-09-30 10:00:00", 1_000_000, "Собиров Ахрорхон"),
        ("p4", "2", "2026-09-26 11:00:00", 500_000, None)])                       # bo'sh → o'sha kuni qabul (Ahror)
    conn.executemany("INSERT INTO spendings(id, date, amount, paid, supplier, category, subcategory, period_from, period_to) "
                     "VALUES(?,?,?,?,?,?,?,?,?)", [
        ("s1", "2026-09-24", 2_175_000, 2_175_000, "Abdulatif", "Oyliklar", "Shifokor oyligi", "2026-09-18", "2026-09-24"),
        ("s2", "2026-10-02", 1_255_000, 0, "Abdulatif", "Oyliklar", "Shifokor oyligi", "2026-09-25", "2026-10-01"),
        ("s3", "2026-09-28", 900_000, 900_000, "Abdulatif labaratoriya", "Material", "Laboratoriya", None, None)])
    conn.executemany("INSERT INTO spending_payments(spending_id, amount, cash_desk) VALUES(?,?,?)",
                     [("s1", -2_175_000, "Naqd"), ("s3", -900_000, "Naqd")])
    conn.executemany("INSERT INTO cash_flow(id, date, type, amount, supplier, cash_desk) VALUES(?,?,?,?,?,?)", [
        ("c1", "2026-09-24", "SPENDING", 2_175_000, "Abdulatif", "Naqd"),
        ("c2", "2026-10-02", "SPENDING", 1_105_000, "Abdulatif", "Naqd"),      # schyotsiz
        ("c3", "2026-10-09", "SPENDING", 150_000, "Abdulatif", "Naqd"),        # schyotsiz
        ("c4", "2026-09-28", "SPENDING", 900_000, "Abdulatif labaratoriya", "Naqd")])
    conn.execute("INSERT INTO doctor_percents VALUES('87756', 25)")
    mirror.derive(conn)
    conn.commit()
    assert conn.execute("SELECT doctor_id, doctor FROM payments WHERE id='p3'").fetchone() == ("87070", "Собиров Ахрорхон")
    assert conn.execute("SELECT doctor_id FROM payments WHERE id='p4'").fetchone() == (None,)
    conn.row_factory = sqlite3.Row
    res = oylik.compute(conn, "2026-09-18", "2026-10-09")
    by = {d["id"]: d for d in res["doctors"]}
    ab = by["87756"]
    assert ab["tushum"] == 5_000_000 and ab["tolov_boyicha"] == 5_000_000 and ab["qabul_boyicha"] == 0
    assert {p["asos"] for p in ab["payments"]} == {"tolov"}
    assert by["87070"]["qabul_boyicha"] == 500_000 and by["87070"]["tolov_boyicha"] == 1_000_000
    assert res["asoslar"] == {"akt": 0, "tolov": 3, "qabul": 1, "kurator": 0, "aniqlanmagan": 0}
    assert ab["oylik_kontragenti"] == ["Abdulatif"] and ab["kontragent_avto"]
    assert ab["berilgan"] == 2_175_000 + 1_255_000                         # laboratoriya kirmaydi
    s2 = next(g for g in ab["given"] if g.get("schyot_id") == "s2")
    assert s2["summa"] == 1_255_000 and s2["tolov_sanalari"] == ["2026-10-02", "2026-10-09"]
    per = {(v["dan"], v["gacha"]): v for v in ab["periods"]}
    v = per[("2026-09-25", "2026-10-01")]
    assert v["tushum"] == 5_000_000 and v["ulush"] == 1_250_000 and v["berilgan"] == 1_255_000 and v["farq"] == -5_000
    assert per[("2026-09-18", "2026-09-24")]["tushum"] == 0
    # Sozlamalarda qo'lda «yo'q» — kontragent bo'yicha berilgan hisoblanmaydi
    none = oylik.compute(conn, "2026-09-18", "2026-10-09", ["87756"], links={"87756": []})
    assert none["doctors"][0]["berilgan"] == 0 and none["doctors"][0]["oylik_kontragenti"] == []
    conn.close()


def test_akt_rule_from_2712_and_signal():
    """27.12.2026 dan: yangi akt to'lovi — akt shifokoriga, eski akt (qarz) to'lovi — kuratorga; boshqasiga yozilsa — signal."""
    import sqlite3
    import datchik
    from db import DB
    from mcp_server import oylik
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript("""
    CREATE TABLE patients (id TEXT, full_name TEXT, card TEXT, curator_id TEXT, curator TEXT);
    CREATE TABLE visits (id TEXT, patient_id TEXT, doctor_id TEXT, doctor TEXT, status TEXT, start TEXT);
    CREATE TABLE invoices (id TEXT, patient_id TEXT, date TEXT, amount REAL, issuer_id TEXT, issuer TEXT, serial_number TEXT);
    CREATE TABLE payments (id TEXT, patient_id TEXT, date TEXT, amount REAL, cash_desk TEXT, created_by TEXT,
                           invoice_id TEXT, doctor_id TEXT, doctor TEXT, date_created TEXT);
    INSERT INTO patients VALUES ('p1', 'Aliyev Vali', '1', 'K', 'Kurator Shifokor');
    INSERT INTO invoices VALUES ('old', 'p1', '2026-12-10', 5000000, 'D2', 'Boshqa Shifokor', '7'),
                                ('new', 'p1', '2026-12-28', 10000000, 'D3', 'Yangi Shifokor', '9');
    INSERT INTO payments VALUES ('1', 'p1', '2026-12-28 05:00:00', 1000000, 'K', NULL, 'old', 'D2', 'Boshqa Shifokor', '2026-12-28 05:00:00'),
                                ('2', 'p1', '2026-12-28 06:00:00', 2000000, 'K', NULL, 'new', 'K', 'Kurator Shifokor', '2026-12-28 06:00:00'),
                                ('3', 'p1', '2026-12-20 06:00:00', 300000, 'K', NULL, 'old', 'D2', 'Boshqa Shifokor', '2026-12-20 06:00:00');
    """)
    rows = {r["id"]: r for r in oylik.attribute(conn, "2026-12-01", "2026-12-31")}
    assert (rows["1"]["doctor_id"], rows["1"]["asos"]) == ("K", "kurator")        # eski qarz — kuratorga
    assert (rows["2"]["doctor_id"], rows["2"]["asos"]) == ("D3", "akt")            # yangi akt — akt shifokoriga
    assert (rows["3"]["doctor_id"], rows["3"]["asos"]) == ("D2", "tolov")          # 27.12 dan oldingi — o'zgarmaydi
    f = datchik.Finder.__new__(datchik.Finder)
    f.db, f.conn, f.rng, f.found = DB(":memory:"), conn, ("2026-12-27", "2026-12-31"), []
    f.patients = {r["id"]: dict(r) for r in conn.execute("SELECT * FROM patients")}
    f.invoices = {r["id"]: dict(r, day=r["date"][:10]) for r in conn.execute("SELECT * FROM invoices")}
    f.pays = [dict(r, day=r["date"][:10], made=r["date_created"]) for r in conn.execute("SELECT * FROM payments")]
    f.rule_payee()
    assert sorted(x["kalit"] for x in f.found) == ["1", "2"] and all(x["tur"] == "tolov_qoida" for x in f.found)
    assert "Yangi Shifokor nomida" in next(x["xabar"] for x in f.found if x["kalit"] == "2")


def test_signal_list_akt_changes_and_moliya(monkeypatch):
    """Akt summasi oshsa ham signal; to'lovli akt yopilsa / o'rniga yangi akt — tolov_ozgardi; Moliya «berish kerak» farqi."""
    import sqlite3
    import datchik
    import oylik_davr
    from db import DB
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript("""
    CREATE TABLE patients (id TEXT, full_name TEXT, card TEXT, curator_id TEXT, curator TEXT);
    CREATE TABLE invoices (id TEXT, patient_id TEXT, date TEXT, amount REAL, issuer_id TEXT, issuer TEXT, serial_number TEXT);
    INSERT INTO patients VALUES ('p1', 'Aliyev Vali', '1', 'K', 'Kurator');
    INSERT INTO invoices VALUES ('a', 'p1', '2026-12-27', 1000000, 'D', 'Doc', '1'), ('b', 'p1', '2026-12-27', 500000, 'D', 'Doc', '2');
    """)
    db = DB(":memory:")

    def finder():
        f = datchik.Finder.__new__(datchik.Finder)
        f.db, f.conn, f.rng, f.found = db, conn, ("2026-12-27", "2026-12-31"), []
        f.patients = {"p1": {"id": "p1", "full_name": "Aliyev Vali", "card": "1", "curator": "Kurator"}}
        f.pays = [{"id": "x", "invoice_id": "a", "amount": 300000, "patient_id": "p1"}]
        return f
    finder().acts(True)
    conn.execute("UPDATE invoices SET amount=1200000 WHERE id='b'")
    conn.execute("DELETE FROM invoices WHERE id='a'")
    conn.execute("INSERT INTO invoices VALUES ('c', 'p1', '2026-12-28', 900000, 'D', 'Doc', '3')")
    f = finder()
    f.acts(False)
    tur = {x["tur"]: x["xabar"] for x in f.found}
    assert "oshdi" in next(x["xabar"] for x in f.found if x["kalit"] == "b:1200000")
    assert "300 000 so'm to'lov" in tur["tolov_ozgardi"] and "O'rniga yangi akt ochildi №3" in tur["tolov_ozgardi"]
    monkeypatch.setattr(oylik_davr, "holat", lambda *a: {"Havoxon": {"turi": "fiks", "mos_emas": [
        {"dan": "2026-12-27", "gacha": "2026-12-28", "kerak": 200000, "yozilgan": 150000}]}})
    f = finder()
    f.moliya_salary()
    assert f.found[0]["tur"] == "oylik_xato" and "berish kerak»: 200 000" in f.found[0]["xabar"] and "kam yozilgan" in f.found[0]["xabar"]
