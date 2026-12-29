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


GURUHLAR = ("Shifokor", "Hamshira", "Shogird", "Texnik")
HISOB_BOSHI = "2026-12-27"   # shu kundan oldingi barmoq izlari (qurilma xotirasidagi eski loglar) hisobga olinmaydi
SHTRAF_MAX_DAQ = 20          # kechikish shtrafi shu daqiqagacha hisoblanadi, keyin oshmaydi


def boshi(db: DB) -> str:
    return db.meta("davomat_hisob_boshi") or HISOB_BOSHI
TAKROR_DAQ = 2          # shu daqiqa ichidagi qayta bosish — bitta


def _hm(v: str | None) -> str | None:
    v = (v or "").strip()
    return v if re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", v) else None


def fine_amount(minutes: int, summa: int, birlik: str) -> int:
    """Kechikish shtrafi: daqiqasiga yoki soatiga (soat bo'lsa — kechikkan daqiqalarga mutanosib).
    Faqat birinchi SHTRAF_MAX_DAQ daqiqa uchun (masalan 1000 so'm/daq → eng ko'pi 20 000)."""
    if minutes <= 0 or summa <= 0:
        return 0
    minutes = min(minutes, SHTRAF_MAX_DAQ)
    return int(minutes * summa) if birlik != "soat" else int(round(minutes * summa / 60))


def qarz(db: DB, serial: str, user_id: str) -> int:
    return db.one("SELECT COALESCE(sum(summa),0) s FROM davomat_shtraf WHERE serial=? AND user_id=? AND tolandi=0",
                  (serial, user_id))["s"]


def som(n) -> str:
    return f"{int(n or 0):,}".replace(",", " ") + " so'm"


def retag(db: DB, since: str) -> int:
    """Shu kundan boshlab keldi/ketdi belgisini qayta qo'yadi: har kunda (tuzatilgan vaqt bo'yicha) navbatma-navbat
    1-keldi, 2-ketdi, ... (takror bosishlar — tur bo'sh — tegilmaydi). O'zgargan yozuvlar soni."""
    n = 0
    last: dict = {}
    for r in db.q("""SELECT id, serial, user_id, real_vaqt, tur FROM qurilma_loglari WHERE tur IS NOT NULL
                     AND substr(real_vaqt,1,10) >= ? ORDER BY real_vaqt, id""", (since,)):
        k = (r["serial"], r["user_id"], r["real_vaqt"][:10])
        i = last.get(k, 0)
        last[k] = i + 1
        tur = "ketdi" if i % 2 == 1 else "keldi"
        if tur != r["tur"]:
            db.run("UPDATE qurilma_loglari SET tur=? WHERE id=?", (tur, r["id"]))
            n += 1
    return n


def notify(db: DB, send, send_to=None) -> int:
    """Yangi barmoq izlarini ishlaydi. Bir kundagi izlar navbatma-navbat: 1-keldi, 2-ketdi, 3-keldi, ...
    (2 daqiqa ichidagi takror bosish — bitta). Kunning birinchi kelishi belgilangan vaqtdan kech bo'lsa — shtraf.
    Belgilangan ketish vaqtidan oldin «ketdi» bo'lsa — xabar. Qurilma soati noto'g'ri (farq bor) bo'lsa — keldi/ketdi
    tuzatilgan vaqt kuni bo'yicha aniqlanadi, lekin shtraf va erta ketish hisoblanmaydi. Eski (3 soatdan oldingi) izlar hisobga olinadi, lekin guruhga
    yuborilmaydi. send(text) — guruhga yuborish; send_to(chat_id, text) — xodimning o'ziga («Siz bugun ... keldingiz»)."""
    boshi = max(db.meta("davomat_boshi") or now(), globals()["boshi"](db) + " 00:00:00")
    cutoff = (datetime.fromisoformat(now()) - timedelta(hours=3)).strftime("%Y-%m-%d %H:%M:%S")
    toza = int(db.meta("davomat_farq") or 0) == 0
    if not db.meta("davomat_tur_v2"):            # soat noto'g'ri paytida hammasi «ketdi» bo'lib qolgan edi — tuzatish
        retag(db, globals()["boshi"](db))
        db.set_meta("davomat_tur_v2", now())
    rows = db.q("""SELECT l.*, COALESCE(NULLIF(u.name,''), w.full_name, '№' || l.user_id) AS kim, u.kelish, u.ketish,
                          u.shtraf_summa, u.shtraf_birlik
                   FROM qurilma_loglari l LEFT JOIN qurilma_users u ON u.serial=l.serial AND u.user_id=l.user_id
                   LEFT JOIN workers w ON w.id=u.worker_id WHERE l.xabar=0 ORDER BY l.real_vaqt, l.id""")
    sent = 0
    for r in rows:
        rv = r["real_vaqt"]
        if not rv or rv < boshi:
            db.run("UPDATE qurilma_loglari SET xabar=2 WHERE id=?", (r["id"],))
            continue
        prev = db.one(f"""SELECT 1 FROM qurilma_loglari WHERE serial=? AND user_id=? AND id<>? AND tur IS NOT NULL
                          AND real_vaqt BETWEEN datetime(?, '-{TAKROR_DAQ} minutes') AND ?""",
                      (r["serial"], r["user_id"], r["id"], rv, rv))
        if prev:
            db.run("UPDATE qurilma_loglari SET xabar=2 WHERE id=?", (r["id"],))
            continue
        kun, hm = rv[:10], rv[11:16]
        n = db.one("""SELECT count(*) n FROM qurilma_loglari WHERE serial=? AND user_id=? AND tur IS NOT NULL
                      AND substr(real_vaqt,1,10)=?""", (r["serial"], r["user_id"], kun))["n"]
        tur = "ketdi" if n % 2 == 1 else "keldi"     # haqiqiy (tuzatilgan) kun bo'yicha navbatma-navbat
        db.run("UPDATE qurilma_loglari SET tur=?, xabar=1 WHERE id=?", (tur, r["id"]))
        text = None
        if not toza:                                # qurilma soati noto'g'ri — shtraf/erta ketish hisoblanmaydi
            text = f"✅ {r['kim']} keldi — {hm}" if tur == "keldi" else f"🚪 {r['kim']} ketdi — {hm}"
        elif tur == "keldi":
            text = f"✅ {r['kim']} keldi — {hm}"
            kerak = _hm(r["kelish"])
            if n == 0 and kerak and hm > kerak:
                daq = int((datetime.fromisoformat(rv) - datetime.fromisoformat(f"{kun} {kerak}:00")).total_seconds() // 60)
                summa = fine_amount(daq, r["shtraf_summa"] or 0, r["shtraf_birlik"] or "daqiqa")
                if daq > 0:
                    db.run("""INSERT OR IGNORE INTO davomat_shtraf(serial, user_id, kun, kerak, keldi, daqiqa, summa)
                              VALUES(?,?,?,?,?,?,?)""", (r["serial"], r["user_id"], kun, kerak, hm, daq, summa))
                    text = f"⏰ {r['kim']} {daq} daqiqa kech qoldi: {kerak} da kelish kerak edi, {hm} da keldi."
                    if summa:
                        text += f" Shtraf {som(summa)}" + (f" (shtraf {SHTRAF_MAX_DAQ} daqiqagacha hisoblanadi)." if daq > SHTRAF_MAX_DAQ else ".")
        else:
            text = f"🚪 {r['kim']} ketdi — {hm}"
            kerak = _hm(r["ketish"])
            if kerak and hm < kerak:
                text = f"⚠️ {r['kim']} chiqib ketdi — {hm}. Ish vaqti {kerak} gacha edi."
        if tur == "keldi" and n == 0 and send_to and rv >= cutoff:   # kunning birinchi kelishi — xodimning o'ziga
            import kunlik_xulosa
            chat = kunlik_xulosa.chat_of(db, r["serial"], r["user_id"])
            if chat:
                f = db.one("SELECT daqiqa, summa FROM davomat_shtraf WHERE serial=? AND user_id=? AND kun=?",
                           (r["serial"], r["user_id"], kun))
                msg = f"✅ Siz bugun soat {hm} da keldingiz."
                if f:
                    msg += f" {f['daqiqa']} daqiqa kech qoldingiz" + (f", shtraf {som(f['summa'])}." if f["summa"] else ".")
                try:
                    send_to(chat, msg)
                except Exception:
                    pass
        if text and rv >= cutoff and send(text) is not False:
            sent += 1
    return sent


def pairs(punches: list[str]) -> tuple[float, bool]:
    """Navbatma-navbat juftlar bo'yicha ishlangan soat; toq qolsa — oxirgi «ketdi» yo'q."""
    sec = 0.0
    for i in range(0, len(punches) - 1, 2):
        sec += (datetime.fromisoformat(punches[i + 1]) - datetime.fromisoformat(punches[i])).total_seconds()
    return round(sec / 3600, 1), len(punches) % 2 == 1


def day_report(db: DB, kun: str) -> str:
    """Kunlik guruh xulosasi: har xodim — kelgan vaqti, ketgan vaqti (yoki «hali klinikada»), kechikish jarimasi."""
    rows = db.q("""SELECT l.serial, l.user_id, COALESCE(NULLIF(u.name,''), '№' || l.user_id) kim, u.guruh,
                          group_concat(l.real_vaqt, '|') izlar
                   FROM (SELECT * FROM qurilma_loglari WHERE tur IS NOT NULL AND substr(real_vaqt,1,10)=? ORDER BY real_vaqt) l
                   LEFT JOIN qurilma_users u ON u.serial=l.serial AND u.user_id=l.user_id
                   GROUP BY l.serial, l.user_id ORDER BY CASE u.guruh WHEN 'Shifokor' THEN 1 WHEN 'Hamshira' THEN 2
                   WHEN 'Shogird' THEN 3 WHEN 'Texnik' THEN 4 ELSE 5 END, kim""", (kun,))
    if not rows:
        return f"📋 Davomat {kun[8:10]}.{kun[5:7]}.{kun[:4]}: barmoq izi yozuvi yo'q."
    lines = [f"📋 Davomat — {kun[8:10]}.{kun[5:7]}.{kun[:4]}"]
    for r in rows:
        iz = sorted(r["izlar"].split("|"))
        toq = len(iz) % 2 == 1
        t = f"• {r['kim']}: keldi {iz[0][11:16]}, " + ("hali klinikada" if toq else f"ketdi {iz[-1][11:16]}")
        f = db.one("SELECT daqiqa, summa FROM davomat_shtraf WHERE serial=? AND user_id=? AND kun=?",
                   (r["serial"], r["user_id"], kun))
        if f:
            t += f" — ⏰ {f['daqiqa']} daq kech" + (f", jarima {som(f['summa'])}" if f["summa"] else "")
        lines.append(t)
    keldi = {(r["serial"], r["user_id"]) for r in rows}
    yoq = [u["name"] or "№" + u["user_id"] for u in db.q("SELECT * FROM qurilma_users WHERE kelish IS NOT NULL AND kelish<>''")
           if (u["serial"], u["user_id"]) not in keldi]
    if yoq:
        lines.append("❌ Kelmadi: " + ", ".join(yoq))
    return "\n".join(lines)


def save_staff(db: DB, form: dict) -> int:
    """Sahifadagi jadval: u::serial::user_id::maydon → qiymat."""
    n = 0
    data: dict = {}
    for k, v in form.items():
        parts = str(k).split("::")
        if len(parts) == 4 and parts[0] == "u":
            data.setdefault((parts[1], parts[2]), {})[parts[3]] = str(v).strip()
    for (serial, uid), d in data.items():
        try:
            summa = max(0, int(re.sub(r"\D", "", d.get("summa", "")) or 0))
        except ValueError:
            summa = 0
        db.run("""UPDATE qurilma_users SET guruh=?, kelish=?, ketish=?, shtraf_summa=?, shtraf_birlik=?
                  WHERE serial=? AND user_id=?""",
               (d.get("guruh") if d.get("guruh") in GURUHLAR else None, _hm(d.get("kelish")), _hm(d.get("ketish")),
                summa, "soat" if d.get("birlik") == "soat" else "daqiqa", serial, uid))
        if "oylik_turi" in d:              # Sozlamalar → Xodimlar
            try:
                fiks = max(0, int(re.sub(r"\D", "", d.get("fiks", "")) or 0))
            except ValueError:
                fiks = 0
            pid = d.get("person", "")
            db.run("UPDATE qurilma_users SET oylik_turi=?, fiks_oylik=?, kontragent=?, person_id=? WHERE serial=? AND user_id=?",
                   (d["oylik_turi"] if d["oylik_turi"] in ("foiz", "fiks") else None, fiks,
                    (d.get("kontragent") or "").strip()[:120] or None, int(pid) if pid.isdigit() else None, serial, uid))
        if "worker" in d:                   # bot davomati bilan solishtirish (ixtiyoriy)
            wid = d["worker"]
            db.run("UPDATE qurilma_users SET worker_id=? WHERE serial=? AND user_id=?",
                   (int(wid) if wid.isdigit() else None, serial, uid))
        n += 1
    return n


def fines(db: DB) -> list:
    return db.q("""SELECT f.*, COALESCE(NULLIF(u.name,''), '№' || f.user_id) kim FROM davomat_shtraf f
                   LEFT JOIN qurilma_users u ON u.serial=f.serial AND u.user_id=f.user_id ORDER BY f.kun DESC, kim""")


def debts(db: DB) -> list:
    return db.q("""SELECT f.serial, f.user_id, COALESCE(NULLIF(u.name,''), '№' || f.user_id) kim, u.guruh,
                          sum(CASE WHEN tolandi=0 THEN summa ELSE 0 END) qarz,
                          sum(CASE WHEN tolandi=1 THEN summa ELSE 0 END) tolangan, count(*) n
                   FROM davomat_shtraf f LEFT JOIN qurilma_users u ON u.serial=f.serial AND u.user_id=f.user_id
                   GROUP BY f.serial, f.user_id ORDER BY qarz DESC""")


def set_paid(db: DB, fid: int, paid: bool) -> None:
    db.run("UPDATE davomat_shtraf SET tolandi=?, tolandi_at=? WHERE id=?", (1 if paid else 0, now() if paid else None, fid))


def _int(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def link(db: DB, serial: str, user_id: str, worker_id: int | None) -> None:
    db.run("UPDATE qurilma_users SET worker_id=? WHERE serial=? AND user_id=?", (worker_id, serial, user_id))


def users(db: DB) -> list:
    return db.q("""SELECT u.*, w.full_name, (SELECT max(COALESCE(real_vaqt, vaqt)) FROM qurilma_loglari l WHERE l.serial=u.serial
                   AND l.user_id=u.user_id) AS oxirgi FROM qurilma_users u LEFT JOIN workers w ON w.id=u.worker_id
                   ORDER BY CAST(u.user_id AS INTEGER), u.user_id""")


def days(db: DB, dan: str, gacha: str) -> list[dict]:
    """Har kun × xodim: birinchi va oxirgi barmoq izi, bot davomati bilan solishtirish."""
    dan = max(dan, boshi(db))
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


def grid(db: DB, oy: str, dan: str | None = None, gacha: str | None = None) -> dict:
    """Davomat grafigi: oy (YYYY-MM) yoki dan–gacha davri × xodim — har kuni kelgan/ketgan vaqti, ishlagan soati,
    kechikish va jarimasi; fiks oylikli xodimga kelgan har kun uchun kunlik oyligi (faqat dasturda, hech qayerga yozilmaydi).
    Izlar navbatma-navbat juftlanadi, 2 daqiqa ichidagi takror bosish tashlanadi. HISOB_BOSHI dan oldingi izlar yo'q."""
    import calendar
    if dan and gacha:
        a, b = date.fromisoformat(dan), date.fromisoformat(gacha)
        if b < a:
            a, b = b, a
        b = min(b, a + timedelta(days=92))
    else:
        y, m = int(oy[:4]), int(oy[5:7])
        a, b = date(y, m, 1), date(y, m, calendar.monthrange(y, m)[1])
    kunlar = [a + timedelta(days=i) for i in range((b - a).days + 1)]
    lo = max(a.isoformat(), boshi(db))
    v = "COALESCE(real_vaqt, vaqt)"
    punches: dict = {}
    for r in db.q(f"SELECT serial, user_id, {v} t FROM qurilma_loglari WHERE substr({v},1,10) BETWEEN ? AND ? ORDER BY t",
                  (lo, b.isoformat())):
        lst = punches.setdefault((r["serial"], r["user_id"]), {}).setdefault(r["t"][:10], [])
        if lst and (datetime.fromisoformat(r["t"]) - datetime.fromisoformat(lst[-1])).total_seconds() < TAKROR_DAQ * 60:
            continue
        lst.append(r["t"])
    fines_m = {(f["serial"], f["user_id"], f["kun"]): f for f in
               db.q("SELECT * FROM davomat_shtraf WHERE kun BETWEEN ? AND ?", (lo, b.isoformat()))}
    rows = []
    for u in ordered_users(db):
        k = (u["serial"], u["user_id"])
        per = punches.get(k, {})
        if not per and not u["guruh"]:
            continue
        fiks = (u["fiks_oylik"] or 0) if u["oylik_turi"] == "fiks" else 0
        cells, jami_soat, kech, jarima, oylik = [], 0.0, 0, 0, 0.0
        for d in kunlar:
            iz = per.get(d.isoformat(), [])
            f = fines_m.get((u["serial"], u["user_id"], d.isoformat()))
            if not iz:
                cells.append(None)
                continue
            soat, toq = pairs(iz)
            jami_soat += soat
            kerak = _hm(u["kelish"])
            late = f["daqiqa"] if f else (0 if not kerak or iz[0][11:16] <= kerak else None)
            if f:
                kech += 1
                jarima += f["summa"] or 0
            kunlik = round(fiks) if fiks else 0           # fiks_oylik — kunlik stavka
            oylik += kunlik
            cells.append({"keldi": iz[0][11:16], "ketdi": iz[-1][11:16] if len(iz) > 1 else "", "soat": soat,
                          "toq": toq, "n": len(iz), "kech": late, "shtraf": f["summa"] if f else 0, "kunlik": kunlik})
        rows.append({"serial": u["serial"], "user_id": u["user_id"], "kim": u["name"] or "№" + u["user_id"], "guruh": u["guruh"] or "", "kelish": u["kelish"] or "",
                     "ketish": u["ketish"] or "", "cells": cells, "kun": sum(1 for c in cells if c),
                     "soat": round(jami_soat, 1), "kech": kech, "jarima": jarima, "fiks": bool(fiks), "oylik": round(oylik),
                     "qarz": qarz(db, u["serial"], u["user_id"])})
    order = {g: i for i, g in enumerate(GURUHLAR)}
    rows.sort(key=lambda r: order.get(r["guruh"], len(GURUHLAR)))      # guruhlar bo'yicha (ichida — tartib)
    return {"kunlar": kunlar, "rows": rows, "bugun": now()[:10], "dan": a.isoformat(), "gacha": b.isoformat()}


def ordered_users(db: DB) -> list:
    """Davomat grafigidagi tartib: foydalanuvchi bergan tartib, keyin guruh va ism."""
    return db.q("SELECT * FROM qurilma_users ORDER BY tartib IS NULL, tartib, CASE guruh WHEN 'Shifokor' THEN 1 "
                "WHEN 'Hamshira' THEN 2 WHEN 'Shogird' THEN 3 WHEN 'Texnik' THEN 4 ELSE 5 END, name")


def move(db: DB, serial: str, user_id: str, where: str) -> None:
    """Xodimni grafikda yuqoriga / pastga / boshiga / oxiriga surish; butun tartib 1..N qilib saqlanadi."""
    lst = [(u["serial"], u["user_id"]) for u in ordered_users(db)]
    k = (serial, user_id)
    if k not in lst:
        return
    i = lst.index(k)
    lst.pop(i)
    j = {"up": i - 1, "down": i + 1, "top": 0, "end": len(lst)}.get(where, i)
    lst.insert(max(0, min(j, len(lst))), k)
    with db.tx():
        for n, (s_, u_) in enumerate(lst, 1):
            db.conn.execute("UPDATE qurilma_users SET tartib=? WHERE serial=? AND user_id=?", (n, s_, u_))


def work_days(y: int, m: int) -> int:
    """Oydagi ish kunlari: yakshanbadan tashqari hamma kun."""
    import calendar
    return sum(1 for d in range(1, calendar.monthrange(y, m)[1] + 1) if date(y, m, d).weekday() != 6)


def attended_days(db: DB, serial: str, user_id: str, a: str, b: str) -> list[str]:
    a = max(a, boshi(db))
    v = "COALESCE(real_vaqt, vaqt)"
    return [r["k"] for r in db.q(f"""SELECT DISTINCT substr({v},1,10) k FROM qurilma_loglari WHERE serial=? AND user_id=?
                                    AND substr({v},1,10) BETWEEN ? AND ? ORDER BY k""", (serial, user_id, a, b))]


def fixed_salary(db: DB, serial: str, user_id: str, a: str, b: str) -> dict:
    """Fiks oylik barmoq izi bo'yicha: kunlik stavka (qurilma_users.fiks_oylik) × kelgan kunlar. Kechikish jarimasi alohida ko'rsatiladi, oylikdan AYIRILMAYDI (hozircha)."""
    u = db.one("SELECT * FROM qurilma_users WHERE serial=? AND user_id=?", (serial, user_id))
    fiks = (u["fiks_oylik"] or 0) if u else 0
    days = attended_days(db, serial, user_id, a, b)
    hisob = float(fiks) * len(days)
    shtraf = db.one("SELECT COALESCE(sum(summa),0) s FROM davomat_shtraf WHERE serial=? AND user_id=? AND kun BETWEEN ? AND ?",
                    (serial, user_id, a, b))["s"]
    hisob = round(hisob)
    return {"fiks": fiks, "kelgan": len(days), "hisob": hisob, "shtraf": shtraf, "jami": hisob}

