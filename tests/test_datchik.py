"""Datchik: akt boshqa shifokor nomida, ish/akt kamaydi, to'lov o'chirildi, eski sana — super adminga signal."""
import sqlite3
import sys
from collections import defaultdict
from datetime import date, timedelta
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import datchik  # noqa: E402
from bot import Bot, TelegramAPI  # noqa: E402
from db import DB  # noqa: E402
from test_claude_yozish import _web, make_mirror, mirror_db, svc  # noqa: E402,F401
from test_sklad import FakeTG  # noqa: E402

from db import TZ  # noqa: E402
from datetime import datetime  # noqa: E402
_T = datetime.now(TZ).date()      # Toshkent sanasi (fixture ham shunday)
TODAY = _T.isoformat()
OLD = (_T - timedelta(days=5)).isoformat()


def seed(path):
    c = sqlite3.connect(path)
    c.executemany("INSERT INTO plan_items(id, patient_id, name, price_with_discount, status, done_by_doctor_id, done_by, "
                  "marked_done_date, invoice_id) VALUES(?,?,?,?,?,?,?,?,?)", [
        ("i1", "2", "Breket", 10_000_000, "INVOICED", "87756", "Rasuljonov Abdulatif", f"{OLD} 10:00:00", "a1"),
        ("i2", "2", "Plomba", 500_000, "DONE", "87756", "Rasuljonov Abdulatif", f"{OLD} 10:00:00", None)])
    c.execute("INSERT INTO invoices(id, patient_id, date, amount, serial_number) VALUES('a1','2',?,10000000,'17')",
              (f"{OLD} 10:00:00",))
    c.execute("UPDATE meta SET value='x' WHERE key='synced_at'")
    c.execute("INSERT OR REPLACE INTO meta VALUES('synced_at', '2026-12-18 10:00')")
    c.commit()
    c.close()


def sync(path, stamp):
    c = sqlite3.connect(path)
    c.execute("INSERT OR REPLACE INTO meta VALUES('synced_at', ?)", (stamp,))
    c.commit()
    return c


def test_sensors(mirror_db, monkeypatch):
    monkeypatch.setenv("DATCHIK_BOSHI", TODAY)   # bugun kiritilganlar — yangi, oldingilar — eski
    seed(mirror_db)
    db = DB(":memory:")
    tg = FakeTG()
    bot = Bot(db, TelegramAPI("x", transport=httpx.MockTransport(tg)), "Biodent")
    bot.identify()
    db.run("INSERT INTO people(name, is_super, chat_id, token) VALUES('Men', 1, 9, 't')")
    db.run("INSERT INTO people(name, is_admin, chat_id, token) VALUES('Admin', 1, 8, 't2')")
    # birinchi marta: faqat eslab qoladi
    assert datchik.run_if_synced(db, bot) == 0
    assert db.meta("datchik_boshi")
    assert datchik.run_if_synced(db, bot) == 0            # nusxa yangilanmagan — tekshirmaydi
    # Cliniccards'da o'zgarishlar
    c = sync(mirror_db, "2026-12-18 11:00")
    c.execute("UPDATE invoices SET amount=6000000 WHERE id='a1'")                  # akt 10 mln → 6 mln
    c.execute("UPDATE plan_items SET price_with_discount=6000000 WHERE id='i1'")
    c.execute("DELETE FROM plan_items WHERE id='i2'")                              # ish o'chirildi
    c.execute("DELETE FROM payments WHERE id='p3'")                                # to'lov o'chirildi
    c.execute("INSERT INTO payments(id, patient_id, date, amount, date_created) VALUES('p9','1',?,700000,?)",
              (f"{OLD} 09:00:00", f"{TODAY} 23:59:00"))                         # eski sana bilan kiritildi
    # bugun: bemorni Ahrorxon qabul qildi, ish Abdulatif nomiga
    c.execute("INSERT INTO visits(id, patient_id, doctor_id, doctor, status, start, end) "
              "VALUES('v9','1','87070','Собиров Ахрорхон','VISITED',?,?)", (f"{TODAY} 09:00:00", f"{TODAY} 09:30:00"))
    c.execute("INSERT INTO plan_items(id, patient_id, name, price_with_discount, status, done_by_doctor_id, done_by, "
              "marked_done_date, invoice_id) VALUES('i3','1','Implant',3000000,'INVOICED','87756','Rasuljonov Abdulatif',?,'a2')",
              (f"{TODAY} 10:00:00",))
    c.execute("INSERT INTO payments(id, patient_id, date, amount, invoice_id, date_created) VALUES('p10','1',?,3000000,'a2',?)",
              (f"{TODAY} 10:30:00", f"{TODAY} 10:30:00"))
    c.commit()
    c.close()
    n = datchik.run_if_synced(db, bot)
    sig = {r["tur"]: r for r in db.q("SELECT * FROM signallar")}
    assert {"akt_kamaydi", "ish_kamaydi", "tolov_ozgardi", "orqa_sana", "akt_shifokor"} <= set(sig)
    assert n == db.one("SELECT COUNT(*) n FROM signallar WHERE tarixiy=0")["n"]
    assert "10 000 000 → 6 000 000" in sig["akt_kamaydi"]["xabar"] and "Bemor Ikki" in sig["akt_kamaydi"]["xabar"]
    texts = [r["xabar"] for r in db.q("SELECT xabar FROM signallar WHERE tur='ish_kamaydi'")]
    assert any("o'chirildi" in t and "Plomba" in t for t in texts) and any("10 000 000 → 6 000 000" in t for t in texts)
    assert "Orqa sana bilan to'lov" in sig["orqa_sana"]["xabar"] and "kun keyin" in sig["orqa_sana"]["xabar"]
    a = sig["akt_shifokor"]["xabar"]
    assert "Rasuljonov Abdulatif nomiga" in a and "Собиров Ахрорхон qabul qilgan" in a and "Implant" in a
    # super adminga Telegram'da, oddiy adminga emas
    to_super = [m[1] for m in tg.sent if m[0] == 9]
    assert len(to_super) == n and not [m for m in tg.sent if m[0] == 8]
    assert all(r["yuborildi"] == 1 for r in db.q("SELECT yuborildi FROM signallar WHERE tarixiy=0"))
    assert not any(r["yuborildi"] for r in db.q("SELECT yuborildi FROM signallar WHERE tarixiy=1"))
    # qayta tekshirish — takror yubormaydi
    sync(mirror_db, "2026-12-18 12:00").close()
    assert datchik.run_if_synced(db, bot) == 0
    # ko'p narsa birdan yo'qolsa — bitta umumiy signal
    c = sync(mirror_db, "2026-12-18 13:00")
    c.executemany("INSERT INTO payments(id, patient_id, date, amount) VALUES(?,?,?,?)",
                  [(f"x{i}", "1", f"{OLD} 10:00:00", 1000) for i in range(30)])
    c.commit()
    c.close()
    datchik.run_if_synced(db, bot)
    c = sync(mirror_db, "2026-12-18 14:00")
    c.execute("DELETE FROM payments WHERE id LIKE 'x%'")
    c.commit()
    c.close()
    assert datchik.run_if_synced(db, bot) == 1
    assert db.one("SELECT tur FROM signallar ORDER BY id DESC")["tur"] == "kop_ozgarish"


def test_signals_page_and_kassa_split(mirror_db, monkeypatch, svc):
    seed(mirror_db)
    webapp, db, c = _web(monkeypatch, svc)
    c.post("/login", data={"login": "admin", "parol": "maxfiy"})
    page = c.get("/signallar").text
    assert "Signal yo'q" in page and "super admin belgilanmagan" in page
    db.run("INSERT INTO signallar(vaqt, tur, kalit, xabar) VALUES('2026-12-18 10:00','akt_kamaydi','k1','⚠️ Akt summasi kamaydi X')")
    assert "1 ta yangi signal" in c.get("/").text
    page = c.get("/signallar").text
    assert "Akt summasi kamaydi X" in page and "Hammasi (1)" in page
    c.post("/signallar/korildi", data={"id": "1"})
    assert "Signal yo'q" in c.get("/signallar").text and "Akt summasi kamaydi X" in c.get("/signallar?hammasi=1").text
    r = c.post("/signallar/tekshir")
    assert "Tekshirildi" in r.text
    # kassa: pul taqsimoti (klinika, investor, shifokorlar)
    svc.percents.save_investor("Karim aka", 10)
    k = c.get("/kassa?oy=2026-11").text
    assert "Pul taqsimoti" in k and "Karim aka" in k and "Klinika" in k


def _mirror(path):
    from mcp_server import mirror
    conn = sqlite3.connect(path)
    conn.executescript(mirror.SCHEMA)
    conn.executemany("INSERT INTO staff(id, full_name, role) VALUES(?,?,?)", [
        ("87756", "Rasuljonov Abdulatif", "DOCTOR"), ("87070", "Собиров Ахрорхон", "MANAGER")])
    conn.executemany("INSERT INTO patients(id, full_name, card, curator_id, curator) VALUES(?,?,?,?,?)", [
        ("1", "Yoldashaliyeva Mohimalak", "11", "87756", "Rasuljonov Abdulatif"),
        ("2", "Homidova Mohinur", "22", "87756", "Rasuljonov Abdulatif"),
        ("3", "Ahror Bemori", "33", "87070", "Собиров Ахрорхон")])
    conn.executemany("INSERT INTO spendings(id, date, amount, paid, supplier, category, subcategory, period_from, period_to) "
                     "VALUES(?,?,?,?,?,?,?,?,?)", [
        ("s1", "2026-09-18", 1_121_000, 1_121_000, "Abdulatif", "Oyliklar", "Shifokor oyligi", "2026-09-11", "2026-09-17"),
        ("s2", "2026-12-01", 835_000, 835_000, "Abdulatif", "Oyliklar", "Shifokor oyligi", "2026-11-27", "2026-12-01"),
        ("s3", "2026-12-30", 900_000, 0, "Abdulatif", "Oyliklar", "Shifokor oyligi", "2026-12-18", "2026-12-24")])
    conn.executemany("INSERT INTO spending_payments(spending_id, amount, cash_desk) VALUES(?,?,?)",
                     [("s1", -1_121_000, "Naqd"), ("s2", -835_000, "Naqd")])
    conn.executemany("INSERT INTO cash_flow(id, date, type, amount, supplier, cash_desk) VALUES(?,?,?,?,?,?)", [
        ("c1", "2026-09-18", "SPENDING", 1_121_000, "Abdulatif", "Naqd"),
        ("c2", "2026-08-13", "SPENDING", 3_790_000, "Abdulatif", "Naqd"),
        ("c3", "2026-08-13", "SPENDING", 3_790_000, "Abdulatif", "Naqd")])
    conn.executemany("INSERT INTO doctor_percents VALUES(?,?)", [("87756", 25), ("87070", 20)])
    return conn


def _pay(conn, *rows):
    """(id, bemor, sana UTC, kiritilgan UTC, summa, «Платёж принял», akt)"""
    conn.executemany("INSERT INTO payments(id, patient_id, date, date_created, amount, created_by, invoice_id) "
                     "VALUES(?,?,?,?,?,?,?)", rows)


def test_late_payment_paid_week_and_history(tmp_path, monkeypatch, svc):
    """Oylik yozilgan haftaga keyin kiritilgan to'lov → ulush «keyingi oylikka»; 2 kundan ko'p kechikkan → orqa sana;
    20.12 dan oldingilar faqat dasturda (Telegram'ga emas); takror xarajat; «oylikka qo'shildi»; hech narsa o'zgarmaydi."""
    from mcp_server import mirror, oylik
    path = tmp_path / "m.db"
    monkeypatch.setenv("MCP_BAZA", str(path))
    conn = _mirror(path)
    _pay(conn,
         ("35937756", "1", "2026-09-17 07:17:29", "2026-11-17 07:17:29", 2_000_000, "Rasuljonov Abdulatif", None),
         ("ok1", "1", "2026-09-16 10:00:00", "2026-09-16 10:00:00", 1_000_000, "Rasuljonov Abdulatif", None),
         ("37094738", "2", "2026-12-01 09:31:23", "2026-12-19 09:31:23", 1_000_000, "Rasuljonov Abdulatif", None),
         ("kutadi", "2", "2026-12-18 10:00:00", "2026-12-22 10:00:00", 600_000, "Rasuljonov Abdulatif", None),
         ("eski", "2", "2026-05-10 10:00:00", "2026-09-01 10:00:00", 900_000, "Rasuljonov Abdulatif", None))  # 6 oydan oldin
    conn.execute("INSERT INTO visits(id, patient_id, doctor_id, doctor, status, start) "
                 "VALUES('vk','2','87756','Rasuljonov Abdulatif','VISITED','2026-12-18 14:00:00')")
    conn.execute("INSERT OR REPLACE INTO meta VALUES('synced_at', '2026-12-22 10:00')")
    mirror.derive(conn)
    conn.commit()
    conn.row_factory = sqlite3.Row
    late = {x["id"]: x for x in oylik.late_payments(conn)}
    assert set(late) == {"35937756", "37094738", "kutadi"}
    y = late["35937756"]
    assert y["tur"] == "oylik_haftasi" and y["doctor_id"] == "87756" and y["ulush"] == 500_000 and y["qoshimcha"] == 500_000
    assert (y["davr_dan"], y["davr_gacha"], y["oylik_berilgan"]) == ("2026-09-11", "2026-09-17", "2026-09-18")
    assert y["date"] == "2026-09-17 12:17:29" and y["made_at"] == "2026-11-17 12:17:29"     # Toshkent vaqti (+5)
    assert late["37094738"]["tur"] == "oylik_haftasi" and late["37094738"]["qoshimcha"] == 250_000
    assert late["kutadi"]["tur"] == "orqa_sana" and late["kutadi"]["qoshimcha"] == 0
    conn.close()
    before = path.read_bytes()

    db = DB(":memory:")
    tg = FakeTG()
    bot = Bot(db, TelegramAPI("x", transport=httpx.MockTransport(tg)), "Biodent")
    bot.identify()
    db.run("INSERT INTO people(name, is_super, chat_id, token) VALUES('Men', 1, 9, 't')")
    db.set_meta("datchik_boshi", "2026-12-01 00:00")
    assert datchik.run_if_synced(db, bot) == 2              # faqat 20.12 dan keyingilar: «kutadi» va 30.12 dagi oylik
    sent = [m[1] for m in tg.sent if m[0] == 9]
    orqa = [t for t in sent if "Orqa sana bilan to'lov" in t]
    assert len(orqa) == 1 and "Homidova Mohinur" in orqa[0]
    ox = [t for t in sent if "Oylik noto'g'ri yozildi" in t]
    assert len(ox) == 1 and "18.12–24.12.2026" in ox[0] and "Ishlab topgan: 600 000 × 25% = 150 000" in ox[0] \
        and "Yozilgan (Cliniccards): 900 000" in ox[0] and "Farq: -750 000" in ox[0]
    rows = {r["kalit"]: r for r in db.q("SELECT * FROM signallar WHERE tur IN ('orqa_sana','oylik_haftasi')")}
    assert set(rows) == {"35937756", "37094738", "kutadi"}
    assert rows["35937756"]["tarixiy"] == 1 and rows["37094738"]["tarixiy"] == 1 and rows["kutadi"]["tarixiy"] == 0
    t = rows["35937756"]["xabar"]
    for part in ("🚨 1. Yopilgan haftaga to'lov", "Bemor: Yoldashaliyeva Mohimalak (karta 11)",
                 "Sana: 17.09.2026 12:17 (kiritildi 17.11.2026 12:17)", "Summa: 2 000 000 so'm",
                 "«Платёж принял»: Rasuljonov Abdulatif", "Akt shifokori: —", "Kurator: Rasuljonov Abdulatif",
                 "Kiritdi: Rasuljonov Abdulatif", "11.09–17.09 oyligi 18.09 da yozilgan",
                 "ulushi 25% = 500 000 so'm — keyingi oylikka"):
        assert part in t, part
    assert "18.12–24.12 — hali yozilmagan" in rows["kutadi"]["xabar"]
    dup = db.q("SELECT * FROM signallar WHERE tur='takror_xarajat'")
    assert len(dup) == 1 and dup[0]["tarixiy"] == 1 and "13.08.2026, Abdulatif — 3 790 000" in dup[0]["xabar"]
    assert path.read_bytes() == before                       # Cliniccards nusxasi o'zgarmadi
    sync(path, "2026-12-22 11:00").close()
    assert datchik.run_if_synced(db, bot) == 0               # qayta yubormaydi

    import sklad_routes
    webapp, wdb, client = _web(monkeypatch, svc)
    monkeypatch.setattr(sklad_routes, "get_db", lambda: db)
    client.post("/login", data={"login": "admin", "parol": "maxfiy"})
    page = client.get("/signallar?tur=oylik_haftasi").text
    assert "shifokorlar bo'yicha" in page and "Rasuljonov Abdulatif" in page and "750 000" in page
    pay = client.get("/oylik?dan=2026-12-01&gacha=2026-12-22").text
    assert "Keyingi oylikka qo'shiladigan summa" in pay and "750 000" in pay
    sid = rows["35937756"]["id"]
    client.post("/signallar/korildi", data={"id": str(sid), "oylikka": "1", "tur": "oylik_haftasi"})
    assert db.one("SELECT oylikka FROM signallar WHERE id=?", (sid,))["oylikka"] == 1
    pay = client.get("/oylik?dan=2026-12-01&gacha=2026-12-22").text
    assert "250 000" in pay and "750 000" not in pay
    # sinov sahifasi: hech narsa yozmaydi
    n = db.one("SELECT COUNT(*) n FROM signallar")["n"]
    test = client.get("/signallar/sinov?dan=2026-07-31&gacha=2026-12-17").text
    assert "Yopilgan haftaga" in test and db.one("SELECT COUNT(*) n FROM signallar")["n"] == n


def test_payment_control_signals(tmp_path, monkeypatch):
    """1. boshqa shifokorning bemori, 2. ikki marta, 3. qabulsiz, 4. o'chirilgan/o'zgargan, 7. akt va to'lov shifokori."""
    from mcp_server import mirror
    path = tmp_path / "m.db"
    monkeypatch.setenv("MCP_BAZA", str(path))
    conn = _mirror(path)
    conn.executemany("INSERT INTO visits(id, patient_id, doctor_id, doctor, status, start) VALUES(?,?,?,?,?,?)", [
        ("v1", "3", "87070", "Собиров Ахрорхон", "VISITED", "2026-12-21 10:00:00"),
        ("v2", "1", "87756", "Rasuljonov Abdulatif", "VISITED", "2026-12-21 11:00:00"),
        ("v3", "2", "87756", "Rasuljonov Abdulatif", "CANCELLED", "2026-12-22 11:00:00")])
    conn.execute("INSERT INTO invoices(id, patient_id, date, amount, serial_number, issuer_id, issuer) "
                 "VALUES('a1','1','2026-12-21',300000,'5','87070','Собиров Ахрорхон')")
    conn.execute("INSERT INTO invoices(id, patient_id, date, amount, serial_number) VALUES('a2','1','2026-12-21',300000,'6')")
    conn.executemany("INSERT INTO invoice_items(invoice_id, name, price, quantity) VALUES(?,?,?,?)",
                     [("a1", "Plomba", 300000, 1), ("a2", "Plomba", 300000, 1)])
    conn.executemany("INSERT INTO plan_items(id, patient_id, name, status, done_by_doctor_id, done_by, invoice_id) "
                     "VALUES(?,?,?,?,?,?,?)", [("i1", "1", "Plomba", "INVOICED", "87070", "Собиров Ахрорхон", "a1")])
    _pay(conn,
         ("b1", "3", "2026-12-21 06:00:00", "2026-12-21 06:00:00", 800_000, "Rasuljonov Abdulatif", None),   # 1
         ("b2", "3", "2026-12-21 07:00:00", "2026-12-21 07:00:00", 400_000, "Rasuljonov Abdulatif", None),   # kichik ham
         ("d1", "1", "2026-12-21 06:30:00", "2026-12-21 06:30:00", 300_000, "Rasuljonov Abdulatif", "a1"),   # 2 + 7
         ("d2", "1", "2026-12-21 08:00:00", "2026-12-21 08:00:00", 300_000, "Rasuljonov Abdulatif", None),
         ("q1", "2", "2026-12-22 06:00:00", "2026-12-22 06:00:00", 200_000, "Rasuljonov Abdulatif", None),   # 3
         ("o1", "1", "2026-12-15 06:00:00", "2026-12-15 06:00:00", 100_000, "Rasuljonov Abdulatif", None))   # eski
    conn.execute("INSERT OR REPLACE INTO meta VALUES('synced_at', '2026-12-22 10:00')")
    mirror.derive(conn)
    conn.commit()
    conn.close()
    db = DB(":memory:")
    tg = FakeTG()
    bot = Bot(db, TelegramAPI("x", transport=httpx.MockTransport(tg)), "Biodent")
    bot.identify()
    db.run("INSERT INTO people(name, is_super, chat_id, token) VALUES('Men', 1, 9, 't')")
    datchik.run_if_synced(db, bot)
    sig = defaultdict(list)
    for r in db.q("SELECT * FROM signallar"):
        sig[r["tur"]].append(r)
    assert sorted(r["kalit"] for r in sig["boshqa_bemor"]) == ["b1", "b2"]     # summa chegarasi yo'q
    b1 = sig["boshqa_bemor"][0]["xabar"]
    assert "Sana: 21.12.2026 11:00" in b1 and "Kurator: Собиров Ахрорхон" in b1 and "«Платёж принял»: Rasuljonov Abdulatif" in b1
    assert sorted(r["kalit"].split("|")[0] for r in sig["ikki_marta"]) == ["akt", "tolov"]
    assert "Plomba — 2 ta aktda (№5, №6)" in next(r["xabar"] for r in sig["ikki_marta"] if r["kalit"].startswith("akt"))
    assert {r["kalit"] for r in sig["qabulsiz"] if not r["tarixiy"]} == {"q1"}   # bekor qilingan qabul — qabul emas
    assert {r["kalit"] for r in sig["qabulsiz"] if r["tarixiy"]} == {"o1"}       # 20.12 dan oldingi — eski holat
    assert [r["kalit"] for r in sig["tolov_shifokor"]] == ["d1"] and "Akt shifokori: Собиров Ахрорхон" in sig["tolov_shifokor"][0]["xabar"]
    assert all(r["tarixiy"] for r in db.q("SELECT * FROM signallar") if r["kalit"].startswith("o1"))   # eski — ro'yxatda
    n_sent = len([m for m in tg.sent if m[0] == 9])
    assert n_sent == db.one("SELECT COUNT(*) n FROM signallar WHERE tarixiy=0")["n"]
    # 4. o'zgargan va o'chirilgan to'lov (eski → yangi)
    c = sync(path, "2026-12-22 11:00")
    c.execute("UPDATE payments SET amount=350000, doctor='Собиров Ахрорхон', doctor_id='87070' WHERE id='d2'")
    c.execute("UPDATE payments SET date='2026-12-20 06:00:00' WHERE id='o1'")
    c.execute("DELETE FROM payments WHERE id='b2'")
    c.commit()
    c.close()
    datchik.run_if_synced(db, bot)
    ch = {r["kalit"].split(":")[0]: r["xabar"] for r in db.q("SELECT * FROM signallar WHERE tur='tolov_ozgardi'")}
    assert set(ch) == {"d2", "o1", "b2"}
    assert "Summa: 300 000 → 350 000 so'm" in ch["d2"] and "«Платёж принял»: Rasuljonov Abdulatif → Собиров Ахрорхон" in ch["d2"]
    assert "Sana: 15.12.2026 11:00 → 20.12.2026 11:00" in ch["o1"]
    assert "o'chirildi" in ch["b2"] and "400 000" in ch["b2"]
    sync(path, "2026-12-22 12:00").close()
    before = db.one("SELECT COUNT(*) n FROM signallar")["n"]
    datchik.run_if_synced(db, bot)
    assert db.one("SELECT COUNT(*) n FROM signallar")["n"] == before          # bitta hodisaga bitta signal
