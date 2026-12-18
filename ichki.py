"""Claude (MCP) uchun ichki API va cheklangan yozish amallari.

MCP serverda Cliniccards tokeni ham, bu dasturning bazasiga yozish huquqi ham yo'q. U faqat shu yerdagi
quyidagi aniq amallarni chaqira oladi (127.0.0.1 orqali, maxfiy ICHKI_KALIT bilan):

    GET  /ichki/bot-xabarlari   — o'qish
    GET  /ichki/jurnal          — o'qish
    POST /ichki/tushum-tasdiq   — kunlik tushumni tasdiqlash (faqat tushum_tasdiqlari jadvaliga)
    POST /ichki/qabul-holati    — qabulni «keldi»/«kelmadi» deb belgilash (bu yerda va Cliniccards'da)

Umumiy SQL yoki boshqa yozish yo'q. Har bir yozish yozuv_jurnali ga tushadi; bekor qilish faqat veb-sahifadan
(Sozlamalar → Claude yozuvlari), Claude'ning o'zi bekor qila olmaydi.
"""
from __future__ import annotations

import hmac
import html
import json
import os
import sqlite3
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


def link_staff(db: DB, tg_id: int, staff_id: str) -> None:
    if not staff_id:
        db.run("DELETE FROM tg_staff WHERE tg_id=?", (tg_id,))
        return
    name = next((s["full_name"] for s in staff_list() if s["id"] == staff_id), "")
    db.run("INSERT OR REPLACE INTO tg_staff(tg_id, staff_id, staff_ism, avto, created_at) VALUES(?,?,?,0,?)",
           (tg_id, staff_id, name, now()))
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
    if not j or j["amal"] not in ("tushum_tasdiq", "qabul_holati"):
        raise WriteError("Bunday yozuv yo'q")
    if j["bekor_qilingan"]:
        raise WriteError("Bu yozuv allaqachon bekor qilingan")
    note = ""
    if j["amal"] == "tushum_tasdiq":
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
    rows = db.q("SELECT * FROM bot_xabarlari WHERE substr(vaqt,1,10) BETWEEN ? AND ? ORDER BY vaqt",
                (a.isoformat(), b.isoformat()))
    if tur:
        if tur not in TURLAR:
            raise WriteError(f"Tur: {', '.join(TURLAR)}")
        rows = [r for r in rows if r["tur"] == tur]
    if xodim:
        w = norm(xodim)
        rows = [r for r in rows if w in norm(f"{r['xodim']} {r['staff_ism']} {r['tg_ism']}") or w == str(r["tg_id"])]
    daily: dict = {}
    for r in rows:
        who = r["staff_ism"] or r["xodim"] or r["tg_ism"] or str(r["tg_id"])
        d = daily.setdefault(r["vaqt"][:10], {})
        x = d.setdefault(who, {"xabarlar": 0, "tushum_xabarlari": 0, "aytilgan_tushum": 0.0})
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


# --- ichki API himoyasi -----------------------------------------------------------------
def check_internal(request: Request) -> None:
    """Faqat shu serverning o'zidan (nginx orqali emas) va to'g'ri kalit bilan."""
    key = os.environ.get("ICHKI_KALIT", "")
    got = request.headers.get("x-ichki-kalit", "")
    host = request.client.host if request.client else ""
    if (len(key) < 32 or not hmac.compare_digest(key, got) or host not in ("127.0.0.1", "::1")
            or "x-forwarded-for" in request.headers or "x-real-ip" in request.headers):
        raise HTTPException(404)
