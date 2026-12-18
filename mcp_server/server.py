"""Bident art — Claude uchun FAQAT O'QIYDIGAN MCP server (Streamable HTTP).

Manzil: https://<domen>/mcp/<MCP_KALIT>   (kalit faqat serverdagi /opt/bident_mcp/.env da)
Ma'lumot: Cliniccards'dan ko'chirilgan lokal fayl (mcp_server/mirror.py yozadi), bu server uni
faqat o'qiydi — fayl `mode=ro` bilan ochiladi, `PRAGMA query_only=ON`, authorizer faqat SELECT/READ ga
ruxsat beradi, xizmat esa faylga yozish huquqi yo'q alohida foydalanuvchida ishlaydi.
"""
from __future__ import annotations

import os
import re
import sqlite3
import time
from datetime import date, timedelta
from pathlib import Path

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings

DB = Path(os.environ.get("MCP_BAZA", "/var/lib/bident_mcp/mirror.db"))
MAX_ROWS = 500
SQL_TIMEOUT = 5.0

VISIT_STATUS = {"PLANNED": "rejalashtirilgan", "CONFIRMED": "tasdiqlangan", "CAME": "keldi", "ARRIVED": "keldi",
                "DONE": "bajarildi", "COMPLETED": "bajarildi", "DID_NOT_COME": "kelmadi", "CANCELLED": "bekor qilingan",
                "MOVED": "ko'chirilgan"}
ITEM_STATUS = {"NEW": "rejada", "DONE": "bajarilgan", "INVOICED": "bajarilgan (akt)"}


# --- yordamchilar ----------------------------------------------------------
def som(v) -> str:
    """1250000 → '1 250 000 so'm'."""
    v = round(float(v or 0))
    return f"{'-' if v < 0 else ''}{abs(v):,}".replace(",", " ") + " so'm"


def dmy(s: str | None) -> str:
    s = str(s or "")
    return f"{s[8:10]}.{s[5:7]}.{s[:4]}{s[10:16]}" if len(s) >= 10 and s[4] == "-" else s


_ALLOWED = {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION}
if hasattr(sqlite3, "SQLITE_RECURSIVE"):
    _ALLOWED.add(sqlite3.SQLITE_RECURSIVE)


def _authorizer(action, *_):
    return sqlite3.SQLITE_OK if action in _ALLOWED else sqlite3.SQLITE_DENY


def connect() -> sqlite3.Connection:
    """Faqat o'qish uchun ulanish: yozish SQLite darajasida ham, fayl huquqi darajasida ham yopiq."""
    if not DB.exists():
        raise RuntimeError("Ma'lumot fayli hali tayyor emas (birinchi yangilash ketmoqda). Bir necha daqiqadan keyin urinib ko'ring.")
    conn = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=5, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = ON")
    conn.set_authorizer(_authorizer)
    deadline = time.monotonic() + SQL_TIMEOUT
    conn.set_progress_handler(lambda: 1 if time.monotonic() > deadline else 0, 10_000)
    return conn


def q(sql: str, args: tuple = ()) -> list[dict]:
    conn = connect()
    try:
        return [dict(r) for r in conn.execute(sql, args).fetchall()]
    finally:
        conn.close()


def one(sql: str, args: tuple = ()) -> dict | None:
    rows = q(sql, args)
    return rows[0] if rows else None


def synced() -> str:
    r = one("SELECT value FROM meta WHERE key='synced_at'")
    return dmy(r["value"]) if r else "noma'lum"


def _day(s: str | None, default: date) -> date:
    if not s:
        return default
    try:
        return date.fromisoformat(s)
    except ValueError:
        raise ValueError(f"Sana noto'g'ri: {s!r} (YYYY-MM-DD kerak)")


def _period(dan, gacha, default_days=0) -> tuple[str, str]:
    a = _day(dan, date.today() - timedelta(days=default_days))
    b = _day(gacha, a if not default_days else date.today())
    if b < a:
        a, b = b, a
    return a.isoformat(), b.isoformat()


def _digits(s: str) -> str:
    return re.sub(r"\D", "", s or "")


def find_doctor(s: str | None) -> list[str] | None:
    """Shifokor id si yoki ismining bir qismi → mos id lar."""
    if not s:
        return None
    rows = q("SELECT id, full_name FROM staff")
    ids = [r["id"] for r in rows if r["id"] == s.strip()] or \
          [r["id"] for r in rows if all(w in r["full_name"].lower() for w in s.lower().split())]
    if not ids:
        raise ValueError(f"Shifokor topilmadi: {s!r}. Ro'yxat: klinika_royxatlari")
    return ids


def patient_brief(p: dict) -> dict:
    debt = p.get("debt") or 0
    return {"id": p["id"], "karta": p["card"], "fish": p["full_name"], "telefon": p["phone"] or None,
            "tugilgan": p["birthday"] or None, "oxirgi_qabul": dmy(p["last_visit"]) or None,
            "keyingi_qabul": dmy(p["next_visit"]) or None,
            "qarz": som(debt) if debt > 0 else None, "avans": som(-debt) if debt < 0 else None}


# --- server ------------------------------------------------------------------
def build(key: str, hosts: list[str], origins: list[str] | None = None) -> FastMCP:
    mcp = FastMCP(
        "Bident art",
        instructions=("Bident art stomatologiya klinikasi ma'lumotlari (Cliniccards'dan ko'chirilgan, faqat o'qish). "
                      "Javoblarni o'zbek tilida bering, summalarni so'mda, minglik bo'shliq bilan (1 250 000 so'm). "
                      "Avval tayyor toollardan foydalaning (bemor_qidirish, bemor_kartasi, qabullar, bajarilgan_ishlar, "
                      "moliya_hisoboti, narxlar, klinika_royxatlari); ular yetmasa — baza_sxemasi, keyin sql_sorov. "
                      "Bemorlarning shaxsiy ma'lumotlarini faqat so'ralganda ko'rsating. Ma'lumot har soatda yangilanadi."),
        host="127.0.0.1", port=int(os.environ.get("MCP_PORT", "8096")),
        streamable_http_path=f"/mcp/{key}", stateless_http=True, json_response=True,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=True,
                                                     allowed_hosts=hosts, allowed_origins=origins or []),
    )

    @mcp.tool()
    def bemor_qidirish(qidiruv: str) -> dict:
        """Bemorni ism-familiya (yoki uning bir qismi), telefon raqami (kamida 4 raqam, istalgan formatda), karta raqami yoki ID bo'yicha qidiradi.
        Qaytaradi: id, karta, F.I.Sh., telefon, tug'ilgan sana, oxirgi va keyingi qabul, qarz yoki avans. Ko'pi bilan 50 ta.
        Qachon: savolda bemor nomi yoki telefoni bo'lsa — avval shu bilan topib, keyin batafsil uchun bemor_kartasi ni id bilan chaqiring."""
        s = (qidiruv or "").strip()
        if not s or (len(s) < 2 and not s.isdigit()):
            raise ValueError("Kamida 2 belgi kiriting")
        rows = q("SELECT * FROM patients WHERE id=? OR lower(card)=lower(?)", (s, s))
        d = _digits(s)
        if not rows and len(d) >= 4 and len(d) >= len(s.replace(" ", "").replace("+", "").replace("-", "")) - 2:
            rows = [r for r in q("SELECT * FROM patients") if d in _digits(r["phone"]) + " " + _digits(r["phone2"])]
        if not rows:
            words = s.lower().split()
            rows = [r for r in q("SELECT * FROM patients ORDER BY full_name")
                    if all(w in (r["full_name"] or "").lower() for w in words)]
        return {"topildi": len(rows), "bemorlar": [patient_brief(r) for r in rows[:50]],
                "malumot_holati": synced()}

    @mcp.tool()
    def bemor_kartasi(bemor: str) -> dict:
        """Bitta bemorning to'liq kartasi: shaxsiy ma'lumotlar; balans (qilingan ish, to'langan, qarz yoki avans);
        bajarilgan ishlar (xizmat, tish, shifokor, narx, to'langan qismi); davolash rejasi (hali bajarilmagan ishlar);
        to'lovlar (sana, kassa, kim qabul qildi); qabullar (o'tgan va kelgusi, holati bilan).
        Qachon: aniq bir bemor haqida savol — "qancha qarzi bor", "nima davolangan", "qachon keladi", "qancha to'lagan".
        bemor — id (bemor_qidirish natijasidan), karta raqami yoki F.I.Sh. (bitta bemorga mos kelsa)."""
        s = (bemor or "").strip()
        p = one("SELECT * FROM patients WHERE id=? OR lower(card)=lower(?)", (s, s))
        if not p:
            words = s.lower().split()
            found = [r for r in q("SELECT * FROM patients") if words and all(w in (r["full_name"] or "").lower() for w in words)]
            if len(found) != 1:
                return {"xato": f"{len(found)} ta bemor mos keldi — aniqroq yozing yoki id bering",
                        "bemorlar": [patient_brief(r) for r in found[:20]]}
            p = found[0]
        pid = p["id"]
        items = q("SELECT * FROM plan_items WHERE patient_id=? ORDER BY coalesce(nullif(marked_done_date,''), date_created)", (pid,))
        done = [i for i in items if i["status"] in ("DONE", "INVOICED")]
        plan = [i for i in items if i["status"] not in ("DONE", "INVOICED")]
        pays = q("SELECT * FROM payments WHERE patient_id=? ORDER BY date", (pid,))
        visits = q("SELECT * FROM visits WHERE patient_id=? ORDER BY start", (pid,))
        today = date.today().isoformat()
        statuses = {r["id"]: r["name"] for r in q("SELECT * FROM patient_statuses")}
        import json
        debt = p["debt"] or 0

        def item(i):
            return {"sana": dmy(i["marked_done_date"] or i["date_created"])[:10], "xizmat": i["name"],
                    "tish": i["tooth"] or i["zone"] or None, "soni": i["amount"], "shifokor": i["done_by"] or None,
                    "narx": som(i["price_with_discount"]), "tolangan": som(i["paid"]),
                    "holat": ITEM_STATUS.get(i["status"], i["status"])}
        return {
            "shaxsiy": {"id": pid, "karta": p["card"], "fish": p["full_name"], "telefon": p["phone"], "telefon2": p["phone2"] or None,
                        "tugilgan": p["birthday"] or None, "jinsi": p["gender"] or None, "manzil": p["address"] or None,
                        "muhim_izoh": p["important_note"] or None, "izoh": p["note"] or None, "qayerdan": p["source"] or None,
                        "chegirma_foiz": p["discount"] or None, "kurator": p["curator"] or None,
                        "statuslar": [statuses.get(str(x), str(x)) for x in json.loads(p["statuses"] or "[]")],
                        "royxatga_olingan": dmy(p["date_created"])},
            "balans": {"qilingan_ish": som(p["balance_issued"]), "tolangan": som(p["balance_paid"]),
                       "qarz": som(debt) if debt > 0 else "yo'q", "avans": som(-debt) if debt < 0 else "yo'q"},
            "bajarilgan_ishlar": {"soni": len(done), "jami": som(sum(i["price_with_discount"] for i in done)),
                                  "royxat": [item(i) for i in done]},
            "davolash_rejasi": {"soni": len(plan), "jami": som(sum(i["price_with_discount"] for i in plan)),
                                "royxat": [item(i) for i in plan]},
            "tolovlar": {"soni": len(pays), "jami": som(sum(x["amount"] for x in pays)),
                         "royxat": [{"sana": dmy(x["date"]), "summa": som(x["amount"]), "kassa": x["cash_desk"] or None,
                                     "qabul_qildi": x["created_by"] or None, "izoh": x["note"] or None} for x in pays]},
            "qabullar": {
                "otgan": [{"vaqt": dmy(v["start"]), "shifokor": v["doctor"], "holat": VISIT_STATUS.get(v["status"], v["status"]),
                           "izoh": v["note"] or None} for v in visits if v["start"][:10] < today],
                "kelgusi": [{"vaqt": dmy(v["start"]), "shifokor": v["doctor"], "kabinet": v["cabinet"],
                             "holat": VISIT_STATUS.get(v["status"], v["status"]), "izoh": v["note"] or None}
                            for v in visits if v["start"][:10] >= today]},
            "malumot_holati": synced(),
        }

    @mcp.tool()
    def qabullar(dan: str | None = None, gacha: str | None = None, shifokor: str | None = None,
                 holat: str | None = None, bekorlarni_qoshish: bool = False) -> dict:
        """Sana oralig'idagi qabullar (jadval yozuvlari): vaqt, bemor, telefon, shifokor, kabinet, holat, izoh, xizmatlar.
        Natijada umumiy son va holat/shifokor kesimidagi jamlanma ham bor (ro'yxat 500 tadan oshsa ham jamlanma to'liq).
        Qachon: "ertaga kim keladi", "bugun Dr. X nechta bemor qabul qildi", "dekabrda nechta bemor kelmadi".
        dan/gacha — YYYY-MM-DD (standart: bugun; gacha berilmasa = dan). shifokor — id yoki ismning bir qismi.
        holat — PLANNED, DID_NOT_COME, CANCELLED, MOVED va h.k. bekorlarni_qoshish=true — bekor qilingan va ko'chirilganlar ham."""
        a = _day(dan, date.today()).isoformat()
        b = _day(gacha, date.fromisoformat(a)).isoformat()
        sql = ("SELECT v.*, p.full_name, p.phone FROM visits v LEFT JOIN patients p ON p.id=v.patient_id "
               "WHERE substr(v.start,1,10) BETWEEN ? AND ?")
        args: list = [a, b]
        docs = find_doctor(shifokor)
        if docs:
            sql += f" AND v.doctor_id IN ({','.join('?' * len(docs))})"
            args += docs
        if holat:
            sql += " AND upper(v.status)=upper(?)"
            args.append(holat.strip())
        elif not bekorlarni_qoshish:
            sql += " AND v.status NOT IN ('CANCELLED','MOVED')"
        rows = q(sql + " ORDER BY v.start", tuple(args))
        by_status, by_doc = {}, {}
        for r in rows:
            k = VISIT_STATUS.get(r["status"], r["status"])
            by_status[k] = by_status.get(k, 0) + 1
            by_doc[r["doctor"] or "—"] = by_doc.get(r["doctor"] or "—", 0) + 1
        return {"davr": f"{dmy(a)} – {dmy(b)}", "jami": len(rows), "holat_boyicha": by_status, "shifokor_boyicha": by_doc,
                "royxat": [{"vaqt": dmy(r["start"]), "tugash": r["end"][11:16], "bemor": r["full_name"], "bemor_id": r["patient_id"],
                            "telefon": r["phone"], "shifokor": r["doctor"], "kabinet": r["cabinet"],
                            "holat": VISIT_STATUS.get(r["status"], r["status"]), "izoh": r["note"] or None,
                            "xizmatlar": r["services"] or None} for r in rows[:MAX_ROWS]],
                "kesildi": len(rows) > MAX_ROWS, "malumot_holati": synced()}

    @mcp.tool()
    def bajarilgan_ishlar(dan: str, gacha: str | None = None, shifokor: str | None = None) -> dict:
        """Sana oralig'ida bajarilgan ishlar (bajarilgan deb belgilangan sana bo'yicha): sana, bemor, xizmat, tish, shifokor,
        narx (chegirma bilan), shundan to'langan. Jami summa, to'langan/to'lanmagan qismi va shifokorlar kesimi.
        Qachon: "noyabrda qancha ish qilindi", "Dr. X bu hafta nima qildi", "eng ko'p qilingan xizmat".
        dan/gacha — YYYY-MM-DD; shifokor — id yoki ismning bir qismi."""
        a = _day(dan, date.today()).isoformat()
        b = _day(gacha, date.fromisoformat(a)).isoformat()
        sql = ("SELECT i.*, p.full_name FROM plan_items i LEFT JOIN patients p ON p.id=i.patient_id "
               "WHERE i.status IN ('DONE','INVOICED') AND substr(i.marked_done_date,1,10) BETWEEN ? AND ?")
        args: list = [a, b]
        docs = find_doctor(shifokor)
        if docs:
            sql += f" AND i.done_by_doctor_id IN ({','.join('?' * len(docs))})"
            args += docs
        rows = q(sql + " ORDER BY i.marked_done_date", tuple(args))
        total = sum(r["price_with_discount"] for r in rows)
        paid = sum(min(r["paid"], r["price_with_discount"]) for r in rows)
        by_doc: dict = {}
        for r in rows:
            d = by_doc.setdefault(r["done_by"] or "belgilanmagan", [0, 0.0])
            d[0] += 1
            d[1] += r["price_with_discount"]
        return {"davr": f"{dmy(a)} – {dmy(b)}", "soni": len(rows), "jami": som(total), "tolangan": som(paid),
                "tolanmagan": som(total - paid),
                "shifokor_boyicha": [{"shifokor": k, "soni": v[0], "summa": som(v[1])}
                                     for k, v in sorted(by_doc.items(), key=lambda x: -x[1][1])],
                "royxat": [{"sana": dmy(r["marked_done_date"])[:10], "bemor": r["full_name"], "bemor_id": r["patient_id"],
                            "xizmat": r["name"], "tish": r["tooth"] or r["zone"] or None, "soni": r["amount"],
                            "shifokor": r["done_by"], "narx": som(r["price_with_discount"]), "tolangan": som(r["paid"])}
                           for r in rows[:MAX_ROWS]],
                "kesildi": len(rows) > MAX_ROWS, "malumot_holati": synced()}

    @mcp.tool()
    def moliya_hisoboti(dan: str, gacha: str, shifokor_kesimi: bool = False) -> dict:
        """Davr bo'yicha moliyaviy hisobot (so'mda):
        - tushum: kassaga tushgan pul, to'lovlar soni; kassa bo'yicha va kim qabul qilgani bo'yicha;
        - bajarilgan ish: davrda bajarilgan ishlar summasi, shundan to'langani va to'lanmagani;
        - qarzlar: HOZIRGI holatda bemorlarning umumiy qarzi, avanslari va eng katta 20 qarzdor (davrga bog'liq emas);
        - shifokor_kesimi=true bo'lsa: har shifokor bo'yicha bajargan ishi va bemorlari soni.
        Qachon: "noyabrda qancha tushum bo'ldi", "kim qancha ishladi", "qarzlar qancha".
        Tushum — pul kelgan sana bo'yicha; bajarilgan ish — ish sanasi bo'yicha (ular har xil bo'lishi tabiiy)."""
        a, b = _period(dan, gacha)
        pays = q("SELECT * FROM payments WHERE substr(date,1,10) BETWEEN ? AND ?", (a, b))
        by_desk, by_who = {}, {}
        for x in pays:
            for d, k in ((by_desk, x["cash_desk"] or "—"), (by_who, x["created_by"] or "—")):
                v = d.setdefault(k, [0, 0.0])
                v[0] += 1
                v[1] += x["amount"]
        fmt = lambda d: [{"nomi": k, "soni": v[0], "summa": som(v[1])} for k, v in sorted(d.items(), key=lambda x: -x[1][1])]  # noqa: E731
        done = q("SELECT * FROM plan_items WHERE status IN ('DONE','INVOICED') AND substr(marked_done_date,1,10) BETWEEN ? AND ?", (a, b))
        dsum = sum(i["price_with_discount"] for i in done)
        dpaid = sum(min(i["paid"], i["price_with_discount"]) for i in done)
        debts = q("SELECT id, full_name, phone, debt FROM patients WHERE debt > 0 ORDER BY debt DESC")
        adv = one("SELECT COUNT(*) AS n, -COALESCE(SUM(debt),0) AS s FROM patients WHERE debt < 0")
        out = {
            "davr": f"{dmy(a)} – {dmy(b)}",
            "tushum": {"jami": som(sum(x["amount"] for x in pays)), "tolovlar_soni": len(pays),
                       "kassa_boyicha": fmt(by_desk), "kim_qabul_qildi": fmt(by_who)},
            "bajarilgan_ish": {"soni": len(done), "jami": som(dsum), "tolangan": som(dpaid), "tolanmagan": som(dsum - dpaid)},
            "qarzlar_hozir": {"qarzdorlar_soni": len(debts), "umumiy_qarz": som(sum(d["debt"] for d in debts)),
                              "avansli_bemorlar": adv["n"], "umumiy_avans": som(adv["s"]),
                              "eng_katta_20": [{"bemor": d["full_name"], "id": d["id"], "telefon": d["phone"], "qarz": som(d["debt"])}
                                               for d in debts[:20]]},
            "malumot_holati": synced(),
        }
        if shifokor_kesimi:
            per: dict = {}
            for i in done:
                v = per.setdefault(i["done_by"] or "belgilanmagan", {"ishlar": 0, "summa": 0.0, "tolangan": 0.0, "bemorlar": set()})
                v["ishlar"] += 1
                v["summa"] += i["price_with_discount"]
                v["tolangan"] += min(i["paid"], i["price_with_discount"])
                v["bemorlar"].add(i["patient_id"])
            out["shifokor_kesimi"] = [{"shifokor": k, "ishlar": v["ishlar"], "bemorlar": len(v["bemorlar"]),
                                       "bajargan_ishi": som(v["summa"]), "tolangan": som(v["tolangan"]),
                                       "tolanmagan": som(v["summa"] - v["tolangan"])}
                                      for k, v in sorted(per.items(), key=lambda x: -x[1]["summa"])]
        return out

    @mcp.tool()
    def narxlar(qidiruv: str | None = None) -> dict:
        """Klinikaning xizmatlar narx ro'yxati (guruh, xizmat, kod, narx). qidiruv — xizmat yoki guruh nomining bir qismi;
        bo'sh bo'lsa — butun ro'yxat. Qachon: "implant qancha turadi", "narxlar ro'yxati"."""
        rows = q("SELECT * FROM prices ORDER BY group_name, name")
        if qidiruv:
            words = qidiruv.lower().split()
            rows = [r for r in rows if all(w in f"{r['name']} {r['group_name']} {r['code']}".lower() for w in words)]
        groups: dict = {}
        for r in rows[:MAX_ROWS]:
            groups.setdefault(r["group_name"] or "—", []).append(
                {"xizmat": r["name"], "kod": r["code"] or None, "narx": som(r["price"])})
        return {"soni": len(rows), "guruhlar": groups, "kesildi": len(rows) > MAX_ROWS}

    @mcp.tool()
    def klinika_royxatlari() -> dict:
        """Klinikaning ma'lumotnomasi: xodimlar (shifokorlar, assistentlar, adminlar — roli bilan), kabinetlar, kassalar,
        bemor statuslari. Qachon: shifokor nomini aniqlashtirish kerak bo'lsa yoki "qanday shifokorlar bor" savolida.
        Boshqa toollardagi shifokor filtriga shu yerdagi nom yoki id ni berish mumkin."""
        return {"xodimlar": [{"id": r["id"], "ism": r["full_name"], "roli": r["role"]} for r in q("SELECT * FROM staff ORDER BY full_name")],
                "kabinetlar": [r["name"] for r in q("SELECT * FROM cabinets ORDER BY name")],
                "kassalar": [{"nomi": r["name"], "turi": r["type"], "valyuta": r["currency"], "holati": r["status"]}
                             for r in q("SELECT * FROM cash_desks ORDER BY name")],
                "bemor_statuslari": [r["name"] for r in q("SELECT * FROM patient_statuses ORDER BY name")],
                "malumot_holati": synced()}

    @mcp.tool()
    def baza_sxemasi(jadval: str | None = None) -> dict:
        """Bazadagi jadvallar va ustunlar (faqat o'qish). Argumentsiz — barcha jadvallar, ustunlari va bog'lanishlar bo'yicha qo'llanma.
        jadval berilsa — shu jadval ustunlari turlari bilan.
        Qachon: tayyor toollar javob bera olmaydigan savol uchun sql_sorov yozishdan OLDIN."""
        tables = [r["name"] for r in q("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
        if jadval:
            if jadval not in tables:
                raise ValueError(f"Jadval yo'q: {jadval}. Bor: {', '.join(tables)}")
            sql = one("SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (jadval,))["sql"]
            return {"jadval": jadval, "tuzilishi": sql,
                    "qatorlar": one(f'SELECT COUNT(*) AS n FROM "{jadval}"')["n"]}
        cols = {}
        for t in tables:
            sql = one("SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (t,))["sql"]
            inner = sql[sql.index("(") + 1:sql.rindex(")")]
            cols[t] = [re.sub(r"--.*", "", c).strip().split()[0] for c in inner.split(",") if c.strip() and not c.strip().startswith("--")]
        return {"jadvallar": cols, "qollanma": (
            "SQLite. Bog'lanishlar: visits.patient_id, plan_items.patient_id, payments.patient_id → patients.id; "
            "visits.doctor_id, plan_items.done_by_doctor_id → staff.id. Sanalar matn: 'YYYY-MM-DD HH:MM:SS' — "
            "kun bo'yicha: substr(date,1,10) BETWEEN '2026-12-01' AND '2026-12-31'. Bajarilgan ish: plan_items.status IN "
            "('DONE','INVOICED'), sanasi marked_done_date; summa — price_with_discount, to'langani — paid. "
            "patients.debt > 0 — qarz, < 0 — avans. Summalar so'mda. Qabul holati: visits.status (PLANNED, DID_NOT_COME, "
            "CANCELLED, MOVED ...)."), "malumot_holati": synced()}

    @mcp.tool()
    def sql_sorov(sql: str) -> dict:
        """Bazada bitta SELECT (yoki WITH ... SELECT) so'rovini bajaradi. Faqat o'qish: yozish, o'zgartirish, o'chirish imkonsiz
        (fayl faqat o'qish rejimida ochilgan, faqat SELECT ga ruxsat). Chegaralar: 5 soniya, ko'pi bilan 500 qator, bitta buyruq.
        Qachon: tayyor toollar yetmaydigan murakkab hisob-kitob uchun. Avval baza_sxemasi bilan jadvallarni ko'ring.
        Agregat (sum, count, group by) ishlating — qatorlarni ko'p qaytarmang. Summalar so'mda."""
        s = (sql or "").strip().rstrip(";").strip()
        if not re.match(r"(?is)^\s*(select|with)\b", s):
            raise ValueError("Faqat SELECT (yoki WITH ... SELECT) so'rovi mumkin")
        if ";" in s:
            raise ValueError("Faqat bitta so'rov mumkin")
        conn = connect()
        try:
            cur = conn.execute(s)
            cols = [d[0] for d in cur.description or []]
            rows = cur.fetchmany(MAX_ROWS + 1)
        except sqlite3.DatabaseError as e:
            msg = str(e)
            if "interrupted" in msg:
                msg = f"So'rov {SQL_TIMEOUT:g} soniyadan uzoq davom etdi — soddaroq yozing"
            elif "not authorized" in msg or "readonly" in msg or "query_only" in msg:
                msg = "Ruxsat yo'q: faqat o'qish (SELECT) mumkin"
            raise ValueError(msg) from None
        finally:
            conn.close()
        return {"ustunlar": cols, "qatorlar": [list(r) for r in rows[:MAX_ROWS]], "soni": min(len(rows), MAX_ROWS),
                "kesildi": len(rows) > MAX_ROWS}

    return mcp


def main() -> None:
    key = os.environ.get("MCP_KALIT", "").strip()
    if len(key) < 32:
        raise SystemExit("MCP_KALIT yo'q yoki juda qisqa (kamida 32 belgi) — /opt/bident_mcp/.env")
    hosts = [h.strip() for h in os.environ.get("MCP_DOMEN", "").split(",") if h.strip()]
    origins = [f"https://{h}" for h in hosts] + ["https://claude.ai", "https://claude.com"]
    hosts += ["127.0.0.1:*", "localhost:*"]
    build(key, hosts, origins).run(transport="streamable-http")


if __name__ == "__main__":
    main()
