"""Sklad taxmini: erkin matn → mahsulot, tekshiruvchi tugmalari, lug'at, spisaniye nazorati, haftalik hisobot."""
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import sklad_tanish as st  # noqa: E402
from test_sklad import env, msg, btn, add_person  # noqa: E402,F401

CAT = [
    ("329830", "orthosolo", "1-tortma", "Jr", 1), ("322385", "Inno jidki plomba", "1-tortma", "Sr", 1),
    ("322653", "suyuq plomba nasadka", "nasadkalar", "W.pkg", 0), ("321766", "16x16 upper", "NITI", "Pkg", 1),
    ("321767", "16x16 lower", "NITI", "Pkg", 0), ("321774", "18x25 upper", "NITI", "Pkg", 1),
    ("321834", "18x25 upper ss", "SS", "Pkg", 1), ("324315", "Rabbit 6.5 oz, 3/16, 4.8 mm", "Elastik", "Pkg", 1),
    ("324322", "Rabbit 3.5 oz, 3/16, 4.7 mm", "Elastik", "Pkg", 0), ("329841", "marpe Mikroimplant 1.8/16", "mikroimplant", "W.pkg", 0),
    ("329842", "marpe Mikroimplant 1.8/12", "mikroimplant", "W.pkg", 1), ("322825", "20x20 bioadge", "gc", "Pkg", 1),
    ("455376", "bioedge 16x16", "gc", "Pkg", 1), ("322820", "014 initialloy", "gc", "Pkg", 0),
]


def kat():
    return st.Katalog([dict(id=i, name=n, category=c, unit=u, active=a) for i, n, c, u, a in CAT])


def test_parse_and_guess():
    assert st.parse_line("16×16 Upper Niti - 2t") == ("16×16 Upper Niti", 2)
    assert st.parse_line("Жидко текучий- 1та")[1] == 1
    assert st.parse_line("ортосол 1") == ("ортосол", 1)
    assert st.parse_line("ikkita ortosolo")[1] == 2
    assert st.parse_line("rabbit x2")[1] == 2
    assert st.parse_line("2×14 IZC -1 ta oldim") == ("2×14 IZC", 1)
    assert st.parse_line("Mikroimplant") == ("Mikroimplant", 1)
    k = kat()
    g = lambda s: (k.by_id[st.guess(k, st.parse_line(s)[0])["product_id"]]["name"], st.guess(k, st.parse_line(s)[0])["ishonch"])  # noqa
    assert g("ортосол 1") == ("orthosolo", "yuqori")
    assert g("Ortho solo-1 ta")[0] == "orthosolo"
    assert g("ditki 2")[0] == "Inno jidki plomba"
    assert g("Жидко текучый -1та")[0] == "Inno jidki plomba"
    assert g("16×16 Upper Niti - 2t") == ("16x16 upper", "yuqori")
    assert g("18×25 Upper SS- 2ta") == ("18x25 upper ss", "yuqori")
    assert g("1.8×16 микроимплант -2та")[0] == "marpe Mikroimplant 1.8/16"
    assert g("20×20 Bio-Edge - 2 ta")[0] == "20x20 bioadge"
    assert g("014 Intiolly - 2ta")[0] == "014 initialloy"
    assert g("Quyon elastic- 10ta")[0] == "Rabbit 6.5 oz, 3/16, 4.8 mm"
    assert st.guess(k, "Band Cement Blue")["product_id"] is None
    assert st.guess(k, "ortosol", {"ortosol": "322385"})["manba"] == "lug'at"


def _setup(db):
    for i, n, c, u, a in CAT:
        db.run("INSERT INTO products(id, name, category, unit, qty, active) VALUES(?,?,?,?,?,?)", (i, n, c, u, 5, a))
    db.set_meta("sklad_tanish", "1")
    db.set_meta("sklad_nazorat_boshi", "2026-12-01")


def test_checker_flow_alias_and_writeoff(env, monkeypatch, tmp_path):
    db, client, tg, bot = env
    _setup(db)
    monkeypatch.setattr("bot.today", lambda: "2026-12-22")
    t_s, t_h, t_c, t_b = (add_person(db, "Sevinch", taker=1), add_person(db, "Havoxon", taker=1),
                          add_person(db, "Tekshiruvchi", checker=1), add_person(db, "Boss", admin=1))
    for chat, tok in ((101, t_s), (102, t_h), (104, t_c), (103, t_b)):
        bot.handle(msg(chat, f"/start {tok}"))
    bot.ask_takers()
    bot.handle(msg(101, "ортосол 1\nditki 2\nBand Cement Blue -1та"))
    assert "Rahmat" in tg.last(101)[1]
    to_c = [m for m in tg.sent if m[0] == 104]
    assert "Tekshiring: Sevinch" in to_c[-4][1]
    assert "Sevinch: «ортосол 1» → taxmin: orthosolo, 1 Jr (yuqori)" == to_c[-3][1]
    assert to_c[-3][2] == ["sk:ok:1", "sk:fix:1", "sk:no:1"]
    assert "topilmadi" in to_c[-1][1] and to_c[-1][2][0] == "sk:fix:3"
    assert "Sevinch 22.12.2026" in tg.last(103)[1]        # super admin nusxa oladi
    # Havoxon ham orthosolo yozdi → takror, ikki marta sanalmaydi
    bot.handle(msg(102, "orthosolo 2"))
    assert "Sevinch ham shu kuni yozgan" in tg.last(104)[1] and "farq" in tg.last(104)[1]
    # to'g'ri / xato / olinmagan
    bot.handle(btn(104, "sk:ok:1"))
    assert "Tasdiqlandi: orthosolo" in tg.last(104)[1]
    bot.handle(btn(104, "sk:ok:1"))
    assert "allaqachon" in tg.last(104)[1]
    bot.handle(btn(104, "sk:fix:2"))
    assert any(b.startswith("sk:p:2:") for b in tg.last(104)[2])
    bot.handle(msg(104, "inno jidki"))
    bot.handle(btn(104, "sk:p:2:322385"))
    bot.handle(btn(104, "sk:q:2:3"))
    assert "Saqlandi: Inno jidki plomba, 3 Sr" in tg.last(104)[1]
    bot.handle(btn(104, "sk:no:3"))
    bot.handle(btn(104, "sk:no:4"))
    assert db.one("SELECT status FROM reports WHERE id=1")["status"] == "tasdiqlandi"
    al = st.aliases(db)
    assert al["ortosol"] == "329830" and al["ditki"] == "322385"
    assert st.guess(st.katalog(db), "ditki", al)["manba"] == "lug'at"
    # spisaniye nazorati: Cliniccards nusxasi
    conn = sqlite3.connect(tmp_path / "m.db")
    conn.executescript("""CREATE TABLE stock_invoices (id TEXT, number TEXT, type TEXT, date TEXT);
        CREATE TABLE stock_invoice_items (invoice_id TEXT, product_id TEXT, count REAL);
        CREATE TABLE meta (key TEXT, value TEXT);
        INSERT INTO stock_invoices VALUES ('a','1','WRITE_OFF','2026-12-22'), ('b','2','WRITE_OFF','2026-12-21');
        INSERT INTO stock_invoice_items VALUES ('a','329830',1), ('a','322385',1), ('b','322385',5), ('a','324315',7);""")
    conn.commit()
    monkeypatch.setattr("ichki.mirror", lambda: sqlite3.connect(tmp_path / "m.db"))
    db.run("UPDATE report_lines SET tekshirildi='2026-12-20 10:00:00' WHERE id=2")     # 24 soatdan oshgan
    assert bot.sklad_after_sync() == 1 and "Spisat qilindi: orthosolo" in tg.last(104)[1]
    assert bot.sklad_after_sync() == 0
    assert bot.remind_spisat(reverse=True) == 1
    to_b = [m[1] for m in tg.sent if m[0] == 103][-3:]
    assert "spisat qilinmagan" in to_b[0] and "24 soatdan oshdi" in to_b[1] and "ro'yxatda yo'q" in to_b[2]
    bot.remind_spisat()
    assert "24 soatdan" not in tg.last(103)[1]          # ogohlantirish bir marta
    db.run("UPDATE report_lines SET spisat_at=NULL WHERE id=1")
    res = st.compare(db, conn)
    assert [x["pname"] for x in res["done_now"]] == ["orthosolo"]
    assert res["missing"][0]["pname"] == "Inno jidki plomba" and res["missing"][0]["farq"] == 2   # 21.12 dagisi hisobga olinmaydi
    names = {e["name"]: e["soni"] for e in res["extra"]}
    assert names == {"Inno jidki plomba": 5, "Rabbit 6.5 oz, 3/16, 4.8 mm": 7}
    res2 = st.compare(db, conn)
    assert res2["done_now"] == []             # «spisat qilindi» bir marta
    db.run("UPDATE products SET qty=-1275 WHERE id='324315'")
    txt = st.reverse_text(res["extra"], st.overdraw(db))
    assert "kirimdan katta" in txt and "−1275" not in txt and "-1275" in txt
    assert "farq 2" in st.missing_text(res["missing"])
    s = st.week_stats(db, "2026-12-01", "2026-12-31")
    assert (s["togri"], s["tuzatildi"], s["olinmagan"]) == (1, 1, 2)
    assert "To'g'ri: 1" in st.week_text(s, "2026-12-16", "2026-12-22")


def test_page_and_toggle(env, monkeypatch):
    db, client, tg, bot = env
    _setup(db)
    db.set_meta("sklad_tanish", "0")
    pid = db.run("INSERT INTO people(name, is_taker, token) VALUES('Sevinch',1,'t1')")
    db.run("INSERT INTO reports(person_id, day, status, created_at, text) VALUES(?,?,?,?,?)",
           (pid, "2026-12-19", "adminda", "2026-12-19 18:00", "Ortho solo-1 ta\nBand Cement Blue-1ta"))
    monkeypatch.setenv("HISOBOT_PAROL", "maxfiy")
    import app as webapp
    import sklad_routes
    from fastapi.testclient import TestClient
    monkeypatch.setitem(sklad_routes._state, "db", db)
    monkeypatch.setattr(webapp, "attempts", __import__("auth").Attempts())
    c = TestClient(webapp.app)
    c.post("/login", data={"login": "admin", "parol": "maxfiy"})
    r = c.get("/sklad/tanish?dan=2026-12-16&gacha=2026-12-22")
    assert r.status_code == 200 and "«Ortho solo-1 ta»" in r.text and "orthosolo" in r.text and "— topilmadi" in r.text
    assert not db.q("SELECT 1 FROM report_lines")                  # sinov hech narsa yozmaydi
