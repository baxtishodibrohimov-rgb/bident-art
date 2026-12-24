"""Barmoq izi davomati: klinika kompyuteridagi «Bident davomat» agenti ZKTeco qurilmasidan yozuvlarni olib shu yerga yuboradi.

Agent (davomat_agent/) har necha daqiqada qurilmadan foydalanuvchilar va yozuvlarni oladi va
POST /davomat-qurilma/yuborish ga yuboradi (sarlavha: X-Davomat-Kalit). Bir yozuv ikki marta saqlanmaydi
(serial + user_id + vaqt). Qurilmadagi raqam saytda xodimga bog'lanadi. Bot davomati o'zgartirilmaydi —
barmoq izi yonma-yon ko'rsatiladi, farqi ko'rinadi.
"""
from __future__ import annotations

import hmac
import re
import secrets
from datetime import date, datetime, timedelta

from db import DB, now

KEY = "davomat_kalit"
_TS = re.compile(r"^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(:\d{2})?$")


def _get(db: DB) -> str:
    row = db.one("SELECT qiymat FROM maxfiy WHERE kalit=?", (KEY,))
    if row:
        return row["qiymat"]
    old = db.meta(KEY)                     # eski joyi (meta) — maxfiy jadvalga ko'chiriladi
    if old:
        _set(db, old)
        db.run("DELETE FROM meta WHERE key=?", (KEY,))
    return old or ""


def _set(db: DB, t: str) -> None:
    db.run("INSERT INTO maxfiy(kalit, qiymat) VALUES(?,?) ON CONFLICT(kalit) DO UPDATE SET qiymat=excluded.qiymat", (KEY, t))


def token(db: DB) -> str:
    t = _get(db)
    if not t:
        t = secrets.token_urlsafe(24)
        _set(db, t)
    return t


def new_token(db: DB) -> str:
    t = secrets.token_urlsafe(24)
    _set(db, t)
    return t


def check_token(db: DB, given: str) -> bool:
    t = _get(db)
    return bool(t and given and hmac.compare_digest(t, given))


def receive(db: DB, data: dict) -> dict:
    """Agent yuborgani: {serial, qurilma:{...}, users:[{user_id,name,privilege}], logs:[{user_id,vaqt,status,punch}]}"""
    serial = str(data.get("serial") or "").strip()[:64]
    if not serial:
        raise ValueError("serial yo'q")
    logs = data.get("logs") or []
    users = data.get("users")
    if not isinstance(logs, list) or len(logs) > 20000:
        raise ValueError("logs ro'yxati noto'g'ri")
    new = dup = bad = 0
    t = now()
    off = clock_offset(t, (data.get("qurilma") or {}).get("soat"))
    if off is not None:
        db.set_meta("davomat_farq", str(off))
    off = int(db.meta("davomat_farq") or 0)
    if not db.meta("davomat_boshi"):           # xabarlar shu paytdan boshlanadi (eski yozuvlar hisoblanmaydi)
        db.set_meta("davomat_boshi", t)
    with db.tx():
        if isinstance(users, list):
            for u in users[:5000]:
                uid = str(u.get("user_id") or "").strip()[:32]
                if not uid:
                    continue
                db.conn.execute("""INSERT INTO qurilma_users(serial, user_id, name, privilege, updated_at) VALUES(?,?,?,?,?)
                                   ON CONFLICT(serial, user_id) DO UPDATE SET name=excluded.name,
                                   privilege=excluded.privilege, updated_at=excluded.updated_at""",
                                (serial, uid, str(u.get("name") or "")[:64], int(u.get("privilege") or 0), t))
        for x in logs:
            uid, vaqt = str(x.get("user_id") or "").strip()[:32], str(x.get("vaqt") or "").strip()[:19].replace("T", " ")
            if not uid or not _TS.match(vaqt):
                bad += 1
                continue
            if len(vaqt) == 16:
                vaqt += ":00"
            real = (datetime.fromisoformat(vaqt) + timedelta(seconds=off)).strftime("%Y-%m-%d %H:%M:%S")
            cur = db.conn.execute("INSERT OR IGNORE INTO qurilma_loglari(serial, user_id, vaqt, real_vaqt, status, punch, "
                                  "keldi_at) VALUES(?,?,?,?,?,?,?)",
                                  (serial, uid, vaqt, real, _int(x.get("status")), _int(x.get("punch")), t))
            if cur.rowcount:
                new += 1
            else:
                dup += 1
    db.set_meta("davomat_oxirgi_aloqa", t)
    db.set_meta("davomat_qurilma", " · ".join(str(v) for v in [serial] + [
        f"{k}: {v}" for k, v in (data.get("qurilma") or {}).items() if v not in (None, "")][:6])[:300])
    if data.get("xato"):
        db.set_meta("davomat_agent_xato", f"{t} {str(data.get('xato'))[:300]}")
    else:
        db.set_meta("davomat_agent_xato", "")
    last = db.one("SELECT max(vaqt) v FROM qurilma_loglari WHERE serial=?", (serial,))["v"]
    return {"ok": True, "yangi": new, "takror": dup, "xato": bad, "oxirgi": last}


def clock_offset(server_now: str, device_now) -> int | None:
    """Qurilma soati noto'g'ri bo'lsa: haqiqiy vaqt − qurilma vaqti (soniya, daqiqaga yaxlitlangan). 2 daqiqagacha — 0."""
    try:
        d = (datetime.fromisoformat(server_now) - datetime.fromisoformat(str(device_now))).total_seconds()
    except (TypeError, ValueError):
        return None
    return 0 if abs(d) < 120 else int(round(d / 60) * 60)


def notify(db: DB, send) -> int:
    """Hozircha: har bir barmoq izi → guruhga «ketdi» (foydalanuvchi aytgandek). Eski yozuvlar va 2 daqiqa ichidagi
    takror bosish yuborilmaydi. send(text) — guruhga yuborish (guruh ulanmagan bo'lsa False)."""
    boshi = db.meta("davomat_boshi") or now()
    cutoff = (datetime.fromisoformat(now()) - timedelta(hours=3)).strftime("%Y-%m-%d %H:%M:%S")
    rows = db.q("""SELECT l.*, COALESCE(w.full_name, NULLIF(u.name,''), '№' || l.user_id) AS kim
                   FROM qurilma_loglari l LEFT JOIN qurilma_users u ON u.serial=l.serial AND u.user_id=l.user_id
                   LEFT JOIN workers w ON w.id=u.worker_id WHERE l.xabar=0 ORDER BY l.real_vaqt""")
    sent = 0
    for r in rows:
        rv = r["real_vaqt"] or r["vaqt"]
        prev = db.one("""SELECT 1 FROM qurilma_loglari WHERE serial=? AND user_id=? AND id<>? AND xabar=1
                         AND real_vaqt BETWEEN datetime(?, '-2 minutes') AND ?""", (r["serial"], r["user_id"], r["id"], rv, rv))
        if not r["real_vaqt"] or rv < boshi or rv < cutoff or prev:
            db.run("UPDATE qurilma_loglari SET xabar=2 WHERE id=?", (r["id"],))
            continue
        if send(f"🚪 {r['kim']} ketdi — {rv[11:16]}") is False:
            return sent                      # guruh ulanmagan: keyin yuboriladi
        db.run("UPDATE qurilma_loglari SET xabar=1 WHERE id=?", (r["id"],))
        sent += 1
    return sent


def _int(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def link(db: DB, serial: str, user_id: str, worker_id: int | None) -> None:
    db.run("UPDATE qurilma_users SET worker_id=? WHERE serial=? AND user_id=?", (worker_id, serial, user_id))


def users(db: DB) -> list:
    return db.q("""SELECT u.*, w.full_name, (SELECT max(vaqt) FROM qurilma_loglari l WHERE l.serial=u.serial
                   AND l.user_id=u.user_id) AS oxirgi FROM qurilma_users u LEFT JOIN workers w ON w.id=u.worker_id
                   ORDER BY CAST(u.user_id AS INTEGER), u.user_id""")


def days(db: DB, dan: str, gacha: str) -> list[dict]:
    """Har kun × xodim: birinchi va oxirgi barmoq izi, bot davomati bilan solishtirish."""
    v = "COALESCE(l.real_vaqt, l.vaqt)"
    rows = db.q(f"""SELECT substr({v},1,10) AS kun, COALESCE(u.worker_id, -1) AS wid, l.user_id, u.name,
                          w.full_name, min({v}) AS kirdi, max({v}) AS chiqdi, count(*) AS n
                   FROM qurilma_loglari l LEFT JOIN qurilma_users u ON u.serial=l.serial AND u.user_id=l.user_id
                   LEFT JOIN workers w ON w.id=u.worker_id
                   WHERE substr({v},1,10) BETWEEN ? AND ? GROUP BY kun, l.serial, l.user_id ORDER BY kun DESC, kirdi""",
                (dan, gacha))
    bot = {(a["day"], a["worker_id"]) for a in db.q("SELECT day, worker_id FROM attendance WHERE day BETWEEN ? AND ?",
                                                     (dan, gacha))}
    out = []
    for r in rows:
        d = dict(r)
        d["soat"] = _hours(d["kirdi"], d["chiqdi"])
        d["botda"] = (d["kun"], d["wid"]) in bot if d["wid"] != -1 else None
        out.append(d)
    seen = {(d["kun"], d["wid"]) for d in out}
    for k, wid in sorted(bot - seen, reverse=True):   # botda «keldi», barmoq izi yo'q
        w = db.one("SELECT full_name FROM workers WHERE id=?", (wid,))
        if db.one("SELECT 1 FROM qurilma_users WHERE worker_id=?", (wid,)):
            out.append({"kun": k, "wid": wid, "full_name": w["full_name"] if w else wid, "user_id": "", "name": "",
                        "kirdi": None, "chiqdi": None, "n": 0, "soat": None, "botda": True})
    out.sort(key=lambda d: (d["kun"], d["kirdi"] or "99"), reverse=False)
    out.sort(key=lambda d: d["kun"], reverse=True)
    return out


def _hours(a: str | None, b: str | None) -> float | None:
    try:
        return round((datetime.fromisoformat(b) - datetime.fromisoformat(a)).total_seconds() / 3600, 1)
    except (TypeError, ValueError):
        return None


def status(db: DB) -> dict:
    last = db.meta("davomat_oxirgi_aloqa") or ""
    stale = True
    try:
        stale = datetime.fromisoformat(last) < datetime.fromisoformat(now()) - timedelta(minutes=30)
    except ValueError:
        pass
    return {"oxirgi": last, "eski": stale, "qurilma": db.meta("davomat_qurilma") or "",
            "farq": int(db.meta("davomat_farq") or 0), "guruh": (db.meta("davomat_guruh_nomi") or "ulangan") if db.meta("davomat_guruh") else "",
            "xato": db.meta("davomat_agent_xato") or "",
            "jami": db.one("SELECT count(*) n FROM qurilma_loglari")["n"]}


def config_ini(db: DB, url: str) -> str:
    return f"""; Bident davomat agenti sozlamalari. Bu faylni hech kimga yubormang (ichida maxfiy kalit bor).
[qurilma]
; qurilmaning IP manzili (LAN kabel: 192.168.2.201)
ip = 192.168.2.201
port = 4370
; avto: avval TCP, bo'lmasa UDP. Yoki: tcp / udp
protokol = avto
; qurilmadagi Comm Key (odatda 0)
parol = 0
timeout = 10

[server]
url = {url.rstrip('/')}
kalit = {token(db)}

[ish]
; necha daqiqada bir qurilmadan o'qiladi
har_daqiqa = 5
"""
