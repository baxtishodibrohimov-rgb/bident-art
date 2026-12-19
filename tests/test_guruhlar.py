"""Kontragent guruhlari: taxmin, qo'lda berish, shifokor oyligi kontragenti to'liq ism bo'yicha, hisobot sahifasi."""
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from mcp_server import mirror, oylik  # noqa: E402
from test_claude_yozish import _web, svc  # noqa: E402,F401


def _db(path):
    conn = sqlite3.connect(path)
    conn.executescript(mirror.SCHEMA)
    conn.executemany("INSERT INTO staff(id, full_name, role) VALUES(?,?,?)", [
        ("87756", "Rasuljonov Abdulatif", "DOCTOR"), ("87070", "Собиров Ахрорхон", "MANAGER")])
    conn.execute("INSERT INTO patients(id, full_name, curator_id, curator) VALUES('9','X','87284','Mamatxonov Abdulmalik')")
    conn.executemany("INSERT INTO spendings(id, date, amount, paid, supplier, category, subcategory, period_from, period_to) "
                     "VALUES(?,?,?,?,?,?,?,?,?)", [
        ("s1", "2026-12-04", 1_000_000, 1_000_000, "Abdulatif", "Oyliklar", "Shifokor oyligi", "2026-11-28", "2026-12-04"),
        ("s2", "2026-12-04", 2_000_000, 2_000_000, "Ahrorxon Sobirov", "Oyliklar", "Shifokor oyligi", "2026-11-28", "2026-12-04"),
        ("s3", "2026-12-05", 500_000, 0, "Dilnoza", "Oyliklar", "Asistentlar oyligi", None, None),
        ("s4", "2026-12-06", 900_000, 0, "Abdulatif labaratoriya", "Material", "Laboratoriya", None, None),
        ("s5", "2026-12-06", 300_000, 0, "Ishxona (Saidahmad aka)", "Ishxona", "Ishxonaga", None, None),
        ("s6", "2026-12-07", 700_000, 0, "Jahongir", "Material", "Ortodontiya", None, None),
        ("s7", "2026-12-07", 100_000, 0, "SAROY", "Oyliklar", "Shifokor oyligi", None, None)])
    conn.executemany("INSERT INTO cash_flow(id, date, type, amount, supplier, cash_desk) VALUES(?,?,?,?,?,?)", [
        ("c1", "2026-12-04", "SPENDING", 1_000_000, "Abdulatif", "Naqd"),
        ("c2", "2026-12-08", "SPENDING", 50_000, "Tinchlik fondi", "Naqd")])
    conn.executemany("INSERT INTO payments(id, patient_id, date, amount, created_by) VALUES(?,?,?,?,?)", [
        ("p1", "9", "2026-12-01 06:00:00", 4_000_000, "Rasuljonov Abdulatif"),
        ("p2", "9", "2026-12-02 06:00:00", 10_000_000, "Собиров Ахрорхон")])
    mirror.derive(conn)                    # foizlar Sozlamalardan ko'chiriladi — sinovda keyin yozamiz
    conn.executemany("INSERT OR REPLACE INTO doctor_percents VALUES(?,?)", [("87756", 25), ("87070", 20)])
    conn.commit()
    conn.row_factory = sqlite3.Row
    return conn


def test_groups_links_and_salary_checks(tmp_path):
    conn = _db(tmp_path / "m.db")
    g = {k: v["guruh"] for k, v in oylik.supplier_groups(conn).items()}
    assert g["Abdulatif"] == g["Ahrorxon Sobirov"] == "Shifokor oyligi"
    assert g["Dilnoza"] == "Assistent oyligi" and g["Abdulatif labaratoriya"] == "Laboratoriya"
    assert g["Ishxona (Saidahmad aka)"] == "Ishxona" and g["Jahongir"] == "Material" and g["Tinchlik fondi"] == "Boshqa"
    # qo'lda: SAROY — boshqa
    assert oylik.supplier_groups(conn, {"SAROY": "Boshqa"})["SAROY"] == {**oylik.supplier_groups(conn)["SAROY"],
                                                                          "guruh": "Boshqa", "avto": False}
    # «Abdulatif» → Rasuljonov Abdulatif (Abdulmalik emas — to'liq so'z), «Ahrorxon Sobirov» → Собиров Ахрорхон
    links = oylik.salary_links(conn, oylik.names(conn))
    assert links["87756"]["names"] == ["Abdulatif"] and links["87070"]["names"] == ["Ahrorxon Sobirov"]
    assert "87284" not in links
    # 7-signal hisobi: Abdulatif 4 000 000 × 25% = 1 000 000 = yozilgan; Ahrorxon 10 000 000 × 20% = 2 000 000 = yozilgan
    chk = {x["doctor_id"]: x for x in oylik.salary_checks(conn, since="2026-01-01")}
    assert chk["87756"]["ulush"] == 1_000_000 and chk["87756"]["farq"] == 0
    assert chk["87070"]["ulush"] == 2_000_000 and chk["87070"]["schyot"] == 2_000_000
    rep = oylik.group_report(conn, "2026-12-01", "2026-12-31")
    assert rep["jami"]["Shifokor oyligi"]["yozilgan"] == 3_100_000 and rep["jami"]["Laboratoriya"]["yozilgan"] == 900_000
    assert rep["jami"]["Shifokor oyligi"]["tolangan"] == 1_000_000 and rep["jami"]["Boshqa"]["tolangan"] == 50_000
    assert len(rep["haftalar"]) == 2 and rep["oylar"][0]["davr"] == "2026-12"


def test_groups_page_and_save(tmp_path, monkeypatch, svc):
    path = tmp_path / "m.db"
    _db(path).close()
    monkeypatch.setenv("MCP_BAZA", str(path))
    webapp, db, c = _web(monkeypatch, svc)
    c.post("/login", data={"login": "admin", "parol": "maxfiy"})
    page = c.get("/kontragent-guruhlar?dan=2026-12-01&gacha=2026-12-31").text
    assert "Shifokor oyligi nazorati" in page and "Rasuljonov Abdulatif" in page and "Abdulatif labaratoriya" in page
    assert "avto: Laboratoriya" in page
    c.post("/kontragent-guruhlar", data={"g::SAROY": "Boshqa", "g::Jahongir": "avto"})
    assert svc.percents.supplier_groups() == {"SAROY": "Boshqa"}
    assert 'selected>Boshqa</option>' in c.get("/kontragent-guruhlar?dan=2026-12-01&gacha=2026-12-31").text
