"""Shifokor oyligi — Cliniccards ko'zgusi (mirror.db) bo'yicha. Veb-dastur ham, Claude (MCP) ham shuni ishlatadi.

Qoida (klinikadagidek):
1. Har bir to'lov Cliniccards'dagi «Платёж принял» (to'lovni qabul qilgan shifokor; API'da to'lovning created_by
   maydoni → payments.doctor / doctor_id) hisobiga yoziladi — asos «tolov».
2. Bu maydon bo'sh bo'lsa — o'sha kuni bemorni QABUL QILGAN shifokor (bir nechta qabul bo'lsa — to'lovdan oldin
   boshlangan eng oxirgisi, bo'lmasa birinchisi; bekor/ko'chirilgan/«kelmadi» qabullar hisobga olinmaydi) — «qabul».
3. O'sha kuni qabul ham bo'lmasa — bemor kartasidagi kurator — «kurator».
   27.12.2026 dan (AKT_BOSHI) keyingi to'lovlar aktga bog'langan bo'lsa: akt shu sanadan keyin ochilgan bo'lsa —
   akt ochilgan shifokorga («akt», kurator kim bo'lishidan qat'i nazar); akt undan oldin ochilgan (eski qarz) bo'lsa —
   bemor kuratoriga («kurator»). Aktga bog'lanmagan to'lov — yuqoridagi tartibda. Oldingi to'lovlar o'zgarmaydi.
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
AKT_BOSHI = "2026-12-27"   # shu kundan: yangi akt to'lovi — akt shifokoriga, eski akt to'lovi — kuratorga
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


ASOS_UZ = {"akt": "akt ochilgan shifokor", "tolov": "«Платёж принял»", "qabul": "o'sha kuni qabul qilgan shifokor", "kurator": "bemor kuratori",
           "aniqlanmagan": "aniqlanmagan"}


def rule_payee(p: dict, act: dict | None):
    """27.12.2026 dan keyingi aktli to'lov kimga tegishli: (id, ism, asos) yoki None (eski tartib)."""
    if not act:
        return None
    if act["day"] >= AKT_BOSHI and (act.get("issuer_id") or act.get("issuer")):
        return act.get("issuer_id") or f"ism:{act['issuer']}", act.get("issuer") or "", "akt"
    if act["day"] < AKT_BOSHI and p.get("curator_id"):
        return p["curator_id"], p.get("curator") or "", "kurator"
    return None


def attribute(conn, a: str, b: str) -> list[dict]:
    """Davrdagi to'lovlar, har biri kimning hisobiga yozilgani va nima asosda
    ('tolov' — «Платёж принял», 'qabul', 'kurator', 'aniqlanmagan')."""
    who = ", x.doctor_id AS pay_doctor_id, x.doctor AS pay_doctor" if _has_col(conn, "payments", "doctor") else ""
    ld = local_sql("x.date")
    inv = ", x.invoice_id" if _has_col(conn, "payments", "invoice_id") else ""
    pays = _rows(conn, f"""SELECT x.id, x.patient_id, {ld} AS date, x.amount, x.cash_desk, x.created_by{inv},
                                  p.full_name AS patient, p.curator_id, p.curator{who}
                           FROM payments x LEFT JOIN patients p ON p.id = x.patient_id
                           WHERE substr({ld},1,10) BETWEEN ? AND ? ORDER BY x.date""", (a, b))
    marks = ",".join("?" * len(SKIP_VISITS))
    visits = defaultdict(list)
    for v in _rows(conn, f"""SELECT patient_id, substr(start,1,10) AS day, start, doctor_id, doctor FROM visits
                             WHERE substr(start,1,10) BETWEEN ? AND ? AND status NOT IN ({marks})
                             AND doctor_id IS NOT NULL ORDER BY start""", (a, b, *SKIP_VISITS)):
        visits[(v["patient_id"], v["day"])].append(v)
    acts = {}
    if _has_col(conn, "payments", "invoice_id") and any(p["date"][:10] >= AKT_BOSHI for p in pays):
        try:
            acts = {r["id"]: r for r in _rows(conn, """SELECT i.id, substr(i.date,1,10) AS day, i.issuer_id, i.issuer
                                                       FROM invoices i JOIN payments x ON x.invoice_id = i.id
                                                       WHERE substr(x.date,1,10) >= ?""", (AKT_BOSHI,))}
        except sqlite3.Error:
            acts = {}
    out = []
    for p in pays:
        day = p["date"][:10]
        if day >= AKT_BOSHI:
            r = rule_payee(p, acts.get(p.get("invoice_id")))
            if r:
                out.append({**p, "day": day, "doctor_id": r[0], "doctor": r[1], "asos": r[2]})
                continue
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


# --- kontragent guruhlari ------------------------------------------------------------------------
GURUHLAR = ("Shifokor oyligi", "Assistent oyligi", "Ishxona", "Laboratoriya", "Material", "Boshqa")


def guess_group(category: str | None, subcategory: str | None) -> str:
    """Cliniccards xarajat kategoriyasidan guruh (taxmin; Sozlamalarda qo'lda o'zgartiriladi)."""
    c, sc = norm(category), norm(subcategory)
    t = f"{c} {sc}"

    def has(text, *words):   # so'zlar ham norm() dan o'tadi (masalan «ishxona» → «ishona»)
        return any(norm(w) in text for w in words)
    if has(t, "shifokor", "vrach", "doktor"):
        return "Shifokor oyligi"
    if has(t, "assistent", "asistent", "hamshira", "medsestra"):
        return "Assistent oyligi"
    if has(c, "ishxona") or has(sc, "ishxona", "oshxona"):
        return "Ishxona"
    if has(t, "laboratoriya", "labaratoriya"):
        return "Laboratoriya"
    if has(c, "material") or has(sc, "ortodontiya", "implant"):
        return "Material"
    if has(t, "oylik", "zarabotnaya plata", "maosh"):
        return "Assistent oyligi"
    return "Boshqa"


def _manual_groups(conn) -> dict[str, str]:
    try:
        return {r["supplier"]: r["guruh"] for r in _rows(conn, "SELECT supplier, guruh FROM supplier_groups")}
    except sqlite3.Error:
        return {}


def supplier_groups(conn, manual: dict[str, str] | None = None) -> dict[str, dict]:
    """Har kontragentning guruhi: {nom: {'guruh', 'avto', 'schyotlar', 'kategoriyalar'}}.
    manual — Sozlamalarda qo'lda berilgan ({nom: guruh}); berilmasa — nusxadagi supplier_groups jadvali.
    Qo'lda berilmaganiga — schyotlari kategoriyasi bo'yicha eng ko'p uchragan guruh (schyot bo'lmasa — kassa harakati)."""
    manual = _manual_groups(conn) if manual is None else manual
    votes: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    cats: dict[str, set] = defaultdict(set)
    for r in _rows(conn, """SELECT coalesce(nullif(trim(supplier),''), trim(member)) AS nom, category, subcategory, COUNT(*) AS n
                            FROM spendings GROUP BY 1, 2, 3"""):
        if r["nom"]:
            votes[r["nom"]][guess_group(r["category"], r["subcategory"])] += r["n"]
            cats[r["nom"]].add(" / ".join(x for x in (r["category"], r["subcategory"]) if x))
    for r in _rows(conn, """SELECT trim(supplier) AS nom, category, subcategory, COUNT(*) AS n FROM cash_flow
                            WHERE type IN ('SPENDING','MONEYBACK') AND coalesce(trim(supplier),'') <> ''
                            AND coalesce(patient_id,'') = '' GROUP BY 1, 2, 3"""):
        if r["nom"] not in votes or not votes[r["nom"]]:
            votes.setdefault(r["nom"], defaultdict(int))
        if not cats.get(r["nom"]):
            votes[r["nom"]][guess_group(r["category"], r["subcategory"])] += r["n"]
    out = {}
    for nom, v in votes.items():
        guess = max(v.items(), key=lambda kv: (kv[1], -GURUHLAR.index(kv[0])))[0] if v else "Boshqa"
        g = manual.get(nom)
        out[nom] = {"guruh": g if g in GURUHLAR else guess, "avto": g not in GURUHLAR, "taxmin": guess,
                    "schyotlar": sum(v.values()), "kategoriyalar": sorted(x for x in cats.get(nom, ()) if x)}
    for nom, g in manual.items():
        if nom not in out and g in GURUHLAR:
            out[nom] = {"guruh": g, "avto": False, "taxmin": "Boshqa", "schyotlar": 0, "kategoriyalar": []}
    return out


def _is_doctor_bill(r: dict) -> bool:
    """«Shifokor oyligi» schyotimi (assistent oyligi emas). Kategoriyasi yo'q bo'lsa — ha."""
    t = norm(f"{r.get('category') or ''} {r.get('subcategory') or ''}")
    return "shifokor" in t or not t.strip() or guess_group(r.get("category"), r.get("subcategory")) == "Shifokor oyligi"


def salary_links(conn, nm: dict[str, str], links: dict[str, list[str]] | None = None,
                 groups: dict[str, str] | None = None) -> dict[str, dict]:
    """Shifokor ↔ oylik kontragenti: {doctor_id: {'names': [...], 'avto': bool}}.
    links — Sozlamalarda qo'lda bog'langan ({doctor_id: [kontragent, ...]}); berilmasa — nusxadagi doctor_links.
    Qo'lda bog'lanmagan shifokorga avtomatik: «Shifokor oyligi» guruhidagi kontragent, nomining HAR BIR so'zi
    shifokor ismida TO'LIQ bo'lsa («Abdulatif» → Rasuljonov Abdulatif; «Abdulatif labaratoriya» — yo'q;
    birinchi 4 harf bo'yicha emas, aks holda «Abdulatif» Mamatxonov Abdulmalik ga ham mos tushardi)."""
    if links is None:
        links = defaultdict(list)
        try:
            for r in _rows(conn, "SELECT doctor_id, supplier FROM doctor_links"):
                links[r["doctor_id"]].append(r["supplier"])
        except sqlite3.Error:
            pass
    out = {d: {"names": [n for n in v if n], "avto": False} for d, v in links.items()}
    taken = {norm(n) for v in out.values() for n in v["names"]}
    sups = [n for n, v in supplier_groups(conn, groups).items() if v["guruh"] == "Shifokor oyligi"]
    for s in sorted(sups):
        if norm(s) in taken:
            continue
        words = norm(s).split()
        cands = [d for d, name in nm.items() if not d.startswith("ism:") and d not in links and words
                 and all(w in norm(name).split() for w in words)]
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
            "tolov_sanalari": b["dates"], "kontragent": b["supplier"] or b["member"],
            "shifokor_schyoti": _is_doctor_bill(b)} for b in bills]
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
            links: dict[str, list[str]] | None = None, done: set[str] | None = None,
            groups: dict[str, str] | None = None) -> dict:
    """Davr bo'yicha hisob: {'doctors': [...], 'unassigned': {...}, 'payments': [...], 'keyingi_oylikka': {...}}.
    done — «oylikka qo'shildi» deb belgilangan orqa sanali to'lovlar (id), keyingi oylikka qo'shiladigandan chiqariladi."""
    nm = names(conn)
    pct, default = percent_of(conn)
    sal = salary_links(conn, nm, links, groups)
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
            "akt_boyicha": sum(r["amount"] for r in rows if r["asos"] == "akt"),
            "oylik_kontragenti": sup_names, "kontragent_avto": bool((sal.get(did) or {}).get("avto")),
            "daily": daily, "weekly": weekly, "periods": periods, "payments": rows, "given": given,
        })
    doctors.sort(key=lambda d: -d["tushum"])
    extra = pending_extra(late_payments(conn, links=links, groups=groups), done)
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
TARIX_KUN = 183            # eski holatlar ro'yxati: oxirgi 6 oy


def tarix_boshi() -> str:
    """Eski holatlar shu sanadan beri ro'yxatga olinadi (standart — oxirgi 6 oy; DATCHIK_TARIX bilan o'zgaradi)."""
    import os
    return (os.environ.get("DATCHIK_TARIX") or (date.today() - timedelta(days=TARIX_KUN)).isoformat()).strip()
ORQA_KUN = 2                # kiritilgan sana to'lov sanasidan shundan ko'p kun keyin bo'lsa — «orqa sana»


def late_payments(conn, since: str | None = None, links: dict[str, list[str]] | None = None,
                  late_days: int = ORQA_KUN, groups: dict[str, str] | None = None) -> list[dict]:
    """Orqa sana bilan kiritilgan to'lovlar (to'lov sanasi since dan beri; vaqtlar Toshkent vaqtida). Ikki tur:
    • oylik_haftasi — to'lov sanasi shu shifokorga «Shifokor oyligi» schyoti (period_from–period_to) yozilgan haftaga
      tushadi, lekin to'lov schyot yozilgandan keyin kiritilgan;
    • orqa_sana — boshqa holda: kiritilgan sana (date_created) to'lov sanasidan late_days kundan ko'p keyin.
    Har biri: shifokor (oylik qoidasi bo'yicha), ulush (foiz), davr, oylik berilgan sana va qo'shimcha
    (davr oyligi berilgan bo'lsa — ulush, aks holda 0: ulush oddiy oylikka tushadi). Hech narsani o'zgartirmaydi."""
    if not _has_col(conn, "payments", "date_created"):
        return []
    since = since or tarix_boshi()
    pays = attribute(conn, since, "9999-12-31")
    made = {r["id"]: r["made"] for r in _rows(
        conn, f"SELECT id, {local_sql('date_created')} AS made FROM payments WHERE substr({local_sql('date')},1,10) >= ?",
        (since,))}
    nm = names(conn)
    pct, default = percent_of(conn)
    sal = salary_links(conn, nm, links, groups)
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

        def closed(doc):   # «Shifokor oyligi» schyoti shu haftaga yozilgan va to'lov undan keyin kiritilgan
            for g in periods(doc):
                if g.get("turi") == "schyot" and g.get("shifokor_schyoti", True) \
                        and g["davr_dan"] <= p["day"] <= (g["davr_gacha"] or g["davr_dan"]) and g["date"] < mk:
                    return {**g, "berilgan_sana": g["date"], "yopgan": doc}
            return None
        paid = closed(did)
        other = None
        if not paid:       # qaysi shifokorga yozilganidan qat'i nazar: hafta boshqa shifokor uchun yopilgan bo'lsa ham
            other = next((c for c in (closed(d) for d in sal if d != did and sal[d]["names"]) if c), None)
        if late <= late_days and not paid and not other:
            continue
        cover = paid or next((g for g in periods(did) if g["davr_dan"] <= p["day"] <= (g["davr_gacha"] or g["davr_dan"])), None)
        pr = pct.get(did, default) if did else 0.0
        ulush = round((p["amount"] or 0) * pr / 100, 2)
        if other and not cover:
            cover = other
        out.append({"id": p["id"], "patient_id": p["patient_id"], "patient": p["patient"], "day": p["day"], "made": mk,
                    "tur": "oylik_haftasi" if paid or other else "orqa_sana", "date": p["date"], "made_at": made_at,
                    "boshqa_yopgan": nm.get(other["yopgan"], other["yopgan"]) if other else None,
                    "boshqa_yopilgan_sana": other["berilgan_sana"] if other else None,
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


# --- oylik schyoti to'g'rimi --------------------------------------------------------------------
def salary_checks(conn, links: dict[str, list[str]] | None = None, groups: dict[str, str] | None = None,
                  since: str | None = None) -> list[dict]:
    """Har «Shifokor oyligi» schyoti (davri period_from–period_to) uchun: shu davrda shifokor ishlab topgan ulush
    («Платёж принял» bo'yicha to'lovlar × foiz) va schyotga yozilgan summa. Bir davrga bir nechta schyot — jamlanadi.
    since — schyot sanasi shundan keyin (standart: oxirgi 6 oy)."""
    since = since or tarix_boshi()
    nm = names(conn)
    pct, default = percent_of(conn)
    per: dict[tuple, dict] = {}
    for did, v in salary_links(conn, nm, links, groups).items():
        if not v["names"]:
            continue
        for g in salary_given(conn, did, nm.get(did, did), v["names"]):
            if g["turi"] != "schyot" or not g.get("davr_dan") or not g.get("shifokor_schyoti"):
                continue
            key = (did, g["davr_dan"], g.get("davr_gacha") or g["davr_dan"])
            x = per.setdefault(key, {"schyot": 0.0, "berilgan": 0.0, "sanalar": [], "ids": [], "kontragent": g["kontragent"]})
            x["schyot"] += g.get("schyot") or 0
            x["berilgan"] += g["summa"]
            x["sanalar"].append(g["date"])
            x["ids"].append(str(g["schyot_id"]))
    per = {k: x for k, x in per.items() if max(x["sanalar"]) >= since}
    if not per:
        return []
    pays = attribute(conn, min(k[1] for k in per), max(k[2] for k in per))
    out = []
    for (did, d1, d2), x in sorted(per.items(), key=lambda kv: (kv[0][1], kv[0][0])):
        rows = [r for r in pays if r["doctor_id"] == did and d1 <= r["day"] <= d2]
        p = pct.get(did, default)
        tushum = sum(r["amount"] or 0 for r in rows)
        ulush = round(tushum * p / 100, 2)
        out.append({"doctor_id": did, "doctor": nm.get(did, did), "percent": p, "dan": d1, "gacha": d2,
                    "tolovlar": len(rows), "tushum": tushum, "ulush": ulush, "schyot": round(x["schyot"], 2),
                    "berilgan": round(x["berilgan"], 2), "farq": round(ulush - x["schyot"], 2),
                    "schyot_sanasi": max(x["sanalar"]), "schyot_idlar": x["ids"], "kontragent": x["kontragent"]})
    return out


# --- kontragent guruhlari hisoboti -----------------------------------------------------------------
def group_report(conn, a: str, b: str, groups: dict[str, str] | None = None) -> dict:
    """Davrdagi xarajatlar guruhlar bo'yicha: yozilgan (schyotlar) va kassadan to'langan, hafta va oy kesimida,
    har kontragent alohida."""
    sg = supplier_groups(conn, groups)

    def grp(nom):
        return (sg.get(nom) or {}).get("guruh") or "Boshqa"

    def month(day):
        return day[:7]
    rows = []
    for r in _rows(conn, """SELECT substr(date,1,10) AS day, coalesce(nullif(trim(supplier),''), trim(member)) AS nom, amount
                            FROM spendings WHERE substr(date,1,10) BETWEEN ? AND ?""", (a, b)):
        if r["nom"]:
            rows.append({"day": r["day"], "nom": r["nom"], "yozilgan": r["amount"] or 0, "tolangan": 0.0})
    for r in _rows(conn, """SELECT substr(date,1,10) AS day, trim(supplier) AS nom, type, amount, currency FROM cash_flow
                            WHERE type IN ('SPENDING','MONEYBACK') AND coalesce(patient_id,'') = ''
                            AND coalesce(trim(supplier),'') <> '' AND substr(date,1,10) BETWEEN ? AND ?""", (a, b)):
        if (r["currency"] or "UZS").upper() not in ("UZS", "SUM", "SO'M", ""):
            continue    # dollar xarajatlar so'mga aralashmasin
        v = abs(r["amount"] or 0) * (-1 if r["type"] == "MONEYBACK" else 1)
        rows.append({"day": r["day"], "nom": r["nom"], "yozilgan": 0.0, "tolangan": v})

    def blank():
        return {"yozilgan": 0.0, "tolangan": 0.0}
    weeks: dict[str, dict] = defaultdict(lambda: defaultdict(blank))
    months: dict[str, dict] = defaultdict(lambda: defaultdict(blank))
    per: dict[str, dict] = {}
    for r in rows:
        g = grp(r["nom"])
        for bucket in (weeks[week_of(r["day"])][g], months[month(r["day"])][g]):
            bucket["yozilgan"] += r["yozilgan"]
            bucket["tolangan"] += r["tolangan"]
        x = per.setdefault(r["nom"], {"nom": r["nom"], "guruh": g, "avto": (sg.get(r["nom"]) or {}).get("avto", True),
                                      **blank(), "haftalar": defaultdict(blank)})
        x["yozilgan"] += r["yozilgan"]
        x["tolangan"] += r["tolangan"]
        h = x["haftalar"][week_of(r["day"])]
        h["yozilgan"] += r["yozilgan"]
        h["tolangan"] += r["tolangan"]

    def table(src):
        return [{"davr": k, "guruhlar": {g: dict(src[k][g]) for g in GURUHLAR if g in src[k]},
                 "jami": {f: sum(v[f] for v in src[k].values()) for f in ("yozilgan", "tolangan")}} for k in sorted(src)]
    kont = sorted(per.values(), key=lambda x: (GURUHLAR.index(x["guruh"]), -x["yozilgan"] - x["tolangan"]))
    for x in kont:
        x["haftalar"] = {k: dict(v) for k, v in sorted(x["haftalar"].items())}
    totals = {g: {f: sum(x[f] for x in kont if x["guruh"] == g) for f in ("yozilgan", "tolangan")} for g in GURUHLAR}
    return {"dan": a, "gacha": b, "guruhlar": GURUHLAR, "haftalar": table(weeks), "oylar": table(months),
            "kontragentlar": kont, "jami": totals}
