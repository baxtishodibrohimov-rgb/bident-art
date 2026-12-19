"""Datchik: akt boshqa shifokor nomida, ish/akt kamaydi, to'lov o'chirildi, eski sana — super adminga signal."""
import sqlite3
import sys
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

TODAY = date.today().isoformat()
OLD = (date.today() - timedelta(days=5)).isoformat()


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


def test_sensors(mirror_db):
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
    assert set(sig) == {"akt_kamaydi", "ish_kamaydi", "tolov_ozgardi", "orqa_sana", "akt_shifokor", "tolov_shifokor"}
    assert n == db.one("SELECT COUNT(*) n FROM signallar")["n"]
    assert "10 000 000 → 6 000 000" in sig["akt_kamaydi"]["xabar"] and "Bemor Ikki" in sig["akt_kamaydi"]["xabar"]
    texts = [r["xabar"] for r in db.q("SELECT xabar FROM signallar WHERE tur='ish_kamaydi'")]
    assert any("o'chirildi" in t and "Plomba" in t for t in texts) and any("10 000 000 → 6 000 000" in t for t in texts)
    assert "5 kun keyin" in sig["orqa_sana"]["xabar"] and "Orqa sana bilan to'lov" in sig["orqa_sana"]["xabar"]
    a = sig["akt_shifokor"]["xabar"]
    assert "Rasuljonov Abdulatif nomiga" in a and "Собиров Ахрорхон qabul qilgan" in a and "Implant" in a
    # super adminga Telegram'da, oddiy adminga emas
    to_super = [m[1] for m in tg.sent if m[0] == 9]
    assert len(to_super) == n and not [m for m in tg.sent if m[0] == 8]
    assert all(r["yuborildi"] == 1 for r in db.q("SELECT yuborildi FROM signallar"))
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


def test_late_payment_paid_period_duplicates_and_history(tmp_path, monkeypatch, svc):
    """Orqa sana bilan to'lov: oylik berilgan davrga keyin kiritilgan → ulush «keyingi oylikka»; eski holatlar faqat
    dasturda (Telegram'ga emas); takror xarajat; «oylikka qo'shildi» belgisi; hech narsa o'zgartirilmaydi."""
    from mcp_server import mirror, oylik
    path = tmp_path / "m.db"
    monkeypatch.setenv("MCP_BAZA", str(path))
    conn = sqlite3.connect(path)
    conn.executescript(mirror.SCHEMA)
    conn.execute("INSERT INTO staff(id, full_name, role) VALUES('87756','Rasuljonov Abdulatif','DOCTOR')")
    conn.executemany("INSERT INTO patients(id, full_name) VALUES(?,?)", [("1", "Yoldashaliyeva Mohimalak"), ("2", "Homidova Mohinur")])
    conn.executemany("INSERT INTO payments(id, patient_id, date, date_created, amount, created_by) VALUES(?,?,?,?,?,?)", [
        ("35937756", "1", "2026-09-17 07:17:29", "2026-11-17 07:17:29", 2_000_000, "Rasuljonov Abdulatif"),
        ("ok1", "1", "2026-09-16 10:00:00", "2026-09-16 10:00:00", 1_000_000, "Rasuljonov Abdulatif"),
        ("bir_kun", "2", "2026-09-17 18:00:00", "2026-09-19 09:00:00", 400_000, "Rasuljonov Abdulatif"),  # 2 kun, lekin oylik 18.09 da berilgan
        ("kutadi", "2", "2026-09-20 10:00:00", "2026-09-24 10:00:00", 600_000, "Rasuljonov Abdulatif"),   # 4 kun, davr hali berilmagan
        ("eski", "2", "2026-07-10 10:00:00", "2026-09-01 10:00:00", 900_000, "Rasuljonov Abdulatif")])   # 31.07 dan oldin
    conn.executemany("INSERT INTO spendings(id, date, amount, paid, supplier, category, subcategory, period_from, period_to) "
                     "VALUES(?,?,?,?,?,?,?,?,?)", [
        ("s1", "2026-09-18", 1_121_000, 1_121_000, "Abdulatif", "Oyliklar", "Shifokor oyligi", "2026-09-11", "2026-09-17"),
        ("s2", "2026-12-30", 2_175_000, 0, "Abdulatif", "Oyliklar", "Shifokor oyligi", "2026-09-18", "2026-09-24")])
    conn.execute("INSERT INTO spending_payments(spending_id, amount, cash_desk) VALUES('s1', -1121000, 'Naqd')")
    conn.executemany("INSERT INTO cash_flow(id, date, type, amount, supplier, cash_desk) VALUES(?,?,?,?,?,?)", [
        ("c1", "2026-09-18", "SPENDING", 1_121_000, "Abdulatif", "Naqd"),
        ("c2", "2026-08-13", "SPENDING", 3_790_000, "Abdulatif", "Naqd"),
        ("c3", "2026-08-13", "SPENDING", 3_790_000, "Abdulatif", "Naqd")])
    conn.execute("INSERT INTO doctor_percents VALUES('87756', 25)")
    conn.execute("INSERT OR REPLACE INTO meta VALUES('synced_at', '2026-12-19 10:00')")
    mirror.derive(conn)
    conn.commit()
    conn.row_factory = sqlite3.Row
    late = {x["id"]: x for x in oylik.late_payments(conn)}
    assert set(late) == {"35937756", "bir_kun", "kutadi"}
    y = late["35937756"]
    assert y["doctor_id"] == "87756" and y["ulush"] == 500_000 and y["qoshimcha"] == 500_000
    assert (y["davr_dan"], y["davr_gacha"], y["oylik_berilgan"]) == ("2026-09-11", "2026-09-17", "2026-09-18")
    assert late["bir_kun"]["qoshimcha"] == 100_000 and late["kutadi"]["qoshimcha"] == 0
    conn.close()
    before = path.read_bytes()

    db = DB(":memory:")
    tg = FakeTG()
    bot = Bot(db, TelegramAPI("x", transport=httpx.MockTransport(tg)), "Biodent")
    bot.identify()
    db.run("INSERT INTO people(name, is_super, chat_id, token) VALUES('Men', 1, 9, 't')")
    db.set_meta("datchik_boshi", "2026-12-01 00:00")       # datchik oldin ishlagan; orqa sana — birinchi marta
    assert datchik.run_if_synced(db, bot) == 0              # eski holatlar Telegram'ga yuborilmaydi
    assert not [m for m in tg.sent if m[0] == 9]
    rows = {r["kalit"]: r for r in db.q("SELECT * FROM signallar WHERE tur='orqa_sana'")}
    assert set(rows) == {"35937756", "bir_kun", "kutadi"} and all(r["tarixiy"] == 1 for r in rows.values())
    t = rows["35937756"]["xabar"]
    for part in ("Orqa sana bilan to'lov: Yoldashaliyeva Mohimalak, 2 000 000 so'm, sana 17.09.2026, kiritildi 17.11.2026",
                 "kiritdi: Rasuljonov Abdulatif", "«Платёж принял»: Rasuljonov Abdulatif", "ulush 25% = 500 000",
                 "11.09–17.09 oyligi 18.09 da berilgan", "qo'shimcha 500 000 so'm berish kerak"):
        assert part in t, part
    assert "hali berilmagan" in rows["kutadi"]["xabar"]
    dup = db.q("SELECT * FROM signallar WHERE tur='takror_xarajat'")
    assert len(dup) == 1 and "13.08.2026, Abdulatif — 3 790 000" in dup[0]["xabar"] and "× 2" in dup[0]["xabar"]
    assert path.read_bytes() == before                       # Cliniccards nusxasi o'zgarmadi

    # yangi orqa sanali to'lov — endi Telegram'ga, bir marta
    c = sync(path, "2026-12-19 11:00")
    c.execute("INSERT INTO payments(id, patient_id, date, date_created, amount, created_by, doctor_id, doctor) "
              "VALUES('37094738','2','2026-09-15 09:31:23','2026-12-19 09:31:23',1000000,'Rasuljonov Abdulatif','87756','Rasuljonov Abdulatif')")
    c.commit()
    c.close()
    assert datchik.run_if_synced(db, bot) == 1
    assert len([m for m in tg.sent if m[0] == 9]) == 1 and "Homidova Mohinur" in tg.sent[-1][1]
    sync(path, "2026-12-19 12:00").close()
    assert datchik.run_if_synced(db, bot) == 0

    # dastur: Signallar ro'yxati, Shifokor oyligi «keyingi oylikka», «oylikka qo'shildi»
    import sklad_routes
    webapp, wdb, client = _web(monkeypatch, svc)
    monkeypatch.setattr(sklad_routes, "get_db", lambda: db)
    client.post("/login", data={"login": "admin", "parol": "maxfiy"})
    page = client.get("/signallar?tur=orqa_sana").text
    assert "shifokorlar bo'yicha" in page and "Rasuljonov Abdulatif" in page and "850 000" in page   # 500k+100k+250k
    pay = client.get("/oylik?dan=2026-12-01&gacha=2026-12-19").text
    assert "Keyingi oylikka qo'shiladigan summa" in pay and "850 000" in pay
    sid = rows["35937756"]["id"]
    client.post("/signallar/korildi", data={"id": str(sid), "oylikka": "1", "tur": "orqa_sana"})
    assert db.one("SELECT oylikka, korildi FROM signallar WHERE id=?", (sid,))["oylikka"] == 1
    pay = client.get("/oylik?dan=2026-12-01&gacha=2026-12-19").text
    assert "350 000" in pay and "850 000" not in pay
