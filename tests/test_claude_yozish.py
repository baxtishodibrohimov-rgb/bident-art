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

YESTERDAY = (date.today() - timedelta(days=1)).isoformat()
TOMORROW = (date.today() + timedelta(days=1)).isoformat()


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
    assert rows[0]["summa"] == 3_200_000 and rows[0]["xodim"] == "Madina"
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
    assert wb.sheetnames[:2] == ["Jami", "Haftalar"] and len(wb.sheetnames) == 4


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
