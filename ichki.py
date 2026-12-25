"""Claude (MCP) uchun ichki API va cheklangan yozish amallari.

MCP serverda Cliniccards tokeni ham, bu dasturning bazasiga yozish huquqi ham yo'q. U faqat shu yerdagi
quyidagi aniq amallarni chaqira oladi (127.0.0.1 orqali, maxfiy ICHKI_KALIT bilan):

    GET  /ichki/bot-xabarlari   — o'qish
    GET  /ichki/jurnal          — o'qish
    GET  /ichki/sklad           — o'qish (kunlik sklad hisobotlari, kam qolganlar)
    POST /ichki/tushum-tasdiq   — kunlik tushumni tasdiqlash (faqat tushum_tasdiqlari jadvaliga)
    POST /ichki/qabul-holati    — qabulni «keldi»/«kelmadi» deb belgilash (bu yerda va Cliniccards'da)
    POST /ichki/mahsulot-rasm   — sklad mahsulotiga rasm qo'yish (faqat product_photos; qoldiq/pulga tegmaydi)

Umumiy SQL yoki boshqa yozish yo'q. Har bir yozish yozuv_jurnali ga tushadi; bekor qilish faqat veb-sahifadan
(Sozlamalar → Claude yozuvlari), Claude'ning o'zi bekor qila olmaydi.
"""
from __future__ import annotations

import hmac
import html
import json
import os
import sqlite3
import time
from datetime import date, datetime, timedelta

from fastapi import HTTPException, Request

from client import CliniccardsError
from db import DB, TZ, now

HOLAT = {"keldi": "VISITED", "kelmadi": "DID_NOT_COME"}
HOLAT_UZ = {"VISITED": "keldi", "DID_NOT_COME": "kelmadi", "PLANNED": "rejalashtirilgan", "CONFIRMED": "tasdiqlangan",
            "NOT_CONFIRMED": "tasdiqlanmagan", "MOVED": "ko'chirilgan", "CANCELLED": "bekor qilingan",
            "IN_CLINIC": "klinikada", "IN_CHAIR": "kreslada", "BOOKING": "onlayn yozilgan"}
TURLAR = ("tushum", "material", "qabul", "boshqa")


class WriteError(ValueError):
    pass


# --- Cliniccards ko'zgusi (faqat o'qish) ---------------------------------------
def mirror() -> sqlite3.Connection | None:
    import yangilash
    path = yangilash.mirror_path()
    if not path.exists():
        return None
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    return conn


def staff_list() -> list[dict]:
    conn = mirror()
    if not conn:
        return []
    try:
        return [dict(r) for r in conn.execute("SELECT id, full_name, role FROM staff ORDER BY full_name")]
    except sqlite3.Error:
        return []
    finally:
        conn.close()


def auto_link(db: DB, tg_id: int, *names: str) -> None:
    """Telegram akkaunt hali Cliniccards xodimiga bog'lanmagan bo'lsa — ism bo'yicha topib bog'laydi."""
    from mcp_server.oylik import same_person
    if db.one("SELECT 1 FROM tg_staff WHERE tg_id=?", (tg_id,)):
        return
    for s in staff_list():
        if any(n and same_person(n, s["full_name"]) for n in names):
            db.run("INSERT OR IGNORE INTO tg_staff(tg_id, staff_id, staff_ism, avto, created_at) VALUES(?,?,?,1,?)",
                   (tg_id, s["id"], s["full_name"], now()))
            return


def link_staff(db: DB, tg_id: int, staff_id: str, avto: bool = False) -> None:
    if not staff_id:
        db.run("DELETE FROM tg_staff WHERE tg_id=?", (tg_id,))
        return
    name = next((s["full_name"] for s in staff_list() if s["id"] == staff_id), "")
    db.run("INSERT OR REPLACE INTO tg_staff(tg_id, staff_id, staff_ism, avto, created_at) VALUES(?,?,?,?,?)",
           (tg_id, staff_id, name, int(avto), now()))
    db.run("UPDATE bot_xabarlari SET staff_id=?, staff_ism=? WHERE tg_id=?", (staff_id, name, tg_id))


# --- jurnal ------------------------------------------------------------------------
def journal(db: DB, kim: str, manba: str, amal: str, jadval: str, yozuv_id, eski, yangi, izoh: str = "") -> int:
    return db.run("""INSERT INTO yozuv_jurnali(vaqt, kim, manba, amal, jadval, yozuv_id, eski, yangi, izoh)
                     VALUES(?,?,?,?,?,?,?,?,?)""",
                  (now(), kim, manba, amal, jadval, yozuv_id,
                   json.dumps(eski, ensure_ascii=False) if eski is not None else None,
                   json.dumps(yangi, ensure_ascii=False) if yangi is not None else None, izoh))


def _who(kim: str | None, manba: str) -> str:
    kim = " ".join(str(kim or "").split())[:80]
    return kim or ("Claude" if manba == "claude" else "Admin")


# --- 1) kunlik tushumni tasdiqlash ----------------------------------------------------
def kassa_of_day(sana: str) -> int | None:
    conn = mirror()
    if not conn:
        return None
    try:
        row = conn.execute("SELECT COALESCE(SUM(amount),0) FROM payments WHERE substr(date,1,10)=?", (sana,)).fetchone()
        return round(row[0])
    except sqlite3.Error:
        return None
    finally:
        conn.close()


def confirm_revenue(db: DB, sana: str, summa, kim: str | None, manba: str = "claude") -> dict:
    try:
        d = date.fromisoformat(str(sana).strip())
    except ValueError:
        raise WriteError("Sana YYYY-MM-DD ko'rinishida bo'lsin")
    if d > datetime.now(TZ).date():
        raise WriteError("Kelajakdagi kun uchun tushum tasdiqlanmaydi")
    try:
        amount = round(float(str(summa).replace(" ", "").replace(",", ".")))
    except ValueError:
        raise WriteError("Summa son bo'lsin (so'mda)")
    if amount <= 0 or amount > 10_000_000_000:
        raise WriteError("Summa noto'g'ri")
    kim = _who(kim, manba)
    kassa = kassa_of_day(d.isoformat())
    with db.lock:
        rid = db.run("INSERT INTO tushum_tasdiqlari(sana, summa, kassa_summa, tasdiqladi, vaqt) VALUES(?,?,?,?,?)",
                     (d.isoformat(), amount, kassa, kim, now()))
        jid = journal(db, kim, manba, "tushum_tasdiq", "tushum_tasdiqlari", rid, None,
                      {"sana": d.isoformat(), "summa": amount, "kassa_summa": kassa})
    return {"tasdiq_id": rid, "jurnal_id": jid, "sana": d.isoformat(), "summa": amount, "kassa_summa": kassa,
            "farq": None if kassa is None else amount - kassa, "tasdiqladi": kim}


# --- 2) qabul holatini belgilash -------------------------------------------------------
def _visit_day(visit_id: str) -> str | None:
    conn = mirror()
    if not conn:
        return None
    try:
        row = conn.execute("SELECT substr(start,1,10) FROM visits WHERE id=?", (visit_id,)).fetchone()
        return row[0] if row else None
    finally:
        conn.close()


def _set_mirror_status(visit_id: str, status: str) -> None:
    """Claude darhol ko'rsin — ko'zgudagi qabul holatini ham yangilaydi (yangilash ishlayotgan bo'lsa, o'tkazib yuboradi;
    keyingi yangilash baribir Cliniccards'dan to'g'ri holatni oladi)."""
    import fcntl
    import yangilash
    path = yangilash.mirror_path()
    try:
        with open(path.with_suffix(".lock"), "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            conn = sqlite3.connect(path, timeout=2)
            with conn:
                conn.execute("UPDATE visits SET status=? WHERE id=?", (status, visit_id))
            conn.close()
    except (OSError, sqlite3.Error):
        pass


def fetch_visit(client, visit_id: str, day: str) -> dict:
    rows = client.get("/visits", {"from": day, "to": day}) or []
    v = next((x for x in rows if str(x.get("visit_id")) == str(visit_id)), None)
    if not v:
        raise WriteError(f"Cliniccards'da {visit_id} raqamli qabul {day} kuni topilmadi")
    return v


def put_body(v: dict, status: str) -> dict:
    start, end = str(v.get("visit_start") or ""), str(v.get("visit_end") or "")
    if not (v.get("cabinet_id") and v.get("doctor_id") and v.get("patient_id") and len(start) >= 16 and len(end) >= 16):
        raise WriteError("Qabulda kabinet, shifokor yoki vaqt yo'q — Cliniccards'da qo'lda belgilang")
    note = html.unescape(str(v.get("note") or "")).strip()[:400] or "Bident art"   # API izohsiz qabul qilmaydi
    return {"visit_id": str(v["visit_id"]), "status": status, "patient_id": str(v["patient_id"]),
            "cabinet_id": str(v["cabinet_id"]), "doctor_id": str(v["doctor_id"]), "note": note,
            "date": start[:10], "time_start": start[11:16], "time_end": end[11:16]}


def mark_visit(db: DB, client, visit_id, holat: str, kim: str | None, manba: str = "claude") -> dict:
    vid = str(visit_id or "").strip()
    if not vid.isdigit():
        raise WriteError("Qabul ID si raqam bo'lsin (qabullar toolidagi «id»)")
    new = HOLAT.get(str(holat or "").strip().lower())
    if not new:
        raise WriteError("Holat faqat «keldi» yoki «kelmadi»")
    day = _visit_day(vid)
    if not day:
        raise WriteError(f"{vid} raqamli qabul topilmadi (ma'lumot hali yangilanmagan bo'lishi mumkin)")
    if date.fromisoformat(day) > datetime.now(TZ).date():
        raise WriteError("Hali bo'lmagan qabul uchun «keldi/kelmadi» belgilanmaydi")
    if client is None:
        raise WriteError("Cliniccards tokeni sozlanmagan")
    kim = _who(kim, manba)
    try:
        v = fetch_visit(client, vid, day)
    except CliniccardsError as e:
        raise WriteError(f"Cliniccards'dan qabulni olib bo'lmadi: {e}")
    old = str(v.get("status") or "")
    if old == new:
        return {"qabul_id": vid, "holat": HOLAT_UZ[new], "ozgarmadi": True,
                "xabar": f"Qabul allaqachon «{HOLAT_UZ[new]}» deb belgilangan"}
    if old in ("CANCELLED", "MOVED"):
        raise WriteError(f"Qabul «{HOLAT_UZ.get(old, old)}» — uni «{holat}» deb belgilab bo'lmaydi")
    try:
        client.put("/visits", put_body(v, new))
        cc = "yozildi"
    except CliniccardsError as e:
        cc = f"xato: {e}"
    with db.lock:
        rid = db.run("""INSERT INTO qabul_belgilari(visit_id, patient_id, sana, eski_holat, yangi_holat, cliniccards, kim, vaqt)
                        VALUES(?,?,?,?,?,?,?,?)""", (vid, str(v.get("patient_id") or ""), day, old, new, cc, kim, now()))
        jid = journal(db, kim, manba, "qabul_holati", "qabul_belgilari", rid, {"visit_id": vid, "holat": old},
                      {"visit_id": vid, "holat": new}, "" if cc == "yozildi" else f"Cliniccards: {cc}")
    if cc == "yozildi":
        _set_mirror_status(vid, new)
    return {"qabul_id": vid, "sana": day, "eski_holat": HOLAT_UZ.get(old, old), "yangi_holat": HOLAT_UZ[new],
            "cliniccards": cc, "belgi_id": rid, "jurnal_id": jid, "kim": kim}


# --- bekor qilish (faqat veb) ----------------------------------------------------------
def undo(db: DB, client, jurnal_id: int, kim: str) -> str:
    j = db.one("SELECT * FROM yozuv_jurnali WHERE id=?", (jurnal_id,))
    if not j or j["amal"] not in ("tushum_tasdiq", "qabul_holati", "mahsulot_rasmi"):
        raise WriteError("Bunday yozuv yo'q")
    if j["bekor_qilingan"]:
        raise WriteError("Bu yozuv allaqachon bekor qilingan")
    note = ""
    if j["amal"] == "mahsulot_rasmi":
        import sklad_mini
        msg = sklad_mini.undo_photo(db, j)
    elif j["amal"] == "tushum_tasdiq":
        db.run("UPDATE tushum_tasdiqlari SET bekor_vaqt=?, bekor_qildi=? WHERE id=?", (now(), kim, j["yozuv_id"]))
        msg = "Tushum tasdig'i bekor qilindi"
    else:
        b = db.one("SELECT * FROM qabul_belgilari WHERE id=?", (j["yozuv_id"],))
        if b["cliniccards"] == "yozildi" and b["eski_holat"]:
            try:
                v = fetch_visit(client, b["visit_id"], b["sana"])
                if v.get("status") != b["yangi_holat"]:
                    note = "Cliniccards'da holat keyin boshqa o'zgartirilgan — u yerda tegilmadi"
                else:
                    client.put("/visits", put_body(v, b["eski_holat"]))
                    _set_mirror_status(b["visit_id"], b["eski_holat"])
                    note = f"Cliniccards'da «{HOLAT_UZ.get(b['eski_holat'], b['eski_holat'])}» qaytarildi"
            except (CliniccardsError, WriteError) as e:
                raise WriteError(f"Cliniccards'da qaytarib bo'lmadi: {e}")
        db.run("UPDATE qabul_belgilari SET bekor_vaqt=?, bekor_qildi=? WHERE id=?", (now(), kim, b["id"]))
        msg = "Qabul belgisi bekor qilindi" + (f". {note}" if note else "")
    with db.lock:
        db.run("UPDATE yozuv_jurnali SET bekor_qilingan=1 WHERE id=?", (jurnal_id,))
        journal(db, kim, "veb", "bekor", j["jadval"], j["yozuv_id"], json.loads(j["yangi"] or "null"),
                json.loads(j["eski"] or "null"), f"#{jurnal_id} bekor qilindi. {note}".strip())
    return msg


# --- o'qish: bot xabarlari --------------------------------------------------------------
def bot_messages(db: DB, dan: str | None, gacha: str | None, xodim: str | None, tur: str | None) -> dict:
    from mcp_server.oylik import norm
    today = datetime.now(TZ).date()
    try:
        a = date.fromisoformat(dan) if dan else today - timedelta(days=6)
        b = date.fromisoformat(gacha) if gacha else (a if dan else today)
    except ValueError:
        raise WriteError("Sana YYYY-MM-DD ko'rinishida bo'lsin")
    if b < a:
        a, b = b, a
    import tgusers
    who: dict = {}
    rows = []
    for r in db.q("SELECT * FROM bot_xabarlari WHERE substr(vaqt,1,10) BETWEEN ? AND ? ORDER BY vaqt",
                  (a.isoformat(), b.isoformat())):
        r = dict(r)
        i = who.get(r["tg_id"]) or who.setdefault(r["tg_id"], tgusers.identity(db, r["tg_id"]))
        # ism va staff_id — joriy bog'lanishdan (admin tuzatsa, eski xabarlar ham to'g'ri ko'rinadi)
        r.update(yozilgan_ism=r["xodim"], xodim=i["ism"], ism_asosi=i["ism_asosi"], staff_id=i["staff_id"],
                 staff_ism=i["staff_ism"], username=i["username"])
        rows.append(r)
    if tur:
        if tur not in TURLAR:
            raise WriteError(f"Tur: {', '.join(TURLAR)}")
        rows = [r for r in rows if r["tur"] == tur]
    if xodim:
        w = norm(xodim)
        rows = [r for r in rows if w in norm(f"{r['xodim']} {r['staff_ism']} {r['tg_ism']} {r['username']}")
                or w == str(r["tg_id"])]
    daily: dict = {}
    for r in rows:
        d = daily.setdefault(r["vaqt"][:10], {})
        x = d.setdefault(r["xodim"], {"xabarlar": 0, "tushum_xabarlari": 0, "aytilgan_tushum": 0.0})
        x["xabarlar"] += 1
        if r["tur"] == "tushum":
            x["tushum_xabarlari"] += 1
            x["aytilgan_tushum"] += r["summa"] or 0
    confirmed = {r["sana"]: r for r in db.q(
        "SELECT * FROM tushum_tasdiqlari WHERE bekor_vaqt IS NULL AND sana BETWEEN ? AND ? ORDER BY id",
        (a.isoformat(), b.isoformat()))}
    return {"dan": a.isoformat(), "gacha": b.isoformat(), "rows": rows, "daily": daily,
            "tasdiqlar": {k: {"summa": v["summa"], "tasdiqladi": v["tasdiqladi"], "vaqt": v["vaqt"]}
                          for k, v in confirmed.items()}}


STATUS_UZ = {"soraldi": "so'raldi, javob yo'q", "kiritilmoqda": "so'raldi, ro'yxat yozilmagan", "olinmadi": "hech narsa olmadi",
             "adminda": "yozdi", "tekshiruvda": "yozdi (tekshiruvda)", "tekshirildi": "yozdi (tekshirildi)",
             "cc_chiqarildi": "yozdi (Cliniccards'dan chiqarildi)"}


def sklad_status(db: DB, dan: str | None, gacha: str | None) -> dict:
    """Xodimlar botga yozgan «skladdan nima oldim» ro'yxatlari + hozir kam qolgan mahsulotlar."""
    import stock
    today = datetime.now(TZ).date()
    try:
        a = date.fromisoformat(dan) if dan else today - timedelta(days=6)
        b = date.fromisoformat(gacha) if gacha else (a if dan else today)
    except ValueError:
        raise WriteError("Sana YYYY-MM-DD ko'rinishida bo'lsin")
    if b < a:
        a, b = b, a
    reports = []
    for r in db.q("SELECT r.*, pe.name FROM reports r JOIN people pe ON pe.id=r.person_id "
                  "WHERE r.day BETWEEN ? AND ? ORDER BY r.day, r.id", (a.isoformat(), b.isoformat())):
        lines = db.q("SELECT l.raw, l.name, l.qty, l.product_id, p.name AS product, p.unit FROM report_lines l "
                     "LEFT JOIN products p ON p.id=l.product_id WHERE l.report_id=? ORDER BY l.id", (r["id"],))
        reports.append({"sana": r["day"], "xodim": r["name"], "holat": STATUS_UZ.get(r["status"], r["status"]),
                        "qatorlar": [{"yozgani": l["raw"], "nomi": l["name"], "soni": l["qty"],
                                      "skladdagi_mahsulot": l["product"], "birlik": l["unit"]} for l in lines]})
    days = {d["day"]: bool(d["worked"]) for d in db.q("SELECT day, worked FROM clinic_days WHERE day BETWEEN ? AND ?",
                                                       (a.isoformat(), b.isoformat()))}
    low = [{"nomi": p["name"], "qoldiq": p["qty"], "chegara": p["min_qty"], "birlik": p["unit"],
            "oxirgi_narx": p["last_price"]}
           for p in db.q("SELECT * FROM products WHERE active=1 AND min_qty>0 AND qty<=min_qty ORDER BY name")]
    no_limit = db.one("SELECT COUNT(*) AS n FROM products WHERE active=1 AND min_qty<=0")["n"]
    unwritten = [{"nomi": u["name"], "spisat_qilinmagan": u["missing"], "kim": u["who"]} for u in stock.unwritten(db)]
    return {"dan": a.isoformat(), "gacha": b.isoformat(), "klinika_ishladi": days, "hisobotlar": reports,
            "kam_qolgan": low, "chegarasiz_mahsulotlar_soni": no_limit, "spisat_qilinmagan": unwritten}


# --- ichki API himoyasi -----------------------------------------------------------------
def check_internal(request: Request) -> None:
    """Faqat shu serverning o'zidan (nginx orqali emas) va to'g'ri kalit bilan."""
    key = os.environ.get("ICHKI_KALIT", "")
    got = request.headers.get("x-ichki-kalit", "")
    host = request.client.host if request.client else ""
    if (len(key) < 32 or not hmac.compare_digest(key, got) or host not in ("127.0.0.1", "::1")
            or "x-forwarded-for" in request.headers or "x-real-ip" in request.headers):
        raise HTTPException(404)


# --- o'qish: dasturning o'z bazasi (Claude: xodimlar, dastur_sxemasi, dastur_sorov) -------------------------
import re as _re  # noqa: E402

YASHIRIN = _re.compile(r"token|parol|password|passwd|secret|kalit|api_?key|session|sessiya|cookie|hash", _re.I)
ROLE_UZ = {"DOCTOR": "shifokor", "ASSISTANT": "assistent", "NURSE": "hamshira", "MANAGER": "menejer",
           "ADMINISTRATOR": "administrator", "ADMIN": "administrator", "DIRECTOR": "direktor", "OWNER": "egasi",
           "CASHIER": "kassir", "RECEPTION": "administrator", "TECHNICIAN": "texnik"}
MAX_ROWS = 500
SQL_TIMEOUT = 5.0


def _mirror_staff() -> list[dict]:
    conn = mirror()
    if not conn:
        return []
    try:
        return [dict(r) for r in conn.execute("SELECT id, full_name, role, date_added FROM staff ORDER BY full_name")]
    except sqlite3.Error:
        return []
    finally:
        conn.close()


def staff_overview(db: DB) -> dict:
    """Dasturdagi barcha xodimlar (hamshiralar ro'yxati, bot xodimlari, Cliniccards xodimlari) bitta ro'yxatda +
    xodimga bog'lanmagan Telegram akkauntlar."""
    import tgusers
    from mcp_server.oylik import same_person
    cc = _mirror_staff()
    cc_by_id = {s["id"]: s for s in cc}
    tg_of_staff = {r["staff_id"]: r["tg_id"] for r in db.q("SELECT * FROM tg_staff")}
    used_staff, used_tg = set(), set()

    def tg_info(tg_id):
        if not tg_id:
            return None
        used_tg.add(tg_id)
        i = tgusers.identity(db, tg_id)
        return {"id": tg_id, "username": ("@" + i["username"]) if i["username"] else None,
                "profil_ismi": i["tg_ism"] or None, "oxirgi_xabar": i["oxirgi"]}

    def match_staff(name, tg_id):
        st = db.one("SELECT staff_id FROM tg_staff WHERE tg_id=?", (tg_id,)) if tg_id else None
        s = cc_by_id.get(st["staff_id"]) if st else None
        s = s or next((x for x in cc if same_person(name, x["full_name"])), None)
        if s:
            used_staff.add(s["id"])
        return s

    def roles(p):
        if not p:
            return []
        return [r for r, f in (("bosh admin", p["is_owner"]), ("admin", p["is_admin"]), ("sklad: oladi", p["is_taker"]),
                               ("sklad: tekshiradi", p["is_checker"]), ("davomat", p["is_attendance"])) if f]

    out = []
    for w in db.q("SELECT * FROM workers ORDER BY active DESC, full_name"):
        p = db.one("SELECT * FROM people WHERE worker_id=?", (w["id"],))
        tg = p["chat_id"] if p else None
        s = match_staff(w["full_name"], tg)
        out.append({"ism": w["full_name"], "vazifa": (w["position"] or "hamshira").lower(), "manba": "hamshiralar ro'yxati",
                    "cliniccards_staff_id": s["id"] if s else None,
                    "cliniccards_lavozimi": ROLE_UZ.get(s["role"], s["role"]) if s else None,
                    "telegram": tg_info(tg), "bot_vazifalari": roles(p), "faol": bool(w["active"]),
                    "qoshilgan": w["created_at"]})
    for p in db.q("SELECT * FROM people WHERE worker_id IS NULL ORDER BY name"):
        s = match_staff(p["name"], p["chat_id"])
        r = roles(p)
        vazifa = "bosh admin" if p["is_owner"] else "admin" if p["is_admin"] else \
            (ROLE_UZ.get(s["role"], s["role"]) if s else "bot foydalanuvchisi")
        out.append({"ism": p["name"], "vazifa": vazifa, "manba": "Telegram bot xodimlari",
                    "cliniccards_staff_id": s["id"] if s else None,
                    "cliniccards_lavozimi": ROLE_UZ.get(s["role"], s["role"]) if s else None,
                    "telegram": tg_info(p["chat_id"]), "bot_vazifalari": r, "faol": bool(r) or bool(p["chat_id"]),
                    "qoshilgan": p["created_at"] or p["linked_at"]})
    for s in cc:
        if s["id"] in used_staff:
            continue
        out.append({"ism": s["full_name"], "vazifa": ROLE_UZ.get(s["role"], (s["role"] or "").lower()),
                    "manba": "Cliniccards", "cliniccards_staff_id": s["id"],
                    "cliniccards_lavozimi": ROLE_UZ.get(s["role"], s["role"]),
                    "telegram": tg_info(tg_of_staff.get(s["id"])), "bot_vazifalari": [],
                    "faol": True, "qoshilgan": s["date_added"]})
    sup_tg = {r["chat_id"] for r in db.q("SELECT chat_id FROM suppliers WHERE chat_id IS NOT NULL")}
    all_tg = {r["tg_id"] for r in db.q("SELECT tg_id FROM tg_users UNION SELECT tg_id FROM bot_xabarlari")}
    unbound = []
    for tg_id in sorted(all_tg - used_tg - sup_tg):
        i = tgusers.identity(db, tg_id)
        n = db.one("SELECT COUNT(*) AS n FROM bot_xabarlari WHERE tg_id=?", (tg_id,))["n"]
        unbound.append({"telegram_id": tg_id, "username": ("@" + i["username"]) if i["username"] else None,
                        "profil_ismi": i["tg_ism"] or None, "dasturdagi_ismi": i["ism"], "ism_qayerdan": i["ism_asosi"],
                        "cliniccards_staff_id": i["staff_id"], "xabarlar": n,
                        "birinchi": i["birinchi"], "oxirgi": i["oxirgi"]})
    return {"xodimlar": out, "boglanmagan_telegram": unbound,
            "sotuvchilar_telegrami": [{"sotuvchi": r["contact"] or r["name"], "firma": r["name"], "telegram_id": r["chat_id"]}
                                      for r in db.q("SELECT * FROM suppliers WHERE chat_id IS NOT NULL ORDER BY name")],
            "ziddiyatlar": tgusers.conflicts(db),
            "cliniccards_holati": "ko'chirilmagan" if not cc else f"{len(cc)} xodim"}


def _table_notes() -> dict:
    from db import SCHEMA
    return {m.group(1): m.group(2).strip()
            for m in _re.finditer(r"CREATE TABLE IF NOT EXISTS (\w+)\s*\([^\n]*?--\s*([^\n]*)", SCHEMA)}


def app_schema(db: DB) -> dict:
    notes = _table_notes()
    tables = []
    for t in db.q("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"):
        name = t["name"]
        cols = db.q(f'PRAGMA table_info("{name}")')
        tables.append({"jadval": name, "izoh": notes.get(name) or None,
                       "qatorlar": db.one(f'SELECT COUNT(*) AS n FROM "{name}"')["n"],
                       "ustunlar": [f"{c['name']} {c['type']}".strip() + (" (yashirin)" if YASHIRIN.search(c["name"]) else "")
                                    for c in cols]})
    return {"jadvallar": tables,
            "izoh": "«yashirin» ustunlar (token, parol va h.k.) dastur_sorov natijasida doim bo'sh (NULL) qaytadi."}


def _mask_row(row: list) -> list:
    """meta kabi kalit-qiymat jadvallari: qatorda maxfiy nomli kalit bo'lsa (davomat_kalit, ..._token), qiymati yashiriladi."""
    names = [v for v in row if isinstance(v, str) and _re.fullmatch(r"[A-Za-z0-9_.\-]{2,64}", v) and YASHIRIN.search(v)]
    if not names:
        return row
    keep = row.index(names[0])
    return [v if (i == keep or not isinstance(v, str)) else None for i, v in enumerate(row)]


def app_select(db: DB, sql: str) -> dict:
    """Dastur bazasiga faqat SELECT: alohida faqat-o'qish ulanishi, authorizer, 5 soniya, 500 qator, maxfiy ustunlar NULL."""
    sql = str(sql or "").strip().rstrip(";").strip()
    if not _re.match(r"(?is)^(select|with)\b", sql):
        raise WriteError("Faqat SELECT (yoki WITH ... SELECT) so'rovi")
    allowed = {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION}
    if hasattr(sqlite3, "SQLITE_RECURSIVE"):
        allowed.add(sqlite3.SQLITE_RECURSIVE)

    def authorizer(action, arg1, arg2, *_):
        if action == sqlite3.SQLITE_READ and str(arg1 or "").lower() == "maxfiy":
            return sqlite3.SQLITE_IGNORE      # maxfiy kalitlar jadvali — hech qachon
        if action == sqlite3.SQLITE_READ and arg2 and YASHIRIN.search(arg2):
            return sqlite3.SQLITE_IGNORE      # maxfiy ustun — qiymat o'rniga NULL
        if action == sqlite3.SQLITE_FUNCTION and str(arg2 or "").lower() in ("load_extension", "readfile", "writefile"):
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK if action in allowed else sqlite3.SQLITE_DENY

    shared = getattr(db, "path", ":memory:") == ":memory:"
    conn = db.conn if shared else sqlite3.connect(f"file:{db.path}?mode=ro", uri=True, timeout=5)
    if shared:
        db.lock.acquire()
    deadline = time.monotonic() + SQL_TIMEOUT
    try:
        conn.execute("PRAGMA query_only = ON")
        conn.set_authorizer(authorizer)
        conn.set_progress_handler(lambda: 1 if time.monotonic() > deadline else 0, 10_000)
        try:
            cur = conn.execute(sql)
            rows = cur.fetchmany(MAX_ROWS + 1)
        except sqlite3.OperationalError as e:
            if "interrupted" in str(e):
                raise WriteError(f"So'rov {SQL_TIMEOUT:g} soniyadan oshdi — soddaroq so'rov yozing")
            raise WriteError(f"SQL xato: {e}")
        except (sqlite3.DatabaseError, sqlite3.Warning, ValueError) as e:
            raise WriteError(f"SQL xato: {e}")
        cols = [d[0] for d in cur.description or []]
        return {"ustunlar": cols, "qatorlar": [_mask_row([f"<{len(v)} bayt>" if isinstance(v, bytes) else v for v in r])
                                                for r in rows[:MAX_ROWS]], "soni": min(len(rows), MAX_ROWS),
                "kesildi": len(rows) > MAX_ROWS}
    finally:
        conn.set_authorizer(None)
        conn.set_progress_handler(None, 0)
        if shared:
            conn.execute("PRAGMA query_only = OFF")
            db.lock.release()
        else:
            conn.close()
