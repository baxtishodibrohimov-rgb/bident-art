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
    assert set(sig) == {"akt_kamaydi", "ish_kamaydi", "tolov_ozgardi", "eski_sana", "akt_shifokor", "tolov_shifokor"}
    assert n == db.one("SELECT COUNT(*) n FROM signallar")["n"]
    assert "10 000 000 → 6 000 000" in sig["akt_kamaydi"]["xabar"] and "Bemor Ikki" in sig["akt_kamaydi"]["xabar"]
    texts = [r["xabar"] for r in db.q("SELECT xabar FROM signallar WHERE tur='ish_kamaydi'")]
    assert any("o'chirildi" in t and "Plomba" in t for t in texts) and any("10 000 000 → 6 000 000" in t for t in texts)
    assert "5 kun keyin" in sig["eski_sana"]["xabar"]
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
