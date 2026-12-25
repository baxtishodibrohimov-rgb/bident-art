"""MCP server (faqat o'qish) testlari. `mcp` paketi alohida venv'da — u yo'q joyda testlar o'tkazib yuboriladi."""
import json
import os
import sqlite3
import sys
import threading
import time
from datetime import date, timedelta
from pathlib import Path

import httpx
import pytest

pytest.importorskip("mcp.server.fastmcp")  # mcp 1.x (mcp_server/requirements.txt)
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from client import CliniccardsClient, RateLimiter  # noqa: E402
from mcp_server import mirror  # noqa: E402

T = date.today()
D = lambda n: (T + timedelta(days=n)).isoformat()  # noqa: E731
KEY = "k" * 43


def fake_api(request: httpx.Request) -> httpx.Response:
    assert request.method == "GET"          # faqat o'qish
    p, prm = request.url.path, dict(request.url.params)
    inside = lambda d: prm.get("from", "0") <= d[:10] <= prm.get("to", "9")  # noqa: E731
    data = []
    if p.endswith("/patients"):
        allp = [
            {"patient_id": 1, "code": "A-1", "lastname": "Karimov", "firstname": "Anvar", "phone": "+998 90 123-45-67",
             "balance_issued": "1500000", "balance_paid": "250000", "important_note": "Allergiya: lidokain",
             "statuses": [7], "next_visit_date": D(1),
             "curator_id": "11", "curator": "Rasuljonov Abdullatif", "plans": [5]},
            {"patient_id": 2, "code": "A-2", "lastname": "Olimova", "firstname": "Zarina", "phone": "998911112233",
             "balance_issued": "300000", "balance_paid": "500000",
             "curator_id": "10", "curator": "Собиров Ахрорхон"},
        ] + [{"patient_id": 100 + i, "lastname": f"Test{i}", "firstname": "X"} for i in range(600)]
        off, lim = int(prm.get("offset", 0)), int(prm.get("limit", 500))
        data = allp[off:off + lim]
    elif p.endswith("/staff"):
        data = [{"doctor_id": 10, "lastname": "Sobirov", "firstname": "Ahror", "role": "doctor"},
                {"doctor_id": 11, "lastname": "Rasuljonov", "firstname": "Abdullatif", "role": "doctor"}]
    elif p.endswith("/cabinets"):
        data = [{"cabinet_id": 1, "name": "1-kabinet"}]
    elif p.endswith("/cash-desks"):
        data = [{"id": 5, "name": "Naqd", "type": "cash", "currency": "UZS", "status": "active"}]
    elif p.endswith("/patientStatuses"):
        data = [{"status_id": 7, "name": "VIP"}]
    elif p.endswith("/prices"):
        data = [{"group_id": 1, "group_name": "Implantatsiya", "item_id": 1, "item_name": "Implant Osstem", "item_price": "4500000"},
                {"group_id": 2, "group_name": "Terapiya", "item_id": 2, "item_name": "Plomba", "item_price": "350000"}]
    elif p.endswith("/visits"):
        data = [v for v in [
            {"visit_id": 1, "patient_id": 1, "doctor_id": 10, "doctor": "Sobirov Ahror", "cabinet": "1-kabinet",
             "status": "PLANNED", "visit_start": f"{D(1)} 10:00:00", "visit_end": f"{D(1)} 11:00:00",
             "price_items": [{"price_item_name": "Plomba", "price": 350000}]},
            {"visit_id": 2, "patient_id": 2, "doctor_id": 11, "doctor": "Rasuljonov Abdullatif",
             "status": "CANCELLED", "visit_start": f"{D(1)} 12:00:00", "visit_end": f"{D(1)} 12:30:00"},
            {"visit_id": 3, "patient_id": 1, "doctor_id": 10, "doctor": "Sobirov Ahror",
             "status": "DID_NOT_COME", "visit_start": f"{D(-3)} 09:00:00", "visit_end": f"{D(-3)} 09:30:00"},
        ] if inside(v["visit_start"])]
    elif "/planItems/" in p:
        st = p.rsplit("/", 1)[1]
        data = [i for i in [
            {"plan_item_id": 1, "patient_id": 1, "name": "Implant Osstem", "tooth": 36, "amount": 1, "price": 4500000,
             "price_with_discount": 1200000, "paid": 250000, "status": "DONE", "done_by": "Sobirov Ahror",
             "done_by_doctor_id": 10, "marked_done_date": f"{D(-3)} 10:00:00", "date_created": f"{D(-10)} 10:00:00"},
            {"plan_item_id": 2, "patient_id": 1, "name": "Koronka", "tooth": 36, "amount": 1, "price": 300000,
             "price_with_discount": 300000, "paid": 0, "status": "NEW", "date_created": f"{D(-3)} 10:00:00"},
            {"plan_item_id": 3, "patient_id": 2, "name": "Plomba", "tooth": 11, "amount": 1, "price": 300000,
             "price_with_discount": 300000, "paid": 300000, "status": "INVOICED", "done_by": "Rasuljonov Abdullatif",
             "done_by_doctor_id": 11, "marked_done_date": f"{D(-2)} 10:00:00", "date_created": f"{D(-2)} 10:00:00"},
        ] if i["status"] == st and inside(i["marked_done_date"] if st != "NEW" else i["date_created"])]
    elif p.endswith("/payments"):
        data = [x for x in [
            {"payment_id": 1, "patient_id": 1, "date": f"{D(-3)} 11:00:00", "amount": "250000", "created_by": "Sobir Fahrorxon",
             "cash_desk": {"id": 5, "name": "Naqd", "currency": "UZS"}},
            {"payment_id": 2, "patient_id": 2, "date": f"{D(-2)} 11:00:00", "amount": "500000", "created_by": "Admin",
             "cash_desk": {"id": 5, "name": "Naqd", "currency": "UZS"}},
        ] if inside(x["date"])]
    elif p.endswith("/spendings/"):
        data = [x for x in [
            {"id": 1, "amount": "800000", "paid": "500000", "payment_status": "Partially", "date_issued": D(-2),
             "supplier": {"id": 77, "name": "Dental Lab"}, "spendings_category": {"id": 1, "name": "Laboratoriya"},
             "payments": [{"amount": -500000, "cash_desk_id": 5, "cash_desk_name": "Naqd", "payment_type": "SPENDING"}]},
            {"id": 2, "amount": "300000", "paid": "300000", "date_issued": D(-1),
             "member": {"id": 11, "lastname": "Rasuljonov", "firstname": "Abdullatif"},
             "spendings_category": {"id": 2, "name": "Oyliklar"}, "spendings_subcategory": {"id": 3, "name": "Shifokor oyligi"}},
            {"id": 3, "amount": "100000", "paid": "100000", "date_issued": D(-1),
             "supplier": {"id": 78, "name": "Rasuljonov Abdulatif"}, "spendings_category": {"id": 2, "name": "Oyliklar"}},
        ] if inside(x["date_issued"])]
    elif p.endswith("/cash-flow-operations"):
        mdy = lambda n: (T + timedelta(days=n)).strftime("%d.%m.%Y")  # noqa: E731  (klinikada dd.mm.yyyy)
        data = [x for x in [
            {"date_issued": mdy(-3), "type": "PAYMENT", "amount": "250000", "cash_desk_name": "Naqd", "cash_desk_id": "5",
             "patient": "Karimov Anvar", "patient_id": "1", "created_by": "Admin"},
            {"date_issued": mdy(-2), "type": "SPENDING", "amount": "500000", "cash_desk_name": "Naqd", "cash_desk_id": "5",
             "supplier": "Dental Lab", "spendings_category": "Laboratoriya"},
            {"date_issued": mdy(-2), "type": "MONEYBACK", "amount": "50000", "cash_desk_name": "Naqd", "cash_desk_id": "5",
             "patient": "Olimova Zarina", "patient_id": "2"},
        ] if inside(day_of(x["date_issued"]))]
    elif p.endswith("/stock-products"):
        data = [{"product_id": 900, "product_name": "Implant Osstem 4.0", "category_name": "Implant", "measure_name": "dona"},
                {"product_id": 901, "product_name": "Kofferdam", "category_name": "Material"}]
    elif p.endswith("/stock-invoices"):
        data = [x for x in [
            {"invoice_id": 1, "invoice_number": "K-1", "type": "INCOME", "date": D(-5), "supplier_id": 77,
             "supplier_name": "Implant Market", "total_price": "1000000",
             "invoice_items": [{"product_id": 900, "count": 10, "price": 100000, "total_price": 1000000}]},
            {"invoice_id": 2, "invoice_number": "S-1", "type": "WRITE_OFF", "date": D(-1), "total_price": "300000",
             "invoice_items": [{"product_id": 900, "count": 3, "price": 100000, "total_price": 300000}]},
        ] if inside(x["date"])]
    elif p.endswith("/plans"):
        data = [{"plan_id": 5, "plan_name": "Implantatsiya rejasi", "doctor_id": 10, "date_created": f"{D(-10)} 10:00:00",
                 "plan_total_with_discount": "1500000", "plan_total_done_with_discount": "1200000"}] \
            if inside(D(-10)) else []
    elif p.endswith("/stages/"):
        data = [{"patient_id": 1, "id": "s1", "date": f"{D(-3)} 10:00:00", "name": "Implant qo'yildi", "text": "<p>36 tish</p>",
                 "created_by": "Sobirov Ahror", "comments": [{"date": f"{D(-3)} 10:05:00", "text": "<p>Og'riq yo'q</p>"}]}] \
            if prm.get("offset") == "0" else []
    elif "/deposits-list/" in p:
        data = [{"id": 1, "amount": 200000, "return": False, "issue_date": f"{D(-2)} 11:00:00", "comment": "Avans"}] \
            if p.endswith("/2") else []
    elif p.endswith("/clinic-profile"):
        data = {"name": "Bident art", "logo": "data:image/png;base64,AAAA"}
    elif p.endswith("/sub-clinics"):
        data = [{"id": 1, "name": "Asosiy filial", "status": "ACTIVE"}]
    return httpx.Response(200, json={"result": "success", "data": data})


def day_of(dmy: str) -> str:
    d, m, y = dmy.split(".")
    return f"{y}-{m}-{d}"


@pytest.fixture()
def built(tmp_path, monkeypatch):
    db = tmp_path / "mirror.db"
    (tmp_path / "foizlar.json").write_text(json.dumps({"default": 0, "doctors": {"11": 30}}))
    monkeypatch.setenv("FOIZLAR_FAYL", str(tmp_path / "foizlar.json"))
    client = CliniccardsClient("test-token", transport=httpx.MockTransport(fake_api), limiter=RateLimiter(10_000, 1))
    mirror.full_sync(client, db, T - timedelta(days=200), log=lambda *_: None)
    monkeypatch.setenv("MCP_BAZA", str(db))
    import importlib
    from mcp_server import server
    importlib.reload(server)
    return server, db, client


def tools(server):
    mcp = server.build(KEY, ["127.0.0.1:*", "testserver"])
    return {t.name: t.fn for t in mcp._tool_manager.list_tools()}


def test_mirror_built(built):
    _, db, client = built
    c = sqlite3.connect(db)
    assert c.execute("SELECT COUNT(*) FROM patients").fetchone()[0] == 602
    assert c.execute("SELECT debt FROM patients WHERE id='1'").fetchone()[0] == 1250000
    assert c.execute("SELECT COUNT(*) FROM plan_items").fetchone()[0] == 3
    assert oct(os.stat(db).st_mode)[-3:] == "640"
    c.close()
    mirror.quick_sync(client, db, log=lambda *_: None)
    assert not mirror.needs_full(db)
    c = sqlite3.connect(db)
    assert c.execute("SELECT COUNT(*) FROM visits").fetchone()[0] == 3
    assert c.execute("SELECT COUNT(*) FROM payments").fetchone()[0] == 2


def test_som_format():
    from mcp_server.server import som
    assert som(1250000) == "1 250 000 so'm"
    assert som(-5000.4) == "-5 000 so'm"
    assert som(None) == "0 so'm"


def test_tools(built):
    server, *_ = built
    t = tools(server)
    assert set(t) == {"bemor_qidirish", "bemor_kartasi", "qabullar", "bajarilgan_ishlar", "moliya_hisoboti",
                      "narxlar", "klinika_royxatlari", "baza_sxemasi", "sql_sorov", "xarajatlar", "kontragentlar",
                      "kassa_harakati", "ombor", "shifokor_hisobi", "shifokor_oyligi", "bot_xabarlari", "sklad_holati",
                      "yozuvlar_jurnali", "kunlik_tushumni_tasdiqlash", "qabul_holatini_belgilash", "mahsulot_rasmini_qoyish",
                      "xodimlar", "dastur_sxemasi", "dastur_sorov"}
    r = t["bemor_qidirish"]("karimov anvar")
    assert r["topildi"] == 1 and r["bemorlar"][0]["qarz"] == "1 250 000 so'm"
    assert t["bemor_qidirish"]("90 123 45")["bemorlar"][0]["id"] == "1"
    assert t["bemor_qidirish"]("2")["bemorlar"][0]["fish"] == "Olimova Zarina"
    assert t["bemor_qidirish"]("Olimova")["bemorlar"][0]["avans"] == "200 000 so'm"

    k = t["bemor_kartasi"]("1")
    assert k["shaxsiy"]["muhim_izoh"] == "Allergiya: lidokain" and k["shaxsiy"]["statuslar"] == ["VIP"]
    assert k["balans"]["qarz"] == "1 250 000 so'm"
    assert k["bajarilgan_ishlar"]["jami"] == "1 200 000 so'm"
    assert k["davolash_rejasi"]["royxat"][0]["xizmat"] == "Koronka"
    assert k["tolovlar"]["jami"] == "250 000 so'm"
    assert len(k["qabullar"]["kelgusi"]) == 1 and k["qabullar"]["otgan"][0]["holat"] == "kelmadi"

    q = t["qabullar"](D(1), None, None, None, False)
    assert q["jami"] == 1 and q["royxat"][0]["bemor"] == "Karimov Anvar"
    assert t["qabullar"](D(1), None, None, None, True)["jami"] == 2
    assert t["qabullar"](D(-5), D(5), "sobirov", None, False)["jami"] == 2

    b = t["bajarilgan_ishlar"](D(-7), D(0), None)
    assert b["soni"] == 2 and b["jami"] == "1 500 000 so'm" and b["tolanmagan"] == "950 000 so'm"
    assert t["bajarilgan_ishlar"](D(-7), D(0), "Rasuljonov")["jami"] == "300 000 so'm"

    m = t["moliya_hisoboti"](D(-7), D(0), True)
    assert m["tushum"]["jami"] == "750 000 so'm" and m["tushum"]["tolovlar_soni"] == 2
    assert m["qarzlar_hozir"]["umumiy_qarz"] == "1 250 000 so'm" and m["qarzlar_hozir"]["umumiy_avans"] == "200 000 so'm"
    assert m["shifokor_kesimi"][0]["shifokor"] == "Sobirov Ahror"

    assert t["narxlar"]("implant")["guruhlar"]["Implantatsiya"][0]["narx"] == "4 500 000 so'm"
    assert len(t["klinika_royxatlari"]()["xodimlar"]) == 2
    assert "patients" in t["baza_sxemasi"](None)["jadvallar"]
    assert "debt" in t["baza_sxemasi"]("patients")["tuzilishi"]


def test_sql_readonly_and_limit(built):
    server, db, _ = built
    sql = tools(server)["sql_sorov"]
    r = sql("SELECT COUNT(*) AS n FROM patients")
    assert r["qatorlar"] == [[602]]
    big = sql("SELECT id FROM patients")
    assert big["soni"] == 500 and big["kesildi"] is True
    assert sql("WITH x AS (SELECT 1 AS a) SELECT a FROM x")["qatorlar"] == [[1]]
    for bad in ("DELETE FROM patients", "UPDATE patients SET debt=0", "INSERT INTO meta VALUES ('a','b')",
                "DROP TABLE patients", "SELECT 1; DELETE FROM patients", "PRAGMA writable_schema=1",
                "ATTACH DATABASE '/tmp/x.db' AS x", "WITH x AS (SELECT 1) DELETE FROM patients",
                "SELECT load_extension('x')"):
        with pytest.raises(ValueError):
            sql(bad)
    # hatto to'g'ridan-to'g'ri ulanishda ham yozib bo'lmaydi
    conn = server.connect()
    with pytest.raises(sqlite3.DatabaseError):
        conn.execute("DELETE FROM patients")
    conn.close()
    assert sqlite3.connect(db).execute("SELECT COUNT(*) FROM patients").fetchone()[0] == 602


def test_sql_timeout(built, monkeypatch):
    server, *_ = built
    monkeypatch.setattr(server, "SQL_TIMEOUT", 0.2)
    with pytest.raises(ValueError, match="soniya"):
        tools(server)["sql_sorov"]("WITH RECURSIVE r(n) AS (SELECT 1 UNION ALL SELECT n+1 FROM r) SELECT count(*) FROM r")


def test_http_secret_path(built):
    import socket
    import uvicorn
    server, *_ = built
    s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
    app = server.build(KEY, ["127.0.0.1:*"]).streamable_http_app()
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    th = threading.Thread(target=srv.run, daemon=True)
    th.start()
    for _ in range(50):
        if srv.started:
            break
        time.sleep(0.1)
    h = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
    base = f"http://127.0.0.1:{port}"
    init = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}}
    try:
        with httpx.Client(trust_env=False) as c:
            assert c.post(f"{base}/mcp/notogri", json=init, headers=h).status_code == 404
            assert c.post(f"{base}/mcp/", json=init, headers=h).status_code == 404
            r = c.post(f"{base}/mcp/{KEY}", json=init, headers=h)
            assert r.status_code == 200 and r.json()["result"]["serverInfo"]["name"] == "Bident art"
            r = c.post(f"{base}/mcp/{KEY}", headers=h, json={"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                       "params": {"name": "bemor_qidirish", "arguments": {"qidiruv": "Karimov"}}})
            body = json.loads(r.json()["result"]["content"][0]["text"])
            assert body["bemorlar"][0]["qarz"] == "1 250 000 so'm"
            bad = c.post(f"{base}/mcp/{KEY}", json=init, headers={**h, "Host": "yomon.uz"})
            assert bad.status_code in (400, 421)
    finally:
        srv.should_exit = True
        th.join(5)


def test_mirror_all_sources(built):
    _, db, client = built
    c = sqlite3.connect(db)
    n = lambda t: c.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]  # noqa: E731
    assert (n("spendings"), n("spending_payments"), n("cash_flow"), n("stock_products"), n("stock_invoices"),
            n("stock_invoice_items"), n("plans"), n("stages"), n("stage_comments"), n("deposits"), n("subclinics")) == \
        (3, 1, 3, 2, 2, 2, 1, 1, 1, 1, 1)
    assert c.execute("SELECT date FROM cash_flow WHERE type='PAYMENT'").fetchone()[0] == D(-3)
    assert c.execute("SELECT patient_id FROM plans").fetchone()[0] == "1"
    assert c.execute("SELECT text FROM stages").fetchone()[0] == "36 tish"
    assert "logo" not in c.execute("SELECT value FROM settings WHERE key='clinic-profile'").fetchone()[0]
    assert c.execute("SELECT percent FROM doctor_percents WHERE doctor_id='11'").fetchone()[0] == 30
    assert {r[0] for r in c.execute("SELECT name FROM suppliers")} == {"Dental Lab", "Rasuljonov Abdulatif", "Implant Market"}
    assert c.execute("SELECT sign FROM stock_invoices WHERE id='2'").fetchone()[0] == -1
    c.close()
    # tez yangilash: oyna qayta yoziladi, takrorlanmaydi
    mirror.quick_sync(client, db, log=lambda *_: None)
    c = sqlite3.connect(db)
    assert (n("spendings"), n("spending_payments"), n("cash_flow"), n("stock_invoice_items"), n("stages")) == (3, 1, 3, 2, 1)
    c.close()


def test_quick_sync_keeps_rows_when_api_fails(built):
    _, db, _ = built

    def broken(request):
        if request.url.path.endswith("/cash-flow-operations"):
            return httpx.Response(200, json={"result": "error", "error": "No access"})
        return fake_api(request)
    client = CliniccardsClient("test-token", transport=httpx.MockTransport(broken), limiter=RateLimiter(10_000, 1))
    mirror.quick_sync(client, db, log=lambda *_: None)
    c = sqlite3.connect(db)
    assert c.execute("SELECT COUNT(*) FROM cash_flow").fetchone()[0] == 3
    assert "No access" in c.execute("SELECT value FROM meta WHERE key='xatolar'").fetchone()[0]


def test_new_tools(built):
    server, *_ = built
    t = tools(server)
    x = t["xarajatlar"](D(-7), D(0), None, None)
    assert x["jami"] == "1 200 000 so'm" and x["tolanmagan"] == "300 000 so'm"
    assert t["xarajatlar"](D(-7), D(0), "oylik", None)["jami"] == "400 000 so'm"

    k = t["kontragentlar"](None, None, None)
    assert k["kontragentlar"][0]["nomi"] == "Dental Lab" and k["kontragentlar"][0]["qarz"] == "300 000 so'm"
    d = t["kontragentlar"]("dental", None, None)["kontragentlar"][0]
    assert d["kassadan_tolovlar_jami"] == "500 000 so'm" and d["kassadan_tolovlar"][0]["sana"] == server.dmy(D(-2))

    f = t["kassa_harakati"](D(-7), D(0), None, None)
    assert (f["kirim"], f["chiqim"], f["sof"]) == ("250 000 so'm", "550 000 so'm", "-300 000 so'm")
    assert t["kassa_harakati"](D(-7), D(0), "naqd", "SPENDING")["chiqim"] == "500 000 so'm"

    o = t["ombor"]("implant", None, None)
    assert o["mahsulotlar"][0]["qoldiq"] == 7 and o["mahsulotlar"][0]["oxirgi_narx"] == "100 000 so'm"
    assert len(o["tarix"]["Implant Osstem 4.0"]) == 2

    # kurator bo'yicha: bemor 1 ning kuratori Rasuljonov (ishni Sobirov bajargan bo'lsa ham)
    h = t["shifokor_hisobi"](D(-7), D(0), "abdullatif", None, "tushum")["shifokorlar"][0]
    assert h["id"] == "11" and h["bajarilgan_ish"]["summa"] == "1 200 000 so'm"
    assert h["bajarilgan_ish"]["boshqa_shifokor_nomiga_yozilgan"]["soni"] == 1
    assert h["tushum"]["summa"] == "250 000 so'm" and h["foiz"] == "30%" and h["ulush"] == "75 000 so'm"
    assert h["berilgan"]["summa"] == "400 000 so'm" and h["qolgan_qarz"] == "-325 000 so'm"
    assert t["shifokor_hisobi"](D(-7), D(0), "Abdullatif", 25, "ish")["shifokorlar"][0]["ulush"] == "300 000 so'm"
    s = t["shifokor_hisobi"](D(-7), D(0), "Собиров", None, "tushum")["shifokorlar"][0]
    assert s["id"] == "10" and s["foiz"] == "25%" and s["tushum"]["summa"] == "500 000 so'm"
    assert t["shifokor_hisobi"](D(-7), D(0), None, None, "tushum")["jami"] is not None

    k = t["bemor_kartasi"]("1")
    assert k["davolash_rejalari"][0]["nomi"] == "Implantatsiya rejasi"
    assert k["davolash_tarixi"][0]["izohlar"][0]["matn"] == "Og'riq yo'q"
    assert t["bemor_kartasi"]("2")["depozitlar"][0]["summa"] == "200 000 so'm"
    r = t["klinika_royxatlari"]()
    assert r["kuratorlar"][0]["bemorlar"] >= 1 and r["filiallar"] == ["Asosiy filial"]
    sx = t["baza_sxemasi"](None)
    assert {"spendings", "cash_flow", "stock_invoices", "plans", "stages", "suppliers"} <= set(sx["jadvallar"])
    assert "debt" in sx["jadvallar"]["patients"] and "<" not in sx["jadvallar"]["patients"]
    assert t["moliya_hisoboti"](D(-7), D(0), False)["xarajatlar"]["jami"] == "1 200 000 so'm"


def test_name_matching():
    from mcp_server.server import norm, same_person
    assert norm("Собиров Ахрорхон") == "sobirov ahrorhon"
    assert same_person("Собиров Ахрорхон", "Sobirov Ahror")
    assert same_person("Rasuljonov Abdullatif", "Расулжонов Абдулатиф")
    assert not same_person("Собиров Ахрорхон", "Собирова Сарвиноз")


def test_write_and_pay_tools(built, monkeypatch):
    """Yozish toollari faqat ichki API ga (kalit bilan) boradi; shifokor_oyligi ko'zgudan hisoblaydi."""
    server, db, _ = built
    t = tools(server)
    assert {"shifokor_oyligi", "bot_xabarlari", "yozuvlar_jurnali", "kunlik_tushumni_tasdiqlash",
            "qabul_holatini_belgilash"} <= set(t)
    # boshqa yozish tooli yo'q
    assert not {n for n in t if any(w in n for w in ("ochir", "delete", "update", "insert", "yoz_sql"))}
    monkeypatch.delenv("ICHKI_KALIT", raising=False)
    with pytest.raises(RuntimeError, match="ICHKI_KALIT"):
        t["kunlik_tushumni_tasdiqlash"](D(-1), 100000, "Ali")
    monkeypatch.setenv("ICHKI_KALIT", "i" * 40)
    sent = []

    def fake_request(method, url, headers=None, timeout=None, **kw):
        sent.append((method, url, headers, kw))
        if url.endswith("/ichki/tushum-tasdiq"):
            return httpx.Response(200, json={"tasdiq_id": 1, "jurnal_id": 5, "sana": kw["json"]["sana"],
                                             "summa": 100000, "kassa_summa": 150000, "farq": -50000})
        if url.endswith("/ichki/qabul-holati"):
            return httpx.Response(200, json={"xato": "Hali bo'lmagan qabul uchun belgilanmaydi"})
        return httpx.Response(200, json={"dan": D(-1), "gacha": D(0), "rows": [
            {"id": 1, "vaqt": f"{D(0)} 10:00:00", "tg_id": 7, "tg_ism": "M", "xodim": "Madina", "staff_id": None,
             "staff_ism": "", "tur": "tushum", "summa": 2000000, "matn": "jami 2 mln", "javob": "Rahmat"}],
            "daily": {D(0): {"Madina": {"xabarlar": 1, "tushum_xabarlari": 1, "aytilgan_tushum": 2000000}}},
            "tasdiqlar": {D(0): {"summa": 2000000, "tasdiqladi": "Ali", "vaqt": f"{D(0)} 11:00:00"}}})

    monkeypatch.setattr(httpx, "request", fake_request)
    r = t["kunlik_tushumni_tasdiqlash"](D(-1), 100000, "Ali")
    assert r["farq"] == "-50 000 so'm" and r["kassa_summa"] == "150 000 so'm"
    method, url, headers, kw = sent[-1]
    assert method == "POST" and url == "http://127.0.0.1:8095/ichki/tushum-tasdiq"
    assert headers == {"x-ichki-kalit": "i" * 40} and kw["json"]["kim"] == "Ali"
    with pytest.raises(ValueError, match="Hali bo'lmagan"):
        t["qabul_holatini_belgilash"]("123", "keldi")
    assert sent[-1][3]["json"] == {"qabul_id": "123", "holat": "keldi", "kim": None}
    b = t["bot_xabarlari"](tur="tushum")
    assert b["kunlik_jamlanma"][server.dmy(D(0))]["Madina"]["aytilgan_tushum"] == "2 000 000 so'm"
    assert b["xabarlar"][0]["xodim"] == "Madina" and sent[-1][3]["params"] == {"tur": "tushum"}
    # qabullar natijasida id bor (qabul_holatini_belgilash uchun)
    q = t["qabullar"](D(-30), D(30), bekorlarni_qoshish=True)
    assert all(v["id"] for v in q["royxat"])
    # shifokor_oyligi — hisobot bilan bir xil hisob
    pay = t["shifokor_oyligi"](D(-200), D(0))
    assert "qabul qilgan" in pay["qoida"] and pay["malumot_holati"]
    for d in pay["shifokorlar"]:
        assert d["tushum"].endswith("so'm") and d["haftalar"]
    if pay["shifokorlar"]:
        one = t["shifokor_oyligi"](D(-200), D(0), pay["shifokorlar"][0]["id"])
        assert "kunlar" in one["shifokorlar"][0] and "tolovlar" in one["shifokorlar"][0]
    with pytest.raises(ValueError):
        t["shifokor_oyligi"](D(-10), D(0), "Mavjudemas Odam")


def test_app_read_tools(built, monkeypatch):
    """xodimlar / dastur_sxemasi / dastur_sorov — faqat o'qiydigan ichki manzillarga boradi."""
    server, *_ = built
    t = tools(server)
    monkeypatch.setenv("ICHKI_KALIT", "i" * 40)
    sent = []

    def fake_request(method, url, headers=None, timeout=None, **kw):
        sent.append((method, url.rsplit("/", 1)[-1], kw.get("json")))
        if url.endswith("/sorov") and "DELETE" in kw["json"]["sql"]:
            return httpx.Response(200, json={"xato": "Faqat SELECT (yoki WITH ... SELECT) so'rovi"})
        return httpx.Response(200, json={"ok": url.rsplit("/", 1)[-1]})

    monkeypatch.setattr(httpx, "request", fake_request)
    assert t["xodimlar"]() == {"ok": "xodimlar"}
    assert t["dastur_sxemasi"]() == {"ok": "sxema"}
    assert t["dastur_sorov"]("SELECT 1") == {"ok": "sorov"}
    with pytest.raises(ValueError, match="Faqat SELECT"):
        t["dastur_sorov"]("DELETE FROM people")
    assert sent == [("GET", "xodimlar", None), ("GET", "sxema", None), ("POST", "sorov", {"sql": "SELECT 1"}),
                    ("POST", "sorov", {"sql": "DELETE FROM people"})]


def test_sklad_holati(built, monkeypatch):
    server, *_ = built
    t = tools(server)
    monkeypatch.setenv("ICHKI_KALIT", "i" * 40)
    sent = []

    def fake_request(method, url, headers=None, timeout=None, **kw):
        sent.append((method, url.rsplit("/", 1)[-1], kw.get("params")))
        return httpx.Response(200, json={
            "dan": "2026-12-10", "gacha": "2026-12-17", "klinika_ishladi": {"2026-12-17": True},
            "hisobotlar": [{"sana": "2026-12-17", "xodim": "Sevinch", "holat": "yozdi",
                            "qatorlar": [{"yozgani": "1. Mikroimplant 2 ta", "nomi": "Mikroimplant", "soni": 2,
                                          "skladdagi_mahsulot": "Mikroimplant 1.8", "birlik": "dona"}]}],
            "kam_qolgan": [{"nomi": "ICC", "qoldiq": 1, "chegara": 3, "birlik": "dona", "oxirgi_narx": 45000}],
            "chegarasiz_mahsulotlar_soni": 4, "spisat_qilinmagan": []})

    monkeypatch.setattr(httpx, "request", fake_request)
    r = t["sklad_holati"](dan="2026-12-10")
    assert sent == [("GET", "sklad", {"dan": "2026-12-10"})]
    assert r["davr"] == "10.12.2026 – 17.12.2026" and r["klinika_ishladi"] == {"17.12.2026": "ishladi"}
    assert r["hisobotlar"][0]["sana"] == "17.12.2026" and r["kam_qolgan"][0]["oxirgi_narx"] == "45 000 so'm"


def test_cash_flow_dates_and_no_duplicates(tmp_path):
    """Kassa harakati: «01.12.2026» = 1-dekabr; qayta yuklashda takrorlanmaydi, bir kundagi ikkita bir xil to'lov qoladi."""
    from datetime import date as _date
    import sana
    assert sana.parse_day("05.03.2026") == "2026-03-05" and sana.parse_day("01.12.2026") == "2026-12-01"
    assert sana.parse_day("21.01.2025") == "2025-01-21" and sana.parse_day("01.21.2025") == "2025-01-21"
    assert sana.parse_day("05.03.2026", order="mdy") == "2026-05-03"
    # davr ichida faqat bitta o'qish to'g'ri kelsa — o'shasi (tartib mdy bo'lsa ham)
    assert sana.parse_day("05.03.2026", _date(2026, 3, 1), _date(2026, 3, 31), order="mdy") == "2026-03-05"
    assert sana.detect_order(["01.12.2026", "18.12.2026"]) == "dmy" and sana.detect_order(["12.18.2026"]) == "mdy"
    assert sana.detect_order(["01.12.2026"]) is None

    small = [T - timedelta(days=n) for n in range(1, 59) if (T - timedelta(days=n)).day <= 12
             and (T - timedelta(days=n)).day != (T - timedelta(days=n)).month][:2]
    old = next(T - timedelta(days=n) for n in range(90, 180) if (T - timedelta(days=n)).day <= 12
               and (T - timedelta(days=n)).day != (T - timedelta(days=n)).month)
    truth = [  # (haqiqiy sana, summa, oluvchi)
        (small[0], 1680000, "Havoxon"), (small[0], 50000, "Senich"), (small[0], 50000, "Senich"),  # 2 ta bir xil — ikkalasi haqiqiy
        (small[1], 700000, "Jahongir"), (old, 1830000, "Jahongir"), (T - timedelta(days=1), 2500000, "Jahongir")]

    def api(request):
        p, prm = request.url.path, dict(request.url.params)
        if p.endswith("/cash-flow-operations"):
            a, b = _date.fromisoformat(prm["from"]), _date.fromisoformat(prm["to"])
            return httpx.Response(200, json={"result": "success", "data": [
                {"date_issued": d.strftime("%d.%m.%Y"), "type": "SPENDING", "amount": str(x), "cash_desk_id": "5",
                 "cash_desk_name": "Naqd so'm", "currency": "UZS", "supplier": who, "created_by": "Admin"}
                for d, x, who in truth if a <= d <= b]})
        return fake_api(request)
    client = CliniccardsClient("t", transport=httpx.MockTransport(api), limiter=RateLimiter(10_000, 1))
    db = tmp_path / "m.db"
    mirror.full_sync(client, db, T - timedelta(days=200), log=lambda *_: None)
    for _ in range(3):                              # har soatlik tez yangilash
        mirror.quick_sync(client, db, log=lambda *_: None)
    c = sqlite3.connect(db)
    got = sorted(c.execute("SELECT date, amount, supplier FROM cash_flow").fetchall())
    assert got == sorted((d.isoformat(), float(x), who) for d, x, who in truth)
    assert c.execute("SELECT COUNT(DISTINCT id) FROM cash_flow").fetchone()[0] == len(truth)
    assert c.execute("SELECT value FROM meta WHERE key='sxema'").fetchone()[0] == mirror.SCHEMA_VERSION
    c.close()
    assert not mirror.needs_full(db)
    c = sqlite3.connect(db)
    c.execute("UPDATE meta SET value='1' WHERE key='sxema'")
    c.commit()
    c.close()
    assert mirror.needs_full(db)                    # eski tuzilish → keyingi yangilash to'liq


def test_counterparty_balance_like_cliniccards(built):
    """To'langan — kassadan shu kontragentga berilgan BARCHA pul (schyotga bog'lanmagani ham), qaytarish minus;
    oylik / ishxona kontragenti chiqadi, aralash kontragent esa barcha schyotlari bilan qoladi."""
    server, db, _ = built
    c = sqlite3.connect(db)
    c.executemany("INSERT INTO spendings(id, date, amount, paid, supplier, category, subcategory) VALUES(?,?,?,?,?,?,?)", [
        ("j1", D(-30), 3370200, 3370200, "Jahongir", "Material", "Ortodontiya"),
        ("j2", D(-20), 14520000, 2000000, "Jahongir", "Material", "Ortodontiya"),
        ("j3", D(-10), 800000, 0, "Jahongir", "Ishxona", "Oshxonaga"),
        ("h1", D(-10), 1680000, 1680000, "Havoxon", "Oyliklar", "Asistentlar oyligi"),
        ("i1", D(-10), 500000, 500000, "Ishxona (Saidahmad aka)", "Ishxona", "Ishxonaga")])
    c.executemany("INSERT INTO cash_flow(id, date, type, amount, cash_desk, supplier, category) VALUES(?,?,?,?,?,?,?)", [
        ("c1", D(-30), "SPENDING", 3000000, "Karta", "Jahongir", "Material"),
        ("c2", D(-29), "SPENDING", 370200, "Naqd", "Jahongir", ""),
        ("c3", D(-20), "SPENDING", 2000000, "Naqd", "Jahongir", "Material"),
        ("c4", D(-5), "SPENDING", 6000000, "Naqd", "Jahongir", ""),          # schyotga bog'lanmagan
        ("c5", D(-4), "MONEYBACK", 100000, "Naqd", "Jahongir", ""),          # qaytarish
        ("c6", D(-10), "SPENDING", 1680000, "Naqd", "Havoxon", ""),
        ("c7", D(-10), "SPENDING", 500000, "Naqd", "Ishxona (Saidahmad aka)", "")])
    c.commit()
    c.close()
    t = tools(server)
    k = {r["nomi"]: r for r in t["kontragentlar"](None, None, None)["kontragentlar"]}
    assert "Havoxon" not in k and "Ishxona (Saidahmad aka)" not in k
    j = k["Jahongir"]
    assert j["summa"] == "18 690 200 so'm" and j["tolangan"] == "11 270 200 so'm" and j["balans"] == "-7 420 000 so'm"
    allk = {r["nomi"]: r for r in t["kontragentlar"](None, None, None, True)["kontragentlar"]}
    assert allk["Havoxon"]["balans"] == "0 so'm" and allk["Ishxona (Saidahmad aka)"]["balans"] == "0 so'm"
    d = t["kontragentlar"]("jahongir", None, None)["kontragentlar"][0]
    assert d["tolangan"] == "11 270 200 so'm" and len(d["kassadan_tolovlar"]) == 5 and d["balans"] == "-7 420 000 so'm"
