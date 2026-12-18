"""Shifokor oyligi — Cliniccards ko'zgusi (mirror.db) bo'yicha. Veb-dastur ham, Claude (MCP) ham shuni ishlatadi.

Qoida:
1. Har bir to'lov o'sha kuni bemorni QABUL QILGAN shifokor hisobiga yoziladi (akt kimning nomiga ochilgani
   muhim emas). O'sha kuni bir nechta qabul bo'lsa — to'lovdan oldin boshlangan eng oxirgisi, bo'lmasa birinchisi.
   Bekor qilingan, ko'chirilgan va «kelmadi» qabullar hisobga olinmaydi.
2. O'sha kuni qabul bo'lmasa — bemor kartasidagi kurator hisobiga.
3. Shifokor ulushi = shu to'lovlarning foizi (doctor_percents; yo'q bo'lsa meta.foiz_standart, 25%).
4. Berilgan oylik = kassa harakatida (cash_flow) shifokorga — xodim yoki kontragent sifatida — chiqqan pul
   (SPENDING), undan qaytgani (MONEYBACK, bemorsiz) ayriladi.
5. Qoldiq = ulush − berilgan.
"""
from __future__ import annotations

import re
import sqlite3
from collections import defaultdict
from datetime import date, timedelta

SKIP_VISITS = ("CANCELLED", "MOVED", "DID_NOT_COME")

_CYR = dict(zip("абвгдезийклмнопрстуфхцчшщъыьэюяёўқғҳ",
                ["a", "b", "v", "g", "d", "e", "z", "i", "y", "k", "l", "m", "n", "o", "p", "r", "s", "t", "u", "f",
                 "h", "ts", "ch", "sh", "sh", "", "i", "", "e", "yu", "ya", "yo", "o", "q", "g", "h"]))
_CYR["ж"] = "j"


def norm(s: str | None) -> str:
    """Ismni solishtirish uchun: kirill → lotin, x/kh → h, tutuq belgisiz, qo'sh harflarsiz (Abdullatif = Абдулатиф)."""
    t = "".join(_CYR.get(ch, ch) for ch in str(s or "").lower())
    t = re.sub(r"['`ʻʼ‘’]", "", t).replace("kh", "h").replace("x", "h")
    t = re.sub(r"(.)\1+", r"\1", t)
    return " ".join(re.sub(r"[^a-z0-9 ]", " ", t).split())


def same_person(a: str | None, b: str | None) -> bool:
    """Ikki ism bitta odammi: familiya va ism (har biri birinchi 4 harfi bo'yicha) mos."""
    wa, wb = norm(a).split(), norm(b).split()
    if len(wa) < 2 or len(wb) < 2:
        return False
    pb = {w[:4] for w in wb}
    return wa[0][:4] in pb and wa[1][:4] in pb


def _rows(conn: sqlite3.Connection, sql: str, args=()) -> list[dict]:
    cur = conn.execute(sql, args)
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


def names(conn) -> dict[str, str]:
    """Xodimlar, kuratorlar va qabul qilgan shifokorlar: {id: ism}."""
    out = {r["curator_id"]: r["curator"] for r in _rows(
        conn, "SELECT DISTINCT curator_id, curator FROM patients WHERE curator_id IS NOT NULL")}
    out.update({r["doctor_id"]: r["doctor"] for r in _rows(
        conn, "SELECT DISTINCT doctor_id, doctor FROM visits WHERE doctor_id IS NOT NULL")})
    out.update({r["id"]: r["full_name"] for r in _rows(conn, "SELECT id, full_name FROM staff")})
    return out


def percent_of(conn) -> tuple[dict[str, float], float]:
    pct = {r["doctor_id"]: float(r["percent"]) for r in _rows(conn, "SELECT * FROM doctor_percents")}
    row = _rows(conn, "SELECT value FROM meta WHERE key='foiz_standart'")
    return pct, float(row[0]["value"]) if row and row[0]["value"] else 25.0


def attribute(conn, a: str, b: str) -> list[dict]:
    """Davrdagi to'lovlar, har biri kimning hisobiga yozilgani va nima asosda ('qabul' / 'kurator' / 'aniqlanmagan')."""
    pays = _rows(conn, """SELECT x.id, x.patient_id, x.date, x.amount, x.cash_desk, p.full_name AS patient,
                                 p.curator_id, p.curator
                          FROM payments x LEFT JOIN patients p ON p.id = x.patient_id
                          WHERE substr(x.date,1,10) BETWEEN ? AND ? ORDER BY x.date""", (a, b))
    marks = ",".join("?" * len(SKIP_VISITS))
    visits = defaultdict(list)
    for v in _rows(conn, f"""SELECT patient_id, substr(start,1,10) AS day, start, doctor_id, doctor FROM visits
                             WHERE substr(start,1,10) BETWEEN ? AND ? AND status NOT IN ({marks})
                             AND doctor_id IS NOT NULL ORDER BY start""", (a, b, *SKIP_VISITS)):
        visits[(v["patient_id"], v["day"])].append(v)
    out = []
    for p in pays:
        day = p["date"][:10]
        same_day = visits.get((p["patient_id"], day), [])
        if same_day:
            before = [v for v in same_day if v["start"] <= p["date"]]
            v = (before or same_day)[-1 if before else 0]
            doc, doc_name, basis = v["doctor_id"], v["doctor"], "qabul"
        elif p["curator_id"]:
            doc, doc_name, basis = p["curator_id"], p["curator"], "kurator"
        else:
            doc, doc_name, basis = None, "Aniqlanmagan", "aniqlanmagan"
        out.append({**p, "day": day, "doctor_id": doc, "doctor": doc_name, "asos": basis})
    return out


def payouts(conn, a: str, b: str, doctor_id: str, doctor_name: str) -> list[dict]:
    """Kassadan shu shifokorga chiqqan pul (xodim id si yoki kontragent/xodim ismi bo'yicha)."""
    out = []
    for r in _rows(conn, """SELECT * FROM cash_flow WHERE date BETWEEN ? AND ?
                            AND type IN ('SPENDING','MONEYBACK') ORDER BY date, id""", (a, b)):
        if r["type"] == "MONEYBACK" and (r["patient_id"] or r["patient"]):
            continue   # bemorga qaytarilgan pul — shifokorga emas
        if r["member_id"] == doctor_id or same_person(doctor_name, r["member"]) or same_person(doctor_name, r["supplier"]):
            r["summa"] = abs(r["amount"] or 0) * (-1 if r["type"] == "MONEYBACK" else 1)
            out.append(r)
    return out


def week_of(day: str) -> str:
    d = date.fromisoformat(day)
    a = d - timedelta(days=d.weekday())
    return f"{a.isoformat()}|{(a + timedelta(days=6)).isoformat()}"


def compute(conn, a: str, b: str, doctor_ids: list[str] | None = None) -> dict:
    """Davr bo'yicha hisob: {'doctors': [...], 'unassigned': {...}, 'payments': [...]}."""
    nm = names(conn)
    pct, default = percent_of(conn)
    pays = attribute(conn, a, b)
    by_doc: dict[str, list] = defaultdict(list)
    for p in pays:
        by_doc[p["doctor_id"] or ""].append(p)
    ids = doctor_ids if doctor_ids is not None else [d for d in by_doc if d]
    doctors = []
    for did in ids:
        name = nm.get(did, did)
        rows = by_doc.get(did, [])
        p = pct.get(did, default)
        given = payouts(conn, a, b, did, name)
        days: dict[str, dict] = {}
        for r in rows:
            d = days.setdefault(r["day"], {"tushum": 0.0, "ulush": 0.0, "berilgan": 0.0, "tolovlar": 0})
            d["tushum"] += r["amount"]
            d["tolovlar"] += 1
        for g in given:
            days.setdefault(g["date"], {"tushum": 0.0, "ulush": 0.0, "berilgan": 0.0, "tolovlar": 0})["berilgan"] += g["summa"]
        running = 0.0
        daily = []
        for day in sorted(days):
            d = days[day]
            d["ulush"] = round(d["tushum"] * p / 100, 2)
            running += d["ulush"] - d["berilgan"]
            daily.append({"kun": day, **d, "qoldiq": round(d["ulush"] - d["berilgan"], 2), "jami_qoldiq": round(running, 2)})
        weeks: dict[str, dict] = {}
        for d in daily:
            w = weeks.setdefault(week_of(d["kun"]), {"tushum": 0.0, "ulush": 0.0, "berilgan": 0.0, "tolovlar": 0})
            for k in ("tushum", "ulush", "berilgan", "tolovlar"):
                w[k] += d[k]
        weekly = [{"dan": k.split("|")[0], "gacha": k.split("|")[1], **v, "qoldiq": round(v["ulush"] - v["berilgan"], 2)}
                  for k, v in sorted(weeks.items())]
        tushum = sum(r["amount"] for r in rows)
        ulush = round(sum(d["ulush"] for d in daily), 2)
        berilgan = sum(g["summa"] for g in given)
        doctors.append({
            "id": did, "name": name, "percent": p, "tushum": tushum, "ulush": ulush, "berilgan": berilgan,
            "qoldiq": round(ulush - berilgan, 2), "tolovlar": len(rows),
            "qabul_boyicha": sum(r["amount"] for r in rows if r["asos"] == "qabul"),
            "kurator_boyicha": sum(r["amount"] for r in rows if r["asos"] == "kurator"),
            "daily": daily, "weekly": weekly, "payments": rows, "given": given,
        })
    doctors.sort(key=lambda d: -d["tushum"])
    un = by_doc.get("", [])
    return {"dan": a, "gacha": b, "doctors": doctors, "payments": pays,
            "unassigned": {"tolovlar": len(un), "tushum": sum(r["amount"] for r in un), "rows": un}}


def find_doctors(conn, text: str) -> list[str]:
    nm = names(conn)
    words = norm(text).split()
    return [i for i in nm if i == text.strip()] or [i for i, n in nm.items() if all(w in norm(n) for w in words)]
