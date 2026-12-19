"""Shifokor oyligi — Cliniccards ko'zgusi (mirror.db) bo'yicha. Veb-dastur ham, Claude (MCP) ham shuni ishlatadi.

Qoida (klinikadagidek):
1. Har bir to'lov Cliniccards'dagi «Платёж принял» (to'lovni qabul qilgan shifokor; API'da to'lovning created_by
   maydoni → payments.doctor / doctor_id) hisobiga yoziladi — asos «tolov».
2. Bu maydon bo'sh bo'lsa — o'sha kuni bemorni QABUL QILGAN shifokor (bir nechta qabul bo'lsa — to'lovdan oldin
   boshlangan eng oxirgisi, bo'lmasa birinchisi; bekor/ko'chirilgan/«kelmadi» qabullar hisobga olinmaydi) — «qabul».
3. O'sha kuni qabul ham bo'lmasa — bemor kartasidagi kurator — «kurator».
4. Shifokor ulushi = shu to'lovlarning foizi (doctor_percents; yo'q bo'lsa meta.foiz_standart, 25%).
5. Berilgan oylik = shifokorning oylik schyotlari (xodim sifatida yoki Sozlamalarda bog'langan oylik kontragenti,
   masalan «Abdulatif») va kassadan unga chiqqan pul. Schyotga bog'lanmay berilgan pul shu shifokorning to'lanmagan
   schyotiga (eng eskisidan) yoziladi; ortgani — avans, kassa sanasi bilan. Davr bo'yicha berilgan = schyot sanasi
   davr ichida bo'lgan schyotlar puli (+ shu davrdagi avanslar).
6. Oylik davri: schyotdagi period_from–period_to (masalan 31.07–06.08) bo'yicha — davr tushumi, ulushi, shu davr
   uchun berilgan va farq.
7. Qoldiq = ulush − berilgan.
"""
from __future__ import annotations

import re
import sqlite3
from collections import defaultdict
from datetime import date, timedelta

SKIP_VISITS = ("CANCELLED", "MOVED", "DID_NOT_COME")
# Cliniccards to'lov vaqtlari (payments.date, date_created) UTC'da, qabullar (visits.start) — mahalliy vaqtda.
# To'lov vaqti Toshkent vaqtiga o'tkaziladi (+5 soat), shunda kun va «qabuldan oldinmi» to'g'ri chiqadi.
PAY_TZ = "+5 hours"


def local_sql(col: str) -> str:
    """SQL ifodasi: UTC vaqt ustuni → Toshkent vaqti ('YYYY-MM-DD HH:MM:SS'); bo'sh bo'lsa — o'zi."""
    return f"coalesce(datetime({col}, '{PAY_TZ}'), {col})"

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
    """Xodimlar, kuratorlar, qabul qilgan va to'lov qabul qilgan shifokorlar: {id: ism}."""
    out = {r["curator_id"]: r["curator"] for r in _rows(
        conn, "SELECT DISTINCT curator_id, curator FROM patients WHERE curator_id IS NOT NULL")}
    out.update({r["doctor_id"]: r["doctor"] for r in _rows(
        conn, "SELECT DISTINCT doctor_id, doctor FROM visits WHERE doctor_id IS NOT NULL")})
    if _has_col(conn, "payments", "doctor"):
        for r in _rows(conn, "SELECT DISTINCT doctor_id, doctor FROM payments WHERE coalesce(doctor,'')<>''"):
            out.setdefault(r["doctor_id"] or f"ism:{r['doctor']}", r["doctor"])
    out.update({r["id"]: r["full_name"] for r in _rows(conn, "SELECT id, full_name FROM staff")})
    return out


def _has_col(conn, table: str, col: str) -> bool:
    """Ustun bormi (eski nusxada yo'q bo'lishi mumkin). PRAGMA emas — MCP faqat SELECT ga ruxsat beradi."""
    try:
        conn.execute(f"SELECT {col} FROM {table} LIMIT 0")
        return True
    except sqlite3.Error:
        return False


def match_staff(name: str, staff: dict[str, str]) -> str | None:
    """«Платёж принял» ismi → xodim id (kirill/lotin, ism-familiya tartibi farqi hisobga olinadi)."""
    n = norm(name)
    if not n:
        return None
    exact = [i for i, s in staff.items() if norm(s) == n or sorted(norm(s).split()) == sorted(n.split())]
    if len(exact) == 1:
        return exact[0]
    near = [i for i, s in staff.items() if same_person(name, s)]
    return near[0] if len(near) == 1 else None


def percent_of(conn) -> tuple[dict[str, float], float]:
    pct = {r["doctor_id"]: float(r["percent"]) for r in _rows(conn, "SELECT * FROM doctor_percents")}
    row = _rows(conn, "SELECT value FROM meta WHERE key='foiz_standart'")
    return pct, float(row[0]["value"]) if row and row[0]["value"] else 25.0


ASOS_UZ = {"tolov": "«Платёж принял»", "qabul": "o'sha kuni qabul qilgan shifokor", "kurator": "bemor kuratori",
           "aniqlanmagan": "aniqlanmagan"}


def attribute(conn, a: str, b: str) -> list[dict]:
    """Davrdagi to'lovlar, har biri kimning hisobiga yozilgani va nima asosda
    ('tolov' — «Платёж принял», 'qabul', 'kurator', 'aniqlanmagan')."""
    who = ", x.doctor_id AS pay_doctor_id, x.doctor AS pay_doctor" if _has_col(conn, "payments", "doctor") else ""
    ld = local_sql("x.date")
    pays = _rows(conn, f"""SELECT x.id, x.patient_id, {ld} AS date, x.amount, x.cash_desk, x.created_by,
                                  p.full_name AS patient, p.curator_id, p.curator{who}
                           FROM payments x LEFT JOIN patients p ON p.id = x.patient_id
                           WHERE substr({ld},1,10) BETWEEN ? AND ? ORDER BY x.date""", (a, b))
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
        accepted = (p.get("pay_doctor") or "").strip()
        if accepted:
            doc, doc_name, basis = p.get("pay_doctor_id") or f"ism:{accepted}", accepted, "tolov"
        elif same_day:
            before = [v for v in same_day if v["start"] <= p["date"]]
            v = (before or same_day)[-1 if before else 0]
            doc, doc_name, basis = v["doctor_id"], v["doctor"], "qabul"
        elif p["curator_id"]:
            doc, doc_name, basis = p["curator_id"], p["curator"], "kurator"
        else:
            doc, doc_name, basis = None, "Aniqlanmagan", "aniqlanmagan"
        out.append({**p, "day": day, "doctor_id": doc, "doctor": doc_name, "asos": basis})
    return out


# --- berilgan oylik: schyotlar va kassa -----------------------------------------------------------
def _is_salary_bill(r: dict) -> bool:
    t = norm(f"{r.get('category') or ''} {r.get('subcategory') or ''}")
    return any(w in t for w in ("oylik", "zarabotnaya plata", "maosh"))


def salary_links(conn, nm: dict[str, str], links: dict[str, list[str]] | None = None) -> dict[str, dict]:
    """Shifokor ↔ oylik kontragenti: {doctor_id: {'names': [...], 'avto': bool}}.
    links — Sozlamalarda qo'lda bog'langan ({doctor_id: [kontragent, ...]}); berilmasa — nusxadagi doctor_links.
    Qo'lda bog'lanmagan shifokorga avtomatik: «Shifokor oyligi» schyoti yozilgan kontragent, nomining har bir so'zi
    shifokor ismida bo'lsa («Abdulatif» → Rasuljonov Abdulatif; «Abdulatif labaratoriya» — yo'q)."""
    if links is None:
        links = defaultdict(list)
        try:
            for r in _rows(conn, "SELECT doctor_id, supplier FROM doctor_links"):
                links[r["doctor_id"]].append(r["supplier"])
        except sqlite3.Error:
            pass
    out = {d: {"names": [n for n in v if n], "avto": False} for d, v in links.items()}
    taken = {norm(n) for v in out.values() for n in v["names"]}
    sups = [r["supplier"] for r in _rows(conn, "SELECT DISTINCT supplier, category, subcategory FROM spendings "
                                               "WHERE coalesce(supplier,'')<>''") if _is_salary_bill(r)]
    for s in dict.fromkeys(sups):
        if norm(s) in taken:
            continue
        words = norm(s).split()
        free = [(d, norm(name).split()) for d, name in nm.items() if not d.startswith("ism:") and d not in links]
        # avval so'z to'liq mos («Abdulatif» = Rasuljonov Abdulatif), keyin birinchi 4 harf
        # (aks holda «Abdulatif» Mamatxonov Abdulmalik ga ham mos tushib, hech kimga bog'lanmay qolardi)
        cands = [d for d, xs in free if words and all(w in xs for w in words)]
        if not cands:
            cands = [d for d, xs in free if words and all(any(w[:4] == x[:4] and len(w) >= 3 for x in xs) for w in words)]
        if len(cands) == 1:
            out.setdefault(cands[0], {"names": [], "avto": True})["names"].append(s)
    return out


def salary_given(conn, doctor_id: str, doctor_name: str, sup_names: list[str]) -> list[dict]:
    """Shifokorga berilgan oylik (butun nusxa bo'yicha): har schyot uchun berilgan pul + schyotsiz ortgani (avans)."""
    keys = {norm(n) for n in sup_names}

    def mine(sup, mid, member) -> bool:
        # kontragent: bog'langan nomi, yoki aynan ism-familiya (2 so'z; «Sobirov Axrorxon qarzimiz» kabi emas)
        full = sup and len(norm(sup).split()) == 2 and same_person(doctor_name, sup)
        return bool((mid and mid == doctor_id) or (sup and (norm(sup) in keys or full))
                    or (member and same_person(doctor_name, member)))
    bills = [r for r in _rows(conn, "SELECT * FROM spendings ORDER BY date, id")
             if mine(r["supplier"], r["member_id"], r["member"])
             and (_is_salary_bill(r) or norm(r["supplier"] or "") in keys or r["member_id"] == doctor_id)]
    parts = defaultdict(list)
    if bills:
        marks = ",".join("?" * len(bills))
        for r in _rows(conn, f"SELECT spending_id, amount, cash_desk FROM spending_payments WHERE spending_id IN ({marks})",
                       [b["id"] for b in bills]):
            parts[r["spending_id"]].append(r)
    cash = []
    for r in _rows(conn, "SELECT * FROM cash_flow WHERE type IN ('SPENDING','MONEYBACK') ORDER BY date, id"):
        if r["type"] == "MONEYBACK" and (r["patient_id"] or r["patient"]):
            continue   # bemorga qaytarilgan pul — shifokorga emas
        if mine(r["supplier"], r["member_id"], r["member"]):
            r["summa"] = abs(r["amount"] or 0) * (-1 if r["type"] == "MONEYBACK" else 1)
            r["used"] = False
            cash.append(r)
    for b in bills:
        b["given"], b["dates"], b["desks"] = 0.0, [], []
        for part in parts.get(b["id"]) or ([{"amount": -(b["paid"] or 0), "cash_desk": ""}] if b["paid"] else []):
            amt = abs(part["amount"] or 0)
            b["given"] += amt
            hit = sorted((c for c in cash if not c["used"] and abs(c["summa"] - amt) < 0.5),
                         key=lambda c: abs(date.fromisoformat(c["date"]) - date.fromisoformat(b["date"])))
            if hit:
                hit[0]["used"] = True
                b["dates"].append(hit[0]["date"])
                b["desks"].append(hit[0]["cash_desk"])
        if (b["amount"] or 0) > 0:      # API ba'zan qismlarni schyotdan ko'p beradi — schyot summasidan oshmaydi
            b["given"] = min(b["given"], b["amount"])
    advances = []
    for c in cash:
        if c["used"]:
            continue
        left = c["summa"]
        for b in bills:   # schyotga bog'lanmagan pul — eng eski to'lanmagan schyotga
            rest = (b["amount"] or 0) - b["given"]
            if left <= 0 or rest <= 0.5 or b["date"] > (date.fromisoformat(c["date"]) + timedelta(days=7)).isoformat():
                continue
            take = min(rest, left)
            b["given"] += take
            b["dates"].append(c["date"])
            b["desks"].append(c["cash_desk"])
            left -= take
        if abs(left) > 0.5:
            advances.append({"date": c["date"], "summa": left, "cash_desk": c["cash_desk"], "comment": c["comment"],
                             "turi": "schyotsiz", "schyot": None, "davr_dan": None, "davr_gacha": None, "tolov_sanalari": [c["date"]]})
    out = [{"date": b["date"], "summa": round(b["given"], 2), "schyot": b["amount"], "schyot_id": b["id"],
            "cash_desk": ", ".join(dict.fromkeys(x for x in b["desks"] if x)) or None, "comment": b["note"],
            "turi": "schyot", "davr_dan": (b["period_from"] or "")[:10] or None, "davr_gacha": (b["period_to"] or "")[:10] or None,
            "tolov_sanalari": b["dates"], "kontragent": b["supplier"] or b["member"]} for b in bills]
    return sorted(out + advances, key=lambda g: g["date"])


def payouts(conn, a: str, b: str, doctor_id: str, doctor_name: str, sup_names: list[str] | None = None) -> list[dict]:
    """Davrda shifokorga berilgan oylik (schyot sanasi yoki avans sanasi davr ichida)."""
    return [g for g in salary_given(conn, doctor_id, doctor_name, sup_names or []) if a <= g["date"] <= b]


def week_of(day: str) -> str:
    d = date.fromisoformat(day)
    a = d - timedelta(days=d.weekday())
    return f"{a.isoformat()}|{(a + timedelta(days=6)).isoformat()}"


def _blank():
    return {"tushum": 0.0, "ulush": 0.0, "berilgan": 0.0, "tolovlar": 0}


def compute(conn, a: str, b: str, doctor_ids: list[str] | None = None,
            links: dict[str, list[str]] | None = None, done: set[str] | None = None) -> dict:
    """Davr bo'yicha hisob: {'doctors': [...], 'unassigned': {...}, 'payments': [...], 'keyingi_oylikka': {...}}.
    done — «oylikka qo'shildi» deb belgilangan orqa sanali to'lovlar (id), keyingi oylikka qo'shiladigandan chiqariladi."""
    nm = names(conn)
    pct, default = percent_of(conn)
    sal = salary_links(conn, nm, links)
    pays = attribute(conn, a, b)
    by_doc: dict[str, list] = defaultdict(list)
    for p in pays:
        by_doc[p["doctor_id"] or ""].append(p)
    ids = doctor_ids if doctor_ids is not None else [d for d in by_doc if d]
    doctors = []
    for did in ids:
        name = nm.get(did, did[4:] if did.startswith("ism:") else did)
        rows = by_doc.get(did, [])
        p = pct.get(did, default)
        sup_names = (sal.get(did) or {}).get("names", [])
        all_given = salary_given(conn, did, name, sup_names)
        given = [g for g in all_given if a <= g["date"] <= b]
        days: dict[str, dict] = {}
        for r in rows:
            d = days.setdefault(r["day"], _blank())
            d["tushum"] += r["amount"]
            d["tolovlar"] += 1
        for g in given:
            days.setdefault(g["date"], _blank())["berilgan"] += g["summa"]
        running = 0.0
        daily = []
        for day in sorted(days):
            d = days[day]
            d["ulush"] = round(d["tushum"] * p / 100, 2)
            running += d["ulush"] - d["berilgan"]
            daily.append({"kun": day, **d, "qoldiq": round(d["ulush"] - d["berilgan"], 2), "jami_qoldiq": round(running, 2)})
        weeks: dict[str, dict] = {}
        for d in daily:
            w = weeks.setdefault(week_of(d["kun"]), _blank())
            for k in ("tushum", "ulush", "berilgan", "tolovlar"):
                w[k] += d[k]
        weekly = [{"dan": k.split("|")[0], "gacha": k.split("|")[1], **v, "qoldiq": round(v["ulush"] - v["berilgan"], 2)}
                  for k, v in sorted(weeks.items())]
        periods = _salary_periods(conn, did, given, p, a, b)
        tushum = sum(r["amount"] for r in rows)
        ulush = round(sum(d["ulush"] for d in daily), 2)
        berilgan = round(sum(g["summa"] for g in given), 2)
        doctors.append({
            "id": did, "name": name, "percent": p, "tushum": tushum, "ulush": ulush, "berilgan": berilgan,
            "qoldiq": round(ulush - berilgan, 2), "tolovlar": len(rows),
            "tolov_boyicha": sum(r["amount"] for r in rows if r["asos"] == "tolov"),
            "qabul_boyicha": sum(r["amount"] for r in rows if r["asos"] == "qabul"),
            "kurator_boyicha": sum(r["amount"] for r in rows if r["asos"] == "kurator"),
            "oylik_kontragenti": sup_names, "kontragent_avto": bool((sal.get(did) or {}).get("avto")),
            "daily": daily, "weekly": weekly, "periods": periods, "payments": rows, "given": given,
        })
    doctors.sort(key=lambda d: -d["tushum"])
    extra = pending_extra(late_payments(conn, links=links), done)
    for d in doctors:
        d["keyingi_oylikka"] = (extra.get(d["id"]) or {}).get("summa", 0.0)
    un = by_doc.get("", [])
    return {"dan": a, "gacha": b, "doctors": doctors, "payments": pays, "keyingi_oylikka": extra,
            "asoslar": {k: sum(1 for x in pays if x["asos"] == k) for k in ASOS_UZ},
            "unassigned": {"tolovlar": len(un), "tushum": sum(r["amount"] for r in un), "rows": un}}


def _salary_periods(conn, did: str, given: list[dict], pct: float, a: str, b: str) -> list[dict]:
    """Oylik davrlari (schyotdagi period_from–period_to): davr tushumi (shu shifokorga yozilgan to'lovlar),
    ulush, shu davr uchun berilgan va farq. Davr ko'rsatilmagan schyot — schyot sanasi bilan bitta kun."""
    groups: dict[tuple, dict] = {}
    for g in given:
        key = (g.get("davr_dan") or g["date"], g.get("davr_gacha") or g.get("davr_dan") or g["date"])
        v = groups.setdefault(key, {"berilgan": 0.0, "schyot": 0.0, "schyotlar": 0, "berilgan_sanalar": []})
        v["berilgan"] += g["summa"]
        v["schyot"] += g.get("schyot") or 0
        v["schyotlar"] += 1 if g.get("turi") == "schyot" else 0
        v["berilgan_sanalar"].extend(g.get("tolov_sanalari") or [])
    if not groups:
        return []
    lo = min(k[0] for k in groups)
    pays = [x for x in attribute(conn, min(lo, a), max(b, max(k[1] for k in groups))) if x["doctor_id"] == did]
    out = []
    for (d1, d2), v in sorted(groups.items()):
        rows = [x for x in pays if d1 <= x["day"] <= d2]
        tushum = sum(x["amount"] for x in rows)
        ulush = round(tushum * pct / 100, 2)
        out.append({"dan": d1, "gacha": d2, "tolovlar": len(rows), "tushum": tushum, "ulush": ulush,
                    "schyot": v["schyot"], "schyotlar": v["schyotlar"], "berilgan": round(v["berilgan"], 2),
                    "farq": round(ulush - v["berilgan"], 2), "berilgan_sanalar": sorted(set(v["berilgan_sanalar"]))})
    return out


def find_doctors(conn, text: str) -> list[str]:
    nm = names(conn)
    words = norm(text).split()
    return [i for i in nm if i == text.strip()] or [i for i, n in nm.items() if all(w in norm(n) for w in words)]


# --- orqa sana bilan kiritilgan to'lovlar ---------------------------------------------------------
ORQA_BOSHI = "2026-07-31"   # shu sanadan beri tekshiriladi
ORQA_KUN = 2                # kiritilgan sana to'lov sanasidan shundan ko'p kun keyin bo'lsa — «orqa sana»


def late_payments(conn, since: str = ORQA_BOSHI, links: dict[str, list[str]] | None = None,
                  late_days: int = ORQA_KUN) -> list[dict]:
    """Orqa sana bilan kiritilgan to'lovlar (to'lov sanasi since dan beri; vaqtlar Toshkent vaqtida). Ikki tur:
    • oylik_haftasi — to'lov sanasi shu shifokorga «Shifokor oyligi» schyoti (period_from–period_to) yozilgan haftaga
      tushadi, lekin to'lov schyot yozilgandan keyin kiritilgan;
    • orqa_sana — boshqa holda: kiritilgan sana (date_created) to'lov sanasidan late_days kundan ko'p keyin.
    Har biri: shifokor (oylik qoidasi bo'yicha), ulush (foiz), davr, oylik berilgan sana va qo'shimcha
    (davr oyligi berilgan bo'lsa — ulush, aks holda 0: ulush oddiy oylikka tushadi). Hech narsani o'zgartirmaydi."""
    if not _has_col(conn, "payments", "date_created"):
        return []
    pays = attribute(conn, since, "9999-12-31")
    made = {r["id"]: r["made"] for r in _rows(
        conn, f"SELECT id, {local_sql('date_created')} AS made FROM payments WHERE substr({local_sql('date')},1,10) >= ?",
        (since,))}
    nm = names(conn)
    pct, default = percent_of(conn)
    sal = salary_links(conn, nm, links)
    given_cache: dict[str, list[dict]] = {}

    def periods(did) -> list[dict]:
        if did not in given_cache:
            name = nm.get(did, did[4:] if did.startswith("ism:") else did)
            given_cache[did] = [g for g in salary_given(conn, did, name, (sal.get(did) or {}).get("names", []))
                                if g.get("davr_dan")] if did else []
        return given_cache[did]

    out = []
    for p in pays:
        made_at = made.get(p["id"]) or ""
        mk = made_at[:10]
        if not mk:
            continue
        try:
            late = (date.fromisoformat(mk) - date.fromisoformat(p["day"])).days
        except ValueError:
            continue
        if late <= 0:
            continue
        did = p["doctor_id"] or ""
        paid = None
        for g in periods(did):   # «Shifokor oyligi» schyoti shu haftaga yozilgan va to'lov undan keyin kiritilgan
            if g.get("turi") == "schyot" and g["davr_dan"] <= p["day"] <= (g["davr_gacha"] or g["davr_dan"]) \
                    and g["date"] < mk:
                paid = {**g, "berilgan_sana": g["date"]}
                break
        if late <= late_days and not paid:
            continue
        cover = paid or next((g for g in periods(did) if g["davr_dan"] <= p["day"] <= (g["davr_gacha"] or g["davr_dan"])), None)
        pr = pct.get(did, default) if did else 0.0
        ulush = round((p["amount"] or 0) * pr / 100, 2)
        out.append({"id": p["id"], "patient_id": p["patient_id"], "patient": p["patient"], "day": p["day"], "made": mk,
                    "tur": "oylik_haftasi" if paid else "orqa_sana", "date": p["date"], "made_at": made_at,
                    "late": late, "amount": p["amount"], "created_by": p.get("created_by"), "cash_desk": p.get("cash_desk"),
                    "doctor_id": did or None, "doctor": p["doctor"], "pay_doctor": p.get("pay_doctor"), "asos": p["asos"],
                    "percent": pr, "ulush": ulush,
                    "davr_dan": cover["davr_dan"] if cover else None,
                    "davr_gacha": (cover.get("davr_gacha") or cover["davr_dan"]) if cover else None,
                    "oylik_berilgan": paid["berilgan_sana"] if paid else None,
                    "qoshimcha": ulush if paid else 0.0})
    return out


def pending_extra(late: list[dict], done: set[str] | None = None) -> dict[str, dict]:
    """Keyingi oylikka qo'shiladigan summa: berilgan davrlarga keyin kiritilgan to'lovlar ulushi,
    «oylikka qo'shildi» deb belgilanganlari (done — to'lov id lari) chiqarib tashlanadi. {doctor_id: {...}}."""
    done = done or set()
    out: dict[str, dict] = {}
    for x in late:
        if x["qoshimcha"] <= 0 or not x["doctor_id"] or str(x["id"]) in done:
            continue
        v = out.setdefault(x["doctor_id"], {"doctor": x["doctor"], "summa": 0.0, "tolovlar": 0, "rows": []})
        v["summa"] = round(v["summa"] + x["qoshimcha"], 2)
        v["tolovlar"] += 1
        v["rows"].append(x)
    return out
