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


try:                                   # repo ichida — paket; serverda (/opt/bident_mcp/app) — yonma-yon fayl
    from mcp_server import oylik
except ImportError:                    # pragma: no cover
    import oylik

norm, same_person = oylik.norm, oylik.same_person
ICHKI_URL = os.environ.get("MCP_ICHKI_URL", "http://127.0.0.1:8095").rstrip("/")


def ichki(method: str, path: str, **kw) -> dict:
    """Asosiy dasturning ichki API siga murojaat (faqat ro'yxatdagi amallar; kalit .env da)."""
    import httpx
    key = os.environ.get("ICHKI_KALIT", "").strip()
    if len(key) < 32:
        raise RuntimeError("ICHKI_KALIT sozlanmagan — serverda deploy/mcp-install.sh ni qayta ishga tushiring.")
    try:
        r = httpx.request(method, ICHKI_URL + path, headers={"x-ichki-kalit": key}, timeout=60, **kw)
    except httpx.HTTPError as e:
        raise RuntimeError(f"Bident art dasturiga ulanib bo'lmadi: {e}") from e
    if r.status_code >= 400:
        raise RuntimeError(f"Bident art dasturi xato qaytardi (HTTP {r.status_code}).")
    data = r.json()
    if isinstance(data, dict) and data.get("xato"):
        raise ValueError(data["xato"])
    return data


SALARY_WORDS = ("oylik", "maosh", "зарплат", "заработ", "salary")


def is_counterparty(r: dict) -> bool:
    """Kontragentmi (dasturdagi «Moliya» bo'limi qoidasi): oylik, xodimga berilgan pul va «Ishxona» — yo'q."""
    cat, sub = norm(r.get("category")), norm(r.get("subcategory"))
    if cat == norm("ishxona") or r.get("member_id") or r.get("member"):
        return False
    return not any(w in f"{cat} {sub}" or w in f"{r.get('category') or ''} {r.get('subcategory') or ''}".lower()
                   for w in SALARY_WORDS)


def people() -> dict[str, str]:
    """Xodimlar va kuratorlar: {id: ism} (ishdan ketgan, lekin kurator bo'lib qolganlar ham)."""
    out = {r["curator_id"]: r["curator"] for r in q("SELECT DISTINCT curator_id, curator FROM patients WHERE curator_id IS NOT NULL")}
    out.update({r["id"]: r["full_name"] for r in q("SELECT id, full_name FROM staff")})
    return out


def find_doctor(s: str | None) -> list[str] | None:
    """Shifokor id si yoki ismining bir qismi (lotin yoki kirill) → mos id lar."""
    if not s:
        return None
    rows = people()
    words = norm(s).split()
    ids = [i for i in rows if i == s.strip()] or [i for i, n in rows.items() if all(w in norm(n) for w in words)]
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
                      "moliya_hisoboti, xarajatlar, kontragentlar, kassa_harakati, ombor, shifokor_oyligi, bot_xabarlari, sklad_holati, xodimlar, "
                      "narxlar, klinika_royxatlari); ular yetmasa — baza_sxemasi, keyin sql_sorov (Cliniccards nusxasi) yoki "
                      "dastur_sxemasi, keyin dastur_sorov (hisobot dasturining o'z bazasi: sklad, hamshiralar, bot, maoshlar). "
                      "Shifokor oyligi: to'lov «Платёж принял» (to'lovni qabul qilgan shifokor) hisobiga; bu bo'sh bo'lsa — o'sha "
                      "kuni bemorni qabul qilgan shifokor, keyin kurator (shifokor_oyligi tooli). 27.12.2026 dan aktga bog'langan "
                      "to'lov: yangi (shu sanadan keyin ochilgan) akt — akt ochilgan shifokorga, eski akt — bemor kuratoriga. "
                      "Faqat uchta yozish amali bor: kunlik_tushumni_tasdiqlash, qabul_holatini_belgilash va mahsulot_rasmini_qoyish — ularni faqat "
                      "foydalanuvchi aniq so'raganda chaqiring; har yozuv jurnalga tushadi va dasturda bekor qilinadi. "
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
        to'lovlar (sana, kassa, kim qabul qildi); qabullar (o'tgan va kelgusi, holati bilan); davolash rejalari;
        davolash tarixi (bosqichlar, shifokor izohlari — oxirgi 30 ta); depozitlar; eslatmalar.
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
        staff_names = people()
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
            "davolash_rejalari": [{"nomi": r["name"], "sana": dmy(r["date_created"])[:10], "jami": som(r["total_with_discount"]),
                                   "bajarilgani": som(r["total_done_with_discount"]),
                                   "shifokor": staff_names.get(r["doctor_id"]) or r["doctor_id"]}
                                  for r in q("SELECT * FROM plans WHERE patient_id=? ORDER BY date_created", (pid,))],
            "davolash_tarixi": [{"sana": dmy(st["date"]), "bosqich": st["name"], "matn": st["text"] or None,
                                 "yozdi": st["created_by"] or None,
                                 "izohlar": [{"sana": dmy(c["date"]), "matn": c["text"], "yozdi": c["created_by"]}
                                             for c in q("SELECT * FROM stage_comments WHERE stage_id=? ORDER BY date", (st["id"],))
                                             if c["text"]]}
                                for st in q("SELECT * FROM stages WHERE patient_id=? ORDER BY date DESC LIMIT 30", (pid,))],
            "depozitlar": [{"sana": dmy(d["date"]), "summa": som(d["amount"]), "qaytarish": bool(d["is_return"]),
                            "izoh": d["comment"] or None}
                           for d in q("SELECT * FROM deposits WHERE patient_id=? ORDER BY date", (pid,))] or None,
            "eslatmalar": [{"sana": dmy(r["date"]), "matn": r["note"], "holat": r["status"], "kim": r["creator"]}
                           for r in q("SELECT * FROM reminders WHERE patient_id=? ORDER BY date DESC LIMIT 20", (pid,))] or None,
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
                "royxat": [{"id": r["id"], "vaqt": dmy(r["start"]), "tugash": r["end"][11:16], "bemor": r["full_name"], "bemor_id": r["patient_id"],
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
        - xarajatlar: davrdagi klinika xarajatlari jami (batafsil — xarajatlar tooli);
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
        spent = q("SELECT amount, paid FROM spendings WHERE date BETWEEN ? AND ?", (a, b))
        adv = one("SELECT COUNT(*) AS n, -COALESCE(SUM(debt),0) AS s FROM patients WHERE debt < 0")
        out = {
            "davr": f"{dmy(a)} – {dmy(b)}",
            "tushum": {"jami": som(sum(x["amount"] for x in pays)), "tolovlar_soni": len(pays),
                       "kassa_boyicha": fmt(by_desk), "kim_qabul_qildi": fmt(by_who)},
            "bajarilgan_ish": {"soni": len(done), "jami": som(dsum), "tolangan": som(dpaid), "tolanmagan": som(dsum - dpaid)},
            "xarajatlar": {"jami": som(sum(r["amount"] for r in spent)), "tolangan": som(sum(r["paid"] for r in spent)),
                           "schyotlar_soni": len(spent), "batafsil": "xarajatlar tooli"},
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
        bemor statuslari, kuratorlar (nechta bemori bilan), filiallar, sug'urta kompaniyalari. Qachon: shifokor nomini aniqlashtirish kerak bo'lsa yoki "qanday shifokorlar bor" savolida.
        Boshqa toollardagi shifokor filtriga shu yerdagi nom yoki id ni berish mumkin."""
        return {"xodimlar": [{"id": r["id"], "ism": r["full_name"], "roli": r["role"]} for r in q("SELECT * FROM staff ORDER BY full_name")],
                "kabinetlar": [r["name"] for r in q("SELECT * FROM cabinets ORDER BY name")],
                "kassalar": [{"nomi": r["name"], "turi": r["type"], "valyuta": r["currency"], "holati": r["status"]}
                             for r in q("SELECT * FROM cash_desks ORDER BY name")],
                "bemor_statuslari": [r["name"] for r in q("SELECT * FROM patient_statuses ORDER BY order_index, name")],
                "kuratorlar": [{"id": r["curator_id"], "ism": r["curator"], "bemorlar": r["n"]} for r in q(
                    "SELECT curator_id, curator, COUNT(*) AS n FROM patients WHERE curator_id IS NOT NULL "
                    "GROUP BY curator_id ORDER BY n DESC")],
                "filiallar": [r["name"] for r in q("SELECT * FROM subclinics ORDER BY name")] or None,
                "sugurta_kompaniyalari": [r["name"] for r in q("SELECT * FROM insurance_companies ORDER BY name")] or None,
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
            inner = re.sub(r"--[^\n]*", "", sql[sql.index("(") + 1:sql.rindex(")")])
            cols[t] = [c.split()[0] for c in inner.split(",") if c.strip()]
        return {"jadvallar": cols, "qollanma": (
            "SQLite. Bog'lanishlar: visits.patient_id, plan_items.patient_id, payments.patient_id → patients.id; "
            "visits.doctor_id, plan_items.done_by_doctor_id → staff.id. Sanalar matn: 'YYYY-MM-DD HH:MM:SS' — "
            "kun bo'yicha: substr(date,1,10) BETWEEN '2026-12-01' AND '2026-12-31'. Bajarilgan ish: plan_items.status IN "
            "('DONE','INVOICED'), sanasi marked_done_date; summa — price_with_discount, to'langani — paid. "
            "patients.debt > 0 — qarz, < 0 — avans. Summalar so'mda. Qabul holati: visits.status (PLANNED, DID_NOT_COME, "
            "CANCELLED, MOVED ...). patients.curator_id — kurator (shifokor daromadi shu bo'yicha). "
            "Xarajatlar: spendings (date — 'YYYY-MM-DD', amount — summa, paid — to'langan, supplier — kontragent, "
            "member — xodim, category/subcategory — toifa), to'lov kassalari — spending_payments.spending_id → spendings.id. "
            "Kassa harakati: cash_flow (type: PAYMENT kirim, SPENDING chiqim, MONEYBACK qaytarish; amount musbat). "
            "Ombor: stock_products, stock_invoices (sign +1 kirim, -1 chiqim, 0 ko'chirish), "
            "stock_invoice_items.invoice_id → stock_invoices.id, product_id → stock_products.id. "
            "Aktlar: invoices + invoice_items.invoice_id. Davolash rejalari: plans (patient_id), plan_items.plan_id. "
            "Davolash tarixi: stages + stage_comments.stage_id. Kontragentlar ro'yxati: suppliers. "
            "Shifokor foizlari: doctor_percents (yo'q bo'lsa meta.foiz_standart). Sozlamalar: settings (JSON)."),
            "api_xatolari": (one("SELECT value FROM meta WHERE key='xatolar'") or {}).get("value") or None,
            "malumot_holati": synced()}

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

    # --- moliya: xarajatlar, kontragentlar, kassa, ombor, shifokor hisobi ---------------------------
    def spend_rows(a: str, b: str) -> list[dict]:
        rows = q("SELECT * FROM spendings WHERE date BETWEEN ? AND ? ORDER BY date, id", (a, b))
        desks: dict = {}
        for r in q("SELECT spending_id, group_concat(DISTINCT cash_desk) AS d FROM spending_payments "
                   "WHERE spending_id IN (SELECT id FROM spendings WHERE date BETWEEN ? AND ?) GROUP BY spending_id", (a, b)):
            desks[r["spending_id"]] = r["d"]
        for r in rows:
            r["kassa"] = desks.get(r["id"])
            r["kimga"] = r["supplier"] or r["member"] or "—"
        return rows

    def spend_view(r: dict) -> dict:
        return {"sana": dmy(r["date"]), "toifa": r["category"] or None, "ichki_toifa": r["subcategory"] or None,
                "kontragent": r["supplier"] or None, "xodim": r["member"] or None, "summa": som(r["amount"]),
                "tolangan": som(r["paid"]), "holat": r["payment_status"] or None, "kassa": r["kassa"],
                "izoh": r["note"] or None, "kiritdi": r["created_by"] or None}

    def group(rows, key, val="amount", paid="paid") -> list[dict]:
        g: dict = {}
        for r in rows:
            k = key(r)
            v = g.setdefault(k, [0, 0.0, 0.0])
            v[0] += 1
            v[1] += r[val] or 0
            v[2] += (r[paid] or 0) if paid else 0
        out = []
        for k, v in sorted(g.items(), key=lambda x: -abs(x[1][1])):
            d = {"nomi": k, "soni": v[0], "summa": som(v[1])}
            if paid:
                d["tolangan"] = som(v[2])
            out.append(d)
        return out

    @mcp.tool()
    def xarajatlar(dan: str, gacha: str, toifa: str | None = None, kontragent: str | None = None) -> dict:
        """Klinika xarajatlari (Cliniccards «Расходы» schyotlari) sana oralig'ida: sana, toifa va ichki toifa,
        kontragent yoki xodim, summa, to'langani, to'lov holati, kassa, izoh.
        Jamlanma: umumiy summa, to'langan/to'lanmagan, toifalar bo'yicha va kimga bo'yicha.
        Qachon: "dekabrda qancha xarajat bo'ldi", "material uchun qancha ketdi", "oyliklarga qancha berildi".
        dan/gacha — YYYY-MM-DD; toifa — toifa/ichki toifa nomining bir qismi; kontragent — kontragent yoki xodim ismining bir qismi."""
        a, b = _period(dan, gacha)
        rows = spend_rows(a, b)
        if toifa:
            w = norm(toifa)
            rows = [r for r in rows if w in norm(f"{r['category']} {r['subcategory']}")]
        if kontragent:
            w = norm(kontragent)
            rows = [r for r in rows if w in norm(f"{r['supplier']} {r['member']}")]
        total, paid = sum(r["amount"] for r in rows), sum(r["paid"] for r in rows)
        return {"davr": f"{dmy(a)} – {dmy(b)}", "soni": len(rows), "jami": som(total), "tolangan": som(paid),
                "tolanmagan": som(total - paid),
                "toifa_boyicha": group(rows, lambda r: " → ".join(x for x in (r["category"], r["subcategory"]) if x) or "toifasiz"),
                "kimga_boyicha": group(rows, lambda r: r["kimga"])[:50],
                "royxat": [spend_view(r) for r in rows[:MAX_ROWS]], "kesildi": len(rows) > MAX_ROWS,
                "malumot_holati": synced()}

    @mcp.tool()
    def kontragentlar(qidiruv: str | None = None, dan: str | None = None, gacha: str | None = None,
                      hammasi: bool = False) -> dict:
        """Kontragentlar (yetkazib beruvchilar, laboratoriyalar, ustalar...) va ular bilan hisob-kitob — hisobot dasturining
        «Moliya» (kontragentlar) bo'limi bilan bir xil: shifokor oyligi, assistent oyligi, xodimga berilgan pul va «Ishxona»
        toifasi KIRMAYDI. hammasi=true — ular ham (barcha xarajat oluvchilar).
        To'langan — Cliniccards kabi kassadan shu kontragentga berilgan BARCHA pul (schyotga bog'lanmagani ham), qaytarishlar minus;
        balans = to'langan − schyotlar (Cliniccards «Баланс»: minus — biz qarzmiz).
        qidiruv bo'sh — hammasi ro'yxati: schyotlar soni, summasi, to'langani, qarz, balans, ombor nakladnoylari summasi, oxirgi sana.
        qidiruv berilsa (nomining bir qismi) — shu kontragentning to'liq tarixi: schyotlar, kassadan to'lovlar (sana, kassa, summa),
        ombor nakladnoylari, jami va qarz.
        dan/gacha (YYYY-MM-DD) berilmasa — butun ko'chirilgan davr.
        guruh — kontragent guruhi (Shifokor oyligi, Assistent oyligi, Ishxona, Laboratoriya, Material, Boshqa;
        dasturdagi «Kontragent guruhlari» sahifasida beriladi).
        Qachon: "falon laboratoriyaga qancha qarzmiz", "yetkazib beruvchilarga qancha to'langan", "X ga qachon pul berilgan"."""
        start = (one("SELECT value FROM meta WHERE key='start'") or {}).get("value") or "2000-01-01"
        a, b = _period(dan or start, gacha or "2100-12-31")
        sp = spend_rows(a, b)
        st = q("SELECT * FROM stock_invoices WHERE date BETWEEN ? AND ? AND supplier<>'' ORDER BY date", (a, b))
        cf = q("SELECT * FROM cash_flow WHERE date BETWEEN ? AND ? AND (supplier<>'' OR member<>'') "
               "AND type IN ('SPENDING', 'MONEYBACK') AND coalesce(patient_id, '')='' AND coalesce(patient, '')='' "
               "ORDER BY date", (a, b))
        for r in cf:
            r["kimga"] = r["supplier"] or r["member"]
        c = connect()
        try:
            grp = {norm(k): v["guruh"] for k, v in oylik.supplier_groups(c).items()}
        finally:
            c.close()
        if not hammasi:
            # Cliniccards «Контрагенты» kabi oluvchi bo'yicha: kamida bitta kontragent schyoti bo'lsa — BARCHA
            # schyot va to'lovlari bilan; faqat oylik / xodimga / «Ishxona» bo'lsa — butunlay chiqadi.
            keep = {norm(r["kimga"]) for r in sp if is_counterparty(r)}
            drop = {norm(r["kimga"]) for r in sp} - keep
            sp = [r for r in sp if norm(r["kimga"]) in keep]
            cf = [r for r in cf if norm(r["kimga"]) in keep or (norm(r["kimga"]) not in drop and is_counterparty(r))]

        def paid_of(rows) -> float:
            """To'langan — kassadan shu oluvchiga berilgan barcha pul (schyotga bog'lanmagani ham), qaytarishlar minus."""
            return sum(abs(r["amount"] or 0) * (1 if r["type"] == "SPENDING" else -1) for r in rows)

        if not qidiruv:
            agg: dict = {}

            def slot(name):
                return agg.setdefault(name, {"schyotlar": 0, "summa": 0.0, "tolov": [], "ombor": 0.0, "oxirgi": ""})
            for r in sp:
                v = slot(r["kimga"])
                v["schyotlar"] += 1
                v["summa"] += r["amount"]
                v["oxirgi"] = max(v["oxirgi"], r["date"])
            names = {norm(k): k for k in agg}
            for r in cf:
                v = slot(names.get(norm(r["kimga"]), r["kimga"]))
                v["tolov"].append(r)
                v["oxirgi"] = max(v["oxirgi"], r["date"])
            for r in st:
                v = slot(names.get(norm(r["supplier"]), r["supplier"]))
                v["ombor"] += r["total"] * (1 if r["sign"] >= 0 else -1)
                v["oxirgi"] = max(v["oxirgi"], r["date"])
            for v in agg.values():
                v["tolangan"] = paid_of(v["tolov"])
            rows = sorted(agg.items(), key=lambda x: -(x[1]["summa"] - x[1]["tolangan"]))
            return {"davr": f"{dmy(a)} – {dmy(b)}", "soni": len(rows),
                    "izoh": "tolangan — kassadan berilgan barcha pul (qaytarishlar minus); balans = tolangan − schyotlar "
                            "(Cliniccards «Баланс»: minus — biz qarzmiz)",
                    "umumiy_qarz": som(sum(max(v["summa"] - v["tolangan"], 0) for _, v in rows)),
                    "kontragentlar": [{"nomi": k, "guruh": grp.get(norm(k), "Boshqa"), "schyotlar": v["schyotlar"],
                                       "summa": som(v["summa"]),
                                       "tolangan": som(v["tolangan"]), "qarz": som(v["summa"] - v["tolangan"]),
                                       "balans": som(v["tolangan"] - v["summa"]),
                                       "ombor_nakladnoylari": som(v["ombor"]) if v["ombor"] else None,
                                       "oxirgi_sana": dmy(v["oxirgi"])} for k, v in rows[:MAX_ROWS]],
                    "malumot_holati": synced()}
        w = norm(qidiruv)
        names = sorted({r["kimga"] for r in sp if w in norm(r["kimga"])} | {r["supplier"] for r in st if w in norm(r["supplier"])}
                       | {r["kimga"] for r in cf if w in norm(r["kimga"])})
        if not names:
            return {"xato": f"{qidiruv!r} bo'yicha kontragent topilmadi — kontragentlar() bilan ro'yxatni ko'ring"}
        out = []
        for n in names[:10]:
            bills = [r for r in sp if norm(r["kimga"]) == norm(n)]
            pays = [r for r in cf if norm(r["kimga"]) == norm(n)]
            stock = [r for r in st if norm(r["supplier"]) == norm(n)]
            total, paid = sum(r["amount"] for r in bills), paid_of(pays)
            out.append({"nomi": n, "guruh": grp.get(norm(n), "Boshqa"), "schyotlar_jami": som(total), "tolangan": som(paid), "qarz": som(total - paid),
                        "balans": som(paid - total),
                        "schyotga_bog'langan_tolov": som(sum(r["paid"] for r in bills)),
                        "schyotlar": [spend_view(r) for r in bills[:200]],
                        "kassadan_tolovlar": [{"sana": dmy(r["date"]), "turi": r["type"], "summa": som(r["amount"]),
                                               "kassa": r["cash_desk"], "izoh": r["comment"] or None,
                                               "kiritdi": r["created_by"] or None} for r in pays[:200]],
                        "kassadan_tolovlar_jami": som(paid),
                        "ombor_nakladnoylari": [{"sana": dmy(r["date"]), "raqam": r["number"], "turi": r["type"],
                                                 "summa": som(r["total"]), "izoh": r["comments"] or None} for r in stock[:200]]})
        return {"davr": f"{dmy(a)} – {dmy(b)}", "kontragentlar": out, "malumot_holati": synced()}

    def flow_kind(r: dict) -> str:
        t = (r["type"] or "").upper()
        if t == "PAYMENT":
            return "kirim"
        if t == "SPENDING":
            return "chiqim"
        if t == "MONEYBACK":
            return "chiqim" if r["patient_id"] or r["patient"] else "kirim"
        return "chiqim" if (r["amount"] or 0) < 0 else "kirim"

    @mcp.tool()
    def kassa_harakati(dan: str, gacha: str, kassa: str | None = None, turi: str | None = None) -> dict:
        """Kassa harakati (Cliniccards «Движение денег»): barcha kirim va chiqimlar — bemor to'lovlari (PAYMENT),
        xarajatlar (SPENDING), qaytarishlar (MONEYBACK: bemorga — chiqim, kontragentdan — kirim) va boshqalar.
        Jamlanma: kirim, chiqim, sof qoldiq o'zgarishi; kassalar va turlar bo'yicha; kunlar bo'yicha.
        Qachon: "bugun kassaga qancha kirdi-chiqdi", "naqd kassada oy davomida harakat", "kim pul chiqardi".
        dan/gacha — YYYY-MM-DD; kassa — kassa nomining bir qismi; turi — PAYMENT, SPENDING, MONEYBACK va h.k."""
        a, b = _period(dan, gacha)
        rows = q("SELECT * FROM cash_flow WHERE date BETWEEN ? AND ? ORDER BY date, id", (a, b))
        if kassa:
            rows = [r for r in rows if norm(kassa) in norm(r["cash_desk"])]
        if turi:
            rows = [r for r in rows if (r["type"] or "").upper() == turi.strip().upper()]
        for r in rows:
            r["yonalish"] = flow_kind(r)
            r["val"] = abs(r["amount"] or 0) * (1 if r["yonalish"] == "kirim" else -1)
        kirim = sum(r["val"] for r in rows if r["val"] > 0)
        chiqim = -sum(r["val"] for r in rows if r["val"] < 0)

        def split(key):
            g: dict = {}
            for r in rows:
                v = g.setdefault(key(r), [0, 0.0, 0.0])
                v[0] += 1
                v[1 if r["val"] > 0 else 2] += abs(r["val"])
            return [{"nomi": k, "soni": v[0], "kirim": som(v[1]), "chiqim": som(v[2]), "sof": som(v[1] - v[2])}
                    for k, v in sorted(g.items())]
        return {"davr": f"{dmy(a)} – {dmy(b)}", "soni": len(rows), "kirim": som(kirim), "chiqim": som(chiqim),
                "sof": som(kirim - chiqim),
                "kassa_boyicha": split(lambda r: r["cash_desk"] or "—"), "tur_boyicha": split(lambda r: r["type"] or "—"),
                "kun_boyicha": split(lambda r: dmy(r["date"])) if len({r["date"] for r in rows}) <= 62 else None,
                "royxat": [{"sana": dmy(r["date"]), "yonalish": r["yonalish"], "turi": r["type"], "summa": som(abs(r["amount"] or 0)),
                            "kassa": r["cash_desk"], "bemor": r["patient"] or None, "kontragent": r["supplier"] or None,
                            "xodim": r["member"] or None,
                            "toifa": " → ".join(x for x in (r["category"], r["subcategory"]) if x) or None,
                            "izoh": r["comment"] or None, "kiritdi": r["created_by"] or None,
                            "valyuta": r["currency"] if r["currency"] not in ("", "UZS") else None} for r in rows[:MAX_ROWS]],
                "kesildi": len(rows) > MAX_ROWS, "malumot_holati": synced()}

    @mcp.tool()
    def ombor(qidiruv: str | None = None, dan: str | None = None, gacha: str | None = None) -> dict:
        """Ombor (sklad): mahsulotlar va ularning harakati Cliniccards nakladnoylari bo'yicha — kirim (INCOME),
        chiqim/spisaniye, ko'chirish. Har mahsulot uchun: kirim, chiqim, hisobiy qoldiq, oxirgi kirim narxi va sanasi.
        qidiruv — mahsulot, toifa, brend yoki kod bo'yicha; 1-5 ta mahsulot topilsa, har birining nakladnoylar tarixi ham.
        dan/gacha berilsa — shu davrdagi harakat va nakladnoylar ro'yxati.
        Diqqat: Cliniccards API qoldiqni bermaydi — qoldiq ko'chirish boshlangan sanadan beri nakladnoylardan hisoblanadi.
        Qachon: "skladda implant qancha qoldi", "dekabrda qancha material kirdi", "qaysi mahsulot ko'p ishlatildi"."""
        start = (one("SELECT value FROM meta WHERE key='start'") or {}).get("value") or ""
        a, b = _period(dan or start or "2000-01-01", gacha or "2100-12-31")
        prods = q("SELECT * FROM stock_products ORDER BY name")
        if qidiruv:
            w = norm(qidiruv)
            prods = [p for p in prods if all(x in norm(f"{p['name']} {p['category']} {p['brand']} {p['code']} {p['barcode']}")
                                             for x in w.split())]
        ids = {p["id"] for p in prods}
        mov = q("""SELECT i.product_id, v.sign, v.date, v.type, v.number, v.supplier, v.room, v.user, i.count, i.price, i.total
                   FROM stock_invoice_items i JOIN stock_invoices v ON v.id=i.invoice_id
                   WHERE v.date BETWEEN ? AND ? ORDER BY v.date""", (a, b))
        agg: dict = {}
        for m in mov:
            if m["product_id"] not in ids:
                continue
            v = agg.setdefault(m["product_id"], {"kirim": 0.0, "chiqim": 0.0, "kirim_summa": 0.0, "narx": None, "sana": None})
            if m["sign"] > 0:
                v["kirim"] += m["count"]
                v["kirim_summa"] += m["total"]
                v["narx"], v["sana"] = m["price"], m["date"]
            elif m["sign"] < 0:
                v["chiqim"] += m["count"]
        num = lambda x: int(x) if float(x).is_integer() else round(x, 2)  # noqa: E731
        items = []
        for p in prods:
            v = agg.get(p["id"])
            if not v and (dan or gacha):
                continue
            v = v or {"kirim": 0.0, "chiqim": 0.0, "kirim_summa": 0.0, "narx": None, "sana": None}
            items.append({"id": p["id"], "mahsulot": p["name"], "toifa": p["category"] or None, "brend": p["brand"] or None,
                          "birlik": p["measure"] or None, "kirim": num(v["kirim"]), "chiqim": num(v["chiqim"]),
                          "qoldiq": num(v["kirim"] - v["chiqim"]), "kirim_summasi": som(v["kirim_summa"]),
                          "oxirgi_narx": som(v["narx"]) if v["narx"] is not None else None, "oxirgi_kirim": dmy(v["sana"]) or None})
        out = {"davr": f"{dmy(a)} – {dmy(b)}", "mahsulotlar_soni": len(items), "mahsulotlar": items[:MAX_ROWS],
               "kesildi": len(items) > MAX_ROWS,
               "izoh": f"Qoldiq {dmy(start)} dan beri ko'chirilgan nakladnoylar bo'yicha hisoblangan (API qoldiqni bermaydi).",
               "malumot_holati": synced()}
        if qidiruv and 0 < len(prods) <= 5:
            out["tarix"] = {p["name"]: [{"sana": dmy(m["date"]), "turi": m["type"], "raqam": m["number"],
                                         "soni": num(m["count"] * (m["sign"] or 1)), "narx": som(m["price"]),
                                         "kontragent": m["supplier"] or None, "xona": m["room"] or None, "kim": m["user"] or None}
                                        for m in mov if m["product_id"] == p["id"]] for p in prods}
        if dan or gacha:
            out["nakladnoylar"] = [{"sana": dmy(r["date"]), "raqam": r["number"], "turi": r["type"], "summa": som(r["total"]),
                                    "kontragent": r["supplier"] or None, "kim": r["user"] or None, "izoh": r["comments"] or None}
                                   for r in q("SELECT * FROM stock_invoices WHERE date BETWEEN ? AND ? ORDER BY date", (a, b))][:MAX_ROWS]
        return out

    @mcp.tool()
    def shifokor_hisobi(dan: str, gacha: str, shifokor: str | None = None, foiz: float | None = None,
                        asos: str = "tushum") -> dict:
        """ESKI qoida (faqat kurator bo'yicha). Oylik uchun shifokor_oyligi dan foydalaning. Shifokor hisobi davr bo'yicha. QOIDA: shifokorning daromadi bemor kartasidagi KURATOR bo'yicha hisoblanadi —
        akt kimning nomiga ochilgani (ishni kim bajargan deb belgilangani) muhim emas.
        Har shifokor uchun: kurator bo'lgan bemorlari; davrda shu bemorlarga bajarilgan ish (summa, shundan to'langan);
        davrda shu bemorlardan kassaga tushgan pul (tushum); foiz; ulushi; shu davrda unga kontragent/xodim sifatida
        berilgan pul (xarajatlardan, ro'yxati bilan); qolgan qarz = ulush − berilgan (manfiy bo'lsa — ortiqcha berilgan).
        foiz — berilmasa hisobot dasturining «Sozlamalar»idagi shifokor foizi (yo'q bo'lsa 25%).
        asos — "tushum" (standart: ulush = tushum × foiz) yoki "ish" (ulush = bajarilgan ish × foiz).
        shifokor — ism (lotin yoki kirill) yoki id; berilmasa — davrda faoliyati bor barcha kuratorlar.
        Qachon: "Abdullatifga dekabr uchun qancha berish kerak", "shifokorlar oyligi qancha qoldi"."""
        a, b = _period(dan, gacha)
        names = people()
        ids = find_doctor(shifokor) if shifokor else [r["curator_id"] for r in q(
            """SELECT DISTINCT p.curator_id FROM patients p WHERE p.curator_id IS NOT NULL AND (
               p.id IN (SELECT patient_id FROM payments WHERE substr(date,1,10) BETWEEN ? AND ?) OR
               p.id IN (SELECT patient_id FROM plan_items WHERE status IN ('DONE','INVOICED')
                        AND substr(marked_done_date,1,10) BETWEEN ? AND ?))""", (a, b, a, b))]
        pct_map = {r["doctor_id"]: r["percent"] for r in q("SELECT * FROM doctor_percents")}
        default = float((one("SELECT value FROM meta WHERE key='foiz_standart'") or {}).get("value") or 25)
        spends = spend_rows(a, b)
        out, totals = [], {"ulush": 0.0, "berilgan": 0.0}
        for did in ids:
            name = names.get(did, did)
            pts = {r["id"] for r in q("SELECT id FROM patients WHERE curator_id=?", (did,))}
            items = [i for i in q("""SELECT i.*, p.full_name FROM plan_items i JOIN patients p ON p.id=i.patient_id
                                     WHERE p.curator_id=? AND i.status IN ('DONE','INVOICED')
                                     AND substr(i.marked_done_date,1,10) BETWEEN ? AND ?""", (did, a, b))]
            pays = q("""SELECT x.* FROM payments x JOIN patients p ON p.id=x.patient_id
                        WHERE p.curator_id=? AND substr(x.date,1,10) BETWEEN ? AND ?""", (did, a, b))
            work = sum(i["price_with_discount"] for i in items)
            work_paid = sum(min(i["paid"], i["price_with_discount"]) for i in items)
            others = [i for i in items if i["done_by_doctor_id"] and i["done_by_doctor_id"] != did]
            income = sum(x["amount"] for x in pays)
            pct = float(foiz) if foiz is not None else float(pct_map.get(did, default))
            base = work if asos == "ish" else income
            share = round(base * pct / 100, 2)
            given = [r for r in spends if r["member_id"] == did or same_person(name, r["member"]) or same_person(name, r["supplier"])]
            paid_out = sum((r["paid"] if r["paid"] else r["amount"]) for r in given)
            totals["ulush"] += share
            totals["berilgan"] += paid_out
            out.append({
                "shifokor": name, "id": did, "kurator_bemorlari": len(pts),
                "bajarilgan_ish": {"soni": len(items), "summa": som(work), "tolangan": som(work_paid),
                                   "tolanmagan": som(work - work_paid),
                                   "boshqa_shifokor_nomiga_yozilgan": {"soni": len(others),
                                                                       "summa": som(sum(i["price_with_discount"] for i in others))}},
                "tushum": {"tolovlar_soni": len(pays), "summa": som(income)},
                "foiz": f"{pct:g}%", "asos": "bajarilgan ish" if asos == "ish" else "tushum (kassaga tushgan pul)",
                "ulush": som(share),
                "berilgan": {"summa": som(paid_out), "royxat": [spend_view(r) for r in given]},
                "qolgan_qarz": som(share - paid_out),
            })
        return {"davr": f"{dmy(a)} – {dmy(b)}",
                "qoida": "Daromad bemor kartasidagi kurator bo'yicha; akt kimning nomiga ochilgani hisobga olinmaydi.",
                "shifokorlar": out,
                "jami": {"ulush": som(totals["ulush"]), "berilgan": som(totals["berilgan"]),
                         "qolgan_qarz": som(totals["ulush"] - totals["berilgan"])} if len(out) > 1 else None,
                "malumot_holati": synced()}

    def _pay_view(res: dict, detail: bool) -> dict:
        docs = []
        for d in res["doctors"]:
            v = {"shifokor": d["name"], "id": d["id"], "foiz": f"{d['percent']:g}%", "tolovlar_soni": d["tolovlar"],
                 "keyingi_oylikka": som(d.get("keyingi_oylikka", 0)),
                 "platyozh_prinyal_boyicha": som(d["tolov_boyicha"]),
                 "qabul_boyicha": som(d["qabul_boyicha"]), "kurator_boyicha": som(d["kurator_boyicha"]),
                 "oylik_kontragenti": (", ".join(d["oylik_kontragenti"]) + (" (avto)" if d["kontragent_avto"] else ""))
                 if d["oylik_kontragenti"] else None,
                 "oylik_davrlari": [{"davr": f"{dmy(x['dan'])} – {dmy(x['gacha'])}", "tolovlar": x["tolovlar"],
                                     "tushum": som(x["tushum"]), "ulush": som(x["ulush"]), "berilgan": som(x["berilgan"]),
                                     "farq": som(x["farq"]), "berilgan_kunlar": [dmy(y) for y in x["berilgan_sanalar"]]}
                                    for x in d["periods"]],
                 "tushum": som(d["tushum"]), "ulush": som(d["ulush"]), "berilgan": som(d["berilgan"]),
                 "qoldiq": som(d["qoldiq"]),
                 "haftalar": [{"hafta": f"{dmy(w['dan'])} – {dmy(w['gacha'])}", "tolovlar": w["tolovlar"],
                               "tushum": som(w["tushum"]), "ulush": som(w["ulush"]), "berilgan": som(w["berilgan"]),
                               "qoldiq": som(w["qoldiq"])} for w in d["weekly"]]}
            if detail:
                v["kunlar"] = [{"kun": dmy(r["kun"]), "tolovlar": r["tolovlar"], "tushum": som(r["tushum"]),
                                "ulush": som(r["ulush"]), "berilgan": som(r["berilgan"]), "qoldiq": som(r["qoldiq"]),
                                "jami_qoldiq": som(r["jami_qoldiq"])} for r in d["daily"]]
                v["berilganlar"] = [{"sana": dmy(g["date"]), "berilgan": som(g["summa"]),
                                     "schyot": som(g["schyot"]) if g.get("schyot") is not None else "avans (schyotsiz)",
                                     "davr": f"{dmy(g['davr_dan'])} – {dmy(g['davr_gacha'])}" if g.get("davr_dan") else None,
                                     "tolangan_kunlar": [dmy(x) for x in g.get("tolov_sanalari") or []],
                                     "kassa": g["cash_desk"], "izoh": g["comment"] or None} for g in d["given"]]
                v["tolovlar"] = [{"sana": dmy(p["date"]), "bemor": p["patient"], "summa": som(p["amount"]),
                                  "asos": oylik.ASOS_UZ.get(p["asos"], p["asos"]),
                                  "platyozh_prinyal": p.get("pay_doctor") or None} for p in d["payments"]][:MAX_ROWS]
            docs.append(v)
        un = res["unassigned"]
        return {"davr": f"{dmy(res['dan'])} – {dmy(res['gacha'])}",
                "qoida": ("To'lov «Платёж принял» (to'lovni qabul qilgan shifokor) hisobiga; bu bo'sh bo'lsa — o'sha kuni "
                          "bemorni qabul qilgan shifokor, qabul ham bo'lmasa — bemor kartasidagi kurator. 27.12.2026 dan aktga "
                          "bog'langan to'lov: yangi akt — akt ochilgan shifokorga (asos «akt»), eski akt — kuratorga. Ulush = tushum × foiz. "
                          "Berilgan = shifokorning oylik schyotlari (xodim yoki bog'langan oylik kontragenti; schyotga "
                          "bog'lanmay berilgan pul shu schyotga) va avanslar, schyot sanasi davr ichida."),
                "asoslar": {oylik.ASOS_UZ[k]: n for k, n in res.get("asoslar", {}).items()},
                "shifokorlar": docs,
                "keyingi_oylikka": [{"shifokor": v["doctor"], "summa": som(v["summa"]), "tolovlar_soni": v["tolovlar"],
                                     "izoh": "oyligi berib bo'lingan davrga keyin (orqa sana bilan) kiritilgan to'lovlar ulushi",
                                     "tolovlar": [{"bemor": x["patient"], "tolov_sanasi": dmy(x["day"]),
                                                   "kiritildi": dmy(x["made"]), "summa": som(x["amount"]),
                                                   "oylik_davri": f"{dmy(x['davr_dan'])} – {dmy(x['davr_gacha'])}",
                                                   "oylik_berilgan": dmy(x["oylik_berilgan"]),
                                                   "ulush": som(x["qoshimcha"])} for x in v["rows"]]}
                                    for v in res.get("keyingi_oylikka", {}).values()],
                "jami": {"tushum": som(sum(d["tushum"] for d in res["doctors"])),
                         "ulush": som(sum(d["ulush"] for d in res["doctors"])),
                         "berilgan": som(sum(d["berilgan"] for d in res["doctors"])),
                         "qoldiq": som(sum(d["qoldiq"] for d in res["doctors"]))},
                "aniqlanmagan": {"tolovlar": un["tolovlar"], "tushum": som(un["tushum"]),
                                 "royxat": [{"sana": dmy(r["date"]), "bemor": r["patient"], "summa": som(r["amount"])}
                                            for r in un["rows"][:50]]} if un["tolovlar"] else None,
                "malumot_holati": synced()}

    @mcp.tool()
    def shifokor_oyligi(dan: str | None = None, gacha: str | None = None, shifokor: str | None = None) -> dict:
        """Shifokor oyligi (hisobot dasturidagi «Shifokor oyligi» bo'limi va Excel bilan bir xil hisob).
        QOIDA (klinikadagidek): har bir to'lov Cliniccards'dagi «Платёж принял» (to'lovni qabul qilgan shifokor) hisobiga;
        bu bo'sh bo'lsa — o'sha kuni bemorni QABUL QILGAN shifokor, qabul ham bo'lmasa — bemor kartasidagi kurator.
        Har to'lovda qaysi qoida ishlatilgani (asos) ko'rsatiladi. Ulush = shu to'lovlar × shifokor foizi (standart 25%).
        Berilgan = shifokorning oylik schyotlari (xodim sifatida yoki Sozlamalarda bog'langan oylik kontragenti, masalan
        «Abdulatif»; «Abdulatif labaratoriya» kabi boshqa kontragent emas); schyotga bog'lanmay berilgan pul shu shifokorning
        to'lanmagan schyotiga yoziladi. Oylik davrlari — schyotdagi period_from–period_to bo'yicha tushum, ulush, berilgan, farq.
        Har shifokor uchun: tushum, ulush, berilgan, qoldiq, oylik davrlari, haftama-hafta; shifokor berilsa — kunma-kun,
        to'lovlar va berilganlar ro'yxati ham. keyingi_oylikka — oyligi berib bo'lingan davrga keyin (orqa sana bilan)
        kiritilgan to'lovlar ulushi (31.07.2026 dan beri; dasturda «oylikka qo'shildi» belgilanganlari chiqariladi).
        dan/gacha — YYYY-MM-DD (standart: shu oy boshidan bugungacha).
        Qachon: "Abdulatifga shu oy qancha berish kerak", "shifokorlar oyligi haftalar bo'yicha"."""
        today = date.today()
        a, b = _period(dan or today.replace(day=1).isoformat(), gacha or today.isoformat())
        conn = connect()
        try:
            ids = None
            if shifokor:
                ids = oylik.find_doctors(conn, shifokor)
                if not ids:
                    raise ValueError(f"Shifokor topilmadi: {shifokor!r}. Ro'yxat: klinika_royxatlari")
            res = oylik.compute(conn, a, b, ids, done=_added_to_salary())
        finally:
            conn.close()
        return _pay_view(res, detail=bool(shifokor))

    def _added_to_salary() -> set[str]:
        """Dasturda «oylikka qo'shildi» deb belgilangan orqa sanali to'lovlar (o'qish; dastur ishlamasa — bo'sh)."""
        try:
            d = ichki("POST", "/ichki/sorov", json={"sql": "SELECT group_concat(kalit) FROM signallar "
                                                           "WHERE tur IN ('orqa_sana','oylik_haftasi') AND oylikka=1"})
            v = (d.get("qatorlar") or [[None]])[0][0]
            return set(str(v).split(",")) if v else set()
        except Exception:
            return set()

    @mcp.tool()
    def bot_xabarlari(dan: str | None = None, gacha: str | None = None, xodim: str | None = None,
                      tur: str | None = None) -> dict:
        """Telegram botga xodimlardan kelgan xabarlar (bot javobi bilan) va kunlik jamlanma: kim nechta xabar yozgan,
        tushum haqida nechta xabar va aytilgan tushum summasi; shu kunlar uchun tasdiqlangan tushum ham.
        dan/gacha — YYYY-MM-DD (standart: oxirgi 7 kun); xodim — ism yoki Telegram id; tur — tushum / material / qabul / boshqa.
        Qachon: "kecha hamshiralar botga nima yozdi", "bugun aytilgan tushum kassaga mosmi"."""
        params = {k: v for k, v in {"dan": dan, "gacha": gacha, "xodim": xodim, "tur": tur}.items() if v}
        d = ichki("GET", "/ichki/bot-xabarlari", params=params)
        kunlar = {}
        for day, who in d.get("daily", {}).items():
            kunlar[dmy(day)] = {n: {"xabarlar": v["xabarlar"], "tushum_xabarlari": v["tushum_xabarlari"],
                                    "aytilgan_tushum": som(v["aytilgan_tushum"])} for n, v in who.items()}
        rows = d.get("rows", [])
        return {"davr": f"{dmy(d.get('dan'))} – {dmy(d.get('gacha'))}", "jami": len(rows),
                "kunlik_jamlanma": kunlar,
                "tasdiqlangan_tushum": {dmy(k): {"summa": som(v["summa"]), "tasdiqladi": v["tasdiqladi"], "vaqt": dmy(v["vaqt"])}
                                        for k, v in d.get("tasdiqlar", {}).items()},
                "xabarlar": [{"id": r["id"], "vaqt": dmy(r["vaqt"]), "xodim": r.get("xodim") or r.get("tg_ism"),
                              "ism_qayerdan": r.get("ism_asosi"), "telegram_id": r["tg_id"],
                              "username": ("@" + r["username"]) if r.get("username") else None,
                              "staff_id": r.get("staff_id"), "tur": r["tur"],
                              "summa": som(r["summa"]) if r.get("summa") else None,
                              "matn": r["matn"], "javob": r.get("javob")} for r in rows[:MAX_ROWS]],
                "kesildi": len(rows) > MAX_ROWS}

    @mcp.tool()
    def sklad_holati(dan: str | None = None, gacha: str | None = None) -> dict:
        """Hisobot dasturining skladi (faqat o'qish): xodimlar har kuni botga yozgan «skladdan nima oldim» ro'yxatlari
        (kim, qaysi kun, yozgan matni, soni, skladdagi qaysi mahsulotga moslangani), o'sha kunlarda klinika ishlaganmi,
        HOZIR chegarasidan kam qolgan mahsulotlar (qoldiq, chegara, oxirgi narx), Cliniccards'da spisat qilinmaganlar.
        dan/gacha — YYYY-MM-DD (standart: oxirgi 7 kun).
        Qachon: "bugun skladdan nima olindi", "nima kam qoldi, nimani olish kerak", "sotuvchiga nima buyurtma beray"."""
        params = {k: v for k, v in {"dan": dan, "gacha": gacha}.items() if v}
        d = ichki("GET", "/ichki/sklad", params=params)
        for r in d.get("hisobotlar", []):
            r["sana"] = dmy(r["sana"])
        d["klinika_ishladi"] = {dmy(k): ("ishladi" if v else "ishlamadi") for k, v in d.get("klinika_ishladi", {}).items()}
        for p in d.get("kam_qolgan", []):
            p["oxirgi_narx"] = som(p["oxirgi_narx"]) if p.get("oxirgi_narx") else None
        d["davr"] = f"{dmy(d.pop('dan', None))} – {dmy(d.pop('gacha', None))}"
        return d

    @mcp.tool()
    def xodimlar() -> dict:
        """Hisobot dasturidagi BARCHA xodimlar (faqat o'qish): ism, vazifa (shifokor, assistent, hamshira, admin...),
        Cliniccards staff_id (bo'lsa), ulangan Telegram (id, @username), botdagi vazifalari, faol yoki yo'q, qo'shilgan sana.
        Alohida ro'yxatlar: botga yozgan, lekin hech bir xodimga bog'lanmagan Telegram akkauntlar (o'zi aytgan ismi bilan);
        sotuvchilarning Telegrami; bitta Telegram bir nechta xodimga ulangan ziddiyatlar.
        Qachon: "kim botga ulangan", "Sevinchning Telegrami qaysi", "bu Telegram ID kimniki"."""
        return ichki("GET", "/ichki/xodimlar")

    @mcp.tool()
    def dastur_sxemasi() -> dict:
        """Hisobot DASTURINING O'Z bazasi (Cliniccards nusxasi emas): jadvallar, izohi, ustunlar va qatorlar soni.
        Bu yerda: sklad (products, movements, reports...), hamshiralar va davomat (workers, attendance, clinic_days),
        shifokorga berilgan maosh (doctor_payouts), bot (people, tg_users, bot_xabarlari), Claude yozuvlari va h.k.
        dastur_sorov dan oldin chaqiring."""
        return ichki("GET", "/ichki/sxema")

    @mcp.tool()
    def dastur_sorov(sql: str) -> dict:
        """Hisobot dasturining o'z bazasiga FAQAT SELECT so'rovi (SQLite). Ko'pi bilan 500 qator, 5 soniya.
        Parol, token, kalit, sessiya kabi maxfiy ustunlar doim bo'sh (NULL) qaytadi. Hech narsa yozmaydi.
        Jadvallar: dastur_sxemasi. Cliniccards ma'lumoti uchun esa sql_sorov."""
        return ichki("POST", "/ichki/sorov", json={"sql": sql})

    @mcp.tool()
    def yozuvlar_jurnali() -> dict:
        """Claude va dastur qilgan yozuvlar jurnali (oxirgi 50 ta): kim, qachon, nima o'zgardi, bekor qilinganmi.
        Bekor qilish — faqat hisobot dasturida: Sozlamalar → 7. Claude yozuvlari jurnali."""
        return ichki("GET", "/ichki/jurnal")

    @mcp.tool()
    def kunlik_tushumni_tasdiqlash(sana: str, summa: float, kim: str) -> dict:
        """YOZISH: kunlik tushumni tasdiqlaydi — alohida «tushum tasdiqlari» jadvaliga yozadi (Cliniccards'ga tegmaydi).
        sana — YYYY-MM-DD; summa — so'mda; kim — kim tasdiqladi (ism). Javobda kassadagi haqiqiy summa va farq ham bor.
        Faqat foydalanuvchi aniq so'raganda chaqiring. Jurnalga tushadi; bekor qilish — dasturda (Sozlamalar → 7)."""
        d = ichki("POST", "/ichki/tushum-tasdiq", json={"sana": sana, "summa": summa, "kim": kim})
        for k in ("summa", "kassa_summa", "farq"):
            if d.get(k) is not None:
                d[k] = som(d[k])
        return d

    @mcp.tool()
    def qabul_holatini_belgilash(qabul_id: str, holat: str, kim: str | None = None) -> dict:
        """YOZISH: qabulni «keldi» (VISITED) yoki «kelmadi» (DID_NOT_COME) deb belgilaydi — Bident art jurnaliga va
        Cliniccards'ga ham yozadi. qabul_id — qabullar toolidagi "id"; holat — keldi / kelmadi; kim — kim so'radi.
        Kelajakdagi, bekor qilingan yoki ko'chirilgan qabul belgilanmaydi.
        Faqat foydalanuvchi aniq so'raganda chaqiring. Jurnalga tushadi; bekor qilish — dasturda (Sozlamalar → 7)."""
        return ichki("POST", "/ichki/qabul-holati", json={"qabul_id": str(qabul_id), "holat": holat, "kim": kim})

    @mcp.tool()
    def mahsulot_rasmini_qoyish(mahsulot_id: str, rasm_url: str | None = None, rasm_base64: str | None = None,
                                kim: str | None = None) -> dict:
        """YOZISH: sklad mahsulotiga rasm qo'yadi (faqat rasm; qoldiq, narx, pul yozuvlariga tegmaydi).
        mahsulot_id — ombor/sklad_holati toolidagi mahsulot id si. Rasm — bittasi:
        rasm_url — https:// bilan boshlanadigan to'g'ridan-to'g'ri rasm havolasi; yoki
        rasm_base64 — rasm faylining o'zi base64 ko'rinishida (yoki «data:image/png;base64,...»), masalan o'zingiz yasagan rasm.
        jpeg/png/webp/gif, 1,5 MB gacha. kim — kim so'radi. Eski rasm bo'lsa, «Bulutcha»ga o'tadi.
        Faqat foydalanuvchi shu rasmni tasdiqlagandan keyin chaqiring. Jurnalga tushadi; bekor qilish — dasturda (Sozlamalar → 7)."""
        return ichki("POST", "/ichki/mahsulot-rasm", json={"product_id": str(mahsulot_id), "url": rasm_url, "base64": rasm_base64,
                                                           "kim": kim})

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
