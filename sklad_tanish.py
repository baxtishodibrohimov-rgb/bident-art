"""Sklad: xodim botga erkin yozgan «nima oldim» qatorlarini sklad mahsulotiga moslab taxmin qilish.

Tartib (har qator uchun):
1. Tasdiqlangan nomlar lug'ati (sklad_alias): tekshiruvchi bir marta «to'g'ri» yoki tuzatgan yozuv keyin o'zi tanilad.
2. Kirilni lotinga o'girib, imloga chidamli (fuzzy) solishtirish: nom, toifa, brend; o'lchamlar (18x25, 1.8x16,
   2x14, 014) alohida va qat'iy solishtiriladi.
3. Ishonch past bo'lsa — Claude API mahsulot ro'yxatidan eng yaqinini tanlaydi (ANTHROPIC_API_KEY bo'lsa).
Har taxminga ishonch: yuqori / o'rta / past. Dastur Cliniccards'ga hech narsa yozmaydi.
"""
from __future__ import annotations

import json
import os
import re
from difflib import SequenceMatcher

_CYR = dict(zip("абвгдеёжзийклмнопрстуфхцчшщъыьэюяўқғҳ",
                ["a", "b", "v", "g", "d", "e", "yo", "j", "z", "i", "y", "k", "l", "m", "n", "o", "p", "r", "s", "t",
                 "u", "f", "x", "ts", "ch", "sh", "sh", "", "i", "", "e", "yu", "ya", "o", "q", "g", "h"]))

# so'z darajasidagi sinonimlar (lotinga o'girilgandan keyin): xodimlar shunday yozadi
SINONIM = {
    "quyon": "rabbit", "kuyon": "rabbit", "tulki": "fox", "maymun": "monkey", "olmaxon": "chipmunk",
    "jidko": "jidki", "jidkiy": "jidki", "ditki": "jidki", "jitki": "jidki", "suyuq": "jidki", "tekuchiy": "jidki",
    "tekuchi": "jidki", "tekuchyy": "jidki", "tekuchiy-": "jidki",
    "ortosol": "orthosolo", "ortosolo": "orthosolo", "orthosol": "orthosolo",
    "pradrafka": "protrafka", "protravka": "protrafka", "pratrafka": "protrafka", "protrahka": "protrafka",
    "elastic": "elastik", "rezinka": "elastik", "mikroimplant": "mikroimplant", "mikroimplat": "mikroimplant",
    "miniimplant": "mikroimplant", "vint": "mikroimplant", "izc": "mikroimplant",
    "bioedge": "bioedge", "bioadge": "bioedge", "intiolly": "initialloy", "initial": "initialloy",
    "niti": "niti", "nitinol": "niti", "verxniy": "upper", "verx": "upper", "tepa": "upper", "nijniy": "lower",
    "past": "lower", "pastki": "lower", "zanjir": "chain", "sep": "chain", "perchatka": "perchatka",
}
_NUMWORD = {"bitta": 1, "bir": 1, "ikkita": 2, "ikki": 2, "uchta": 3, "uch": 3, "to'rtta": 4, "tortta": 4,
            "beshta": 5, "besh": 5, "oltita": 6, "yettita": 7, "sakkizta": 8, "to'qqizta": 9, "o'nta": 10, "onta": 10}
_STOP = {"ta", "t", "dona", "sht", "shtuk", "pcs", "oldim", "olindi", "oldik", "va", "ham", "dan", "ga", "x"}


def translit(text: str) -> str:
    s = (text or "").lower().replace("ʻ", "'").replace("ʼ", "'").replace("’", "'").replace("‘", "'")
    return "".join(_CYR.get(ch, ch) for ch in s)


def _dims(s: str) -> tuple[str, list[tuple[float, ...]]]:
    """«18×25», «1.8/16», «2*14», «18 x 25» → o'lcham; matndan olib tashlanadi."""
    out = []

    def take(m):
        out.append(tuple(float(g.replace(",", ".")) for g in m.groups() if g))
        return " "
    s = re.sub(r"(\d+(?:[.,]\d+)?)\s*[x×х*/]\s*(\d+(?:[.,]\d+)?)(?:\s*[x×х*/]\s*(\d+(?:[.,]\d+)?))?", take, s)
    s = re.sub(r"\b(0\d{2})\b", lambda m: (out.append((float("0." + m.group(1)[1:]),)), " ")[1], s)  # 014 → sim o'lchami
    return s, out


def parse_line(raw: str) -> tuple[str, float]:
    """«16×16 Upper Niti - 2t» → («16×16 Upper Niti», 2). Son topilmasa 1."""
    s = (raw or "").strip()
    s = re.sub(r"\b(oldim|olindi|oldik|олдим|олинди)\b", " ", s, flags=re.I)
    dimsafe, _ = _dims(translit(s))          # o'lcham ichidagi raqamlar soni deb olinmasin
    qty = None
    unit = r"(?:ta|та|t|т|dona|дона|шт|штук|sht|pcs)"
    m = None
    for m in re.finditer(r"(?<![\d.,x×х*/])(\d+(?:[.,]\d+)?)\s*" + unit + r"(?![^\W\d_])", s, re.I):
        pass
    if m and _not_dim(s, m):
        qty, s = float(m.group(1).replace(",", ".")), s[:m.start()] + " " + s[m.end():]
    if qty is None:
        m = re.search(r"(?:^|\s)[x×х](\d+)\s*$", s, re.I) or re.search(r"[-–—:]\s*(\d+(?:[.,]\d+)?)\s*$", s)
        if m and _not_dim(s, m):
            qty, s = float(m.group(1).replace(",", ".")), s[:m.start()] + " "
    if qty is None:  # «ортосол 1» — oxirida yolg'iz son
        m = re.search(r"(?<![\d.,x×х*/])\s(\d{1,3})\s*$", s)
        if m and _not_dim(s, m):
            qty, s = float(m.group(1)), s[:m.start()] + " "
    if qty is None:
        for w, n in _NUMWORD.items():
            mm = re.search(rf"\b{re.escape(w)}\b", translit(s))
            if mm:
                qty = float(n)
                s = re.sub(rf"\b{re.escape(w)}\b", " ", translit(s))
                break
    name = " ".join(s.replace("—", " ").replace("–", " ").split()).strip(" -:.")
    del dimsafe
    return name or raw.strip(), qty if qty and qty > 0 else 1.0


def _not_dim(s: str, m) -> bool:
    before = s[:m.start(1)].rstrip()
    return not re.search(r"\d\s*[x×х*/]\s*$", before)


def _tokens(text: str) -> tuple[list[str], list[tuple[float, ...]]]:
    s, dims = _dims(translit(text))
    words = []
    for w in re.split(r"[^a-z0-9'.]+", s):
        w = w.strip(".'")
        if not w or w in _STOP or re.fullmatch(r"[\d.]+", w) and len(w) < 2:
            continue
        w = SINONIM.get(w, w)
        words.append(w)
    return words, dims


def _dim_eq(a: tuple, b: tuple) -> float:
    if len(a) != len(b):
        return 0.0
    if all(abs(x - y) < 1e-6 for x, y in zip(a, b)):
        return 1.0
    # 2.0/1.4 = 2×14, 1.8/12 = 1.8×12 (vergul o'rni farqi)
    if all(any(abs(x * k - y) < 1e-6 for k in (1, 10, 0.1)) for x, y in zip(a, b)):
        return 0.9
    return 0.0


def _word_sim(w: str, pw: list[str]) -> float:
    best = 0.0
    for p in pw:
        if w == p:
            return 1.0
        if len(w) >= 4 and len(p) >= 4 and (p.startswith(w) or w.startswith(p)):
            best = max(best, 0.9)
        r = SequenceMatcher(None, w, p).ratio()
        if r >= 0.72:
            best = max(best, r)
    return best


class Katalog:
    """Mahsulotlar ro'yxati: [{id, name, category, brand, unit, active, qty}]."""

    def __init__(self, products: list[dict]):
        self.items = []
        for p in products:
            words, dims = _tokens(" ".join(str(p.get(k) or "") for k in ("name", "category", "brand")))
            nwords, _ = _tokens(p.get("name") or "")
            self.items.append({**p, "_w": words, "_nw": set(nwords), "_d": dims,
                               "_j": "".join(w for w in nwords if not w.replace(".", "").isdigit())})
        self.by_id = {str(p["id"]): p for p in self.items}

    def score(self, name: str) -> list[tuple[float, dict]]:
        words, dims = _tokens(name)
        if not words and not dims:
            return []
        out = []
        for p in self.items:
            ws = [_word_sim(w, p["_w"]) for w in words]
            wscore = sum(ws) / len(ws) if ws else 0.6
            joined = "".join(w for w in words if not w.replace(".", "").isdigit())
            jr = SequenceMatcher(None, SINONIM.get(joined, joined), p["_j"]).ratio() if joined and p["_j"] else 0
            if jr >= 0.85:          # «Ortho solo» = orthosolo, «Bio-Edge» = bioedge
                wscore, ws = max(wscore, jr), [max(x, jr) for x in ws]
            if words and not any(x >= 0.72 for x in ws):
                continue
            if dims:
                d = max((_dim_eq(a, b) for a in dims for b in p["_d"]), default=None)
                if d is None:
                    dscore = 0.45          # qatorda o'lcham bor, mahsulotda yo'q
                elif d == 0:
                    dscore = 0.15          # o'lcham boshqa — deyarli boshqa mahsulot
                else:
                    dscore = d
                s = 0.55 * dscore + 0.45 * wscore
            else:
                s = wscore - (0.15 if p["_d"] and words and not any(w in p["_nw"] for w in words) else 0)
            # nomdagi so'zlar to'liq qoplanganligi (toifa/brend emas)
            cov = sum(1 for w in words if _word_sim(w, list(p["_nw"])) >= 0.72) / len(words) if words else 1
            # mahsulot nomidagi qo'shimcha so'zlar («Driver», «nasadka») — boshqa narsa bo'lishi mumkin
            own = [w for w in p["_nw"] if not w.replace(".", "").isdigit() and w not in ("oz", "mm")]
            rev = sum(1 for w in own if _word_sim(w, words) >= 0.72 or jr >= 0.85) / len(own) if own and words else 1
            s = min(s, 1.0) * (0.85 + 0.15 * cov) * (0.8 + 0.2 * rev)
            if p.get("active"):     # hozir skladda bor mahsulot ustun
                s += 0.03
            out.append((round(s, 3), p))
        out.sort(key=lambda t: (-t[0], t[1]["name"]))
        return out


def ishonch_of(top: list[tuple[float, dict]], name: str = "") -> str:
    if not top:
        return "past"
    s1 = top[0][0]
    s2 = top[1][0] if len(top) > 1 else 0
    if name and len(top) > 1 and not _tokens(name)[1] and top[0][1]["_d"] and top[1][1]["_d"] \
            and top[0][1]["_d"] != top[1][1]["_d"] and s1 - s2 < 0.1 and not top[0][1].get("active"):
        return "past"           # «Mikroimplant» — o'lchami yozilmagan, bir nechta o'lcham bor
    if s1 >= 0.85 and s1 - s2 >= 0.08:
        return "yuqori"
    if s1 >= 0.62 and s1 - s2 >= 0.029:
        return "o'rta"
    return "past"


def norm_key(name: str) -> str:
    """Alias kaliti: lotin, kichik harf, son va birliksiz, ortiqcha belgilarsiz."""
    s = translit(name)
    s = re.sub(r"[×х*/]", "x", s)
    return " ".join(re.sub(r"[^a-z0-9.x' ]+", " ", s).split())


def guess(katalog: Katalog, name: str, aliases: dict | None = None, ai=None) -> dict:
    """{product_id, score, ishonch, manba, nomzodlar:[id...]}"""
    key = norm_key(name)
    if aliases and key in aliases and str(aliases[key]) in katalog.by_id:
        return {"product_id": str(aliases[key]), "score": 1.0, "ishonch": "yuqori", "manba": "lug'at", "nomzodlar": []}
    top = katalog.score(name)
    ish = ishonch_of(top, name)
    res = {"product_id": str(top[0][1]["id"]) if top else None, "score": min(top[0][0], 1.0) if top else 0.0,
           "ishonch": ish, "manba": "fuzzy", "nomzodlar": [str(p["id"]) for _, p in top[:6]]}
    if ish == "past" and ai is not None:
        try:
            pid = ai(name, [p for _, p in top[:25]] or katalog.items)
        except Exception:
            pid = None
        if pid and str(pid) in katalog.by_id:
            res.update(product_id=str(pid), manba="claude", ishonch="o'rta" if str(pid) in res["nomzodlar"][:3] else "past")
        elif pid == "":
            res.update(product_id=None, manba="claude")
    if ish == "past" and res["score"] < 0.45:
        res["product_id"] = res["product_id"] if res["manba"] == "claude" else None
    return res


# --- Claude API (ixtiyoriy: ANTHROPIC_API_KEY bo'lsa) -------------------------------------------------
MODEL = os.getenv("SKLAD_AI_MODEL", "claude-opus-5-6")


def claude_picker():
    """Ishonch past qatorlar uchun Claude: mahsulot ro'yxatidan eng yaqinini tanlaydi. Kalit yo'q bo'lsa None."""
    if not os.getenv("ANTHROPIC_API_KEY"):
        return None
    try:
        import anthropic
    except ImportError:
        return None
    client = anthropic.Anthropic(max_retries=2, timeout=60)

    def pick(name: str, candidates: list[dict]) -> str | None:
        lst = "\n".join(f"{p['id']} | {p['name']} | {p.get('category') or ''} | {p.get('brand') or ''} | {p.get('unit') or ''}"
                        for p in candidates[:60])
        schema = {"type": "object", "additionalProperties": False, "required": ["product_id"],
                  "properties": {"product_id": {"type": "string"}}}
        resp = client.messages.create(
            model=MODEL, max_tokens=2000,
            output_config={"effort": "low", "format": {"type": "json_schema", "schema": schema}},
            system=("Siz ortodontiya klinikasi skladi yordamchisisiz. Xodim botga skladdan olgan narsasini erkin yozdi "
                    "(lotin yoki kirill, xato imlo, qisqartma bo'lishi mumkin). Ro'yxatdan aynan shu mahsulotni tanlang. "
                    "Ishonchingiz komil bo'lmasa yoki ro'yxatda yo'q bo'lsa, product_id ni bo'sh qoldiring."),
            messages=[{"role": "user", "content": f"Xodim yozgan: «{name}»\n\nMahsulotlar (id | nom | toifa | brend | birlik):\n{lst}"}],
        )
        if resp.stop_reason != "end_turn":
            return None
        text = next((b.text for b in resp.content if b.type == "text"), "")
        try:
            return str(json.loads(text).get("product_id") or "")
        except (ValueError, AttributeError):
            return None
    return pick


# ======================================================================================================
# Dastur bilan bog'lash: bazadagi mahsulotlar, lug'at, tekshiruvchi qarori, spisaniye nazorati
# ======================================================================================================
from datetime import date as _date, datetime as _datetime, timedelta as _td  # noqa: E402

ISH_UZ = {"yuqori": "yuqori", "o'rta": "o'rta", "past": "past"}
HOLAT_UZ = {"kutilmoqda": "tekshirilmagan", "togri": "to'g'ri", "tuzatildi": "tuzatildi", "olinmagan": "olinmagan",
            "takror": "takror (boshqa xodim ham yozgan)"}
ESLATMA = "12:00,18:00"


def enabled(db) -> bool:
    return db.meta("sklad_tanish") == "1"


def eslatma_vaqtlari(db) -> list[str]:
    return [t.strip() for t in (db.meta("sklad_eslatma") or ESLATMA).split(",") if re.fullmatch(r"\d\d:\d\d", t.strip())]


def boshi(db) -> str:
    return db.meta("sklad_nazorat_boshi") or "9999-12-31"


def katalog(db) -> Katalog:
    rows = db.q("SELECT id, name, category, unit, active, qty FROM products")
    return Katalog([dict(r) for r in rows])


def aliases(db) -> dict:
    return {r["kalit"]: r["product_id"] for r in db.q("SELECT kalit, product_id FROM sklad_alias")}


def fq(v) -> str:
    v = float(v or 0)
    return str(int(v)) if v.is_integer() else f"{v:.2f}".rstrip("0").rstrip(".")


def analyse(db, text: str, kat: Katalog | None = None, al: dict | None = None, ai=None) -> list[dict]:
    """Xodim matni → [{raw, name, qty, product_id, ishonch, manba, nomzodlar}] (bazaga yozmaydi)."""
    from stock import _re as _r
    kat = kat or katalog(db)
    al = aliases(db) if al is None else al
    out = []
    for raw in _r.split(r"[\n;]+", text or ""):
        raw = raw.strip(" \t•*")
        raw = re.sub(r"^\d{1,2}\s*[.)](?!\d)\s*", "", raw)
        if not raw.strip(" -–—.") or re.fullmatch(r"(?i)\s*(oldim|олдим|rahmat|рахмат)\s*", raw):
            continue
        name, qty = parse_line(raw)
        g = guess(kat, name, al, ai)
        out.append({"raw": raw, "name": name, "qty": qty, **g})
    return out


def process_report(db, rid: int, text: str, ai=None) -> list[int]:
    """Hisobot matnini qatorlarga bo'lib, taxmin bilan report_lines ga yozadi. Qator id lari."""
    rep = db.one("SELECT r.*, pe.name FROM reports r JOIN people pe ON pe.id=r.person_id WHERE r.id=?", (rid,))
    lines = analyse(db, text, ai=ai)
    ids = []
    with db.tx():
        for x in lines:
            takror = None
            if x["product_id"]:          # shu kuni boshqa xodim shu mahsulotni yozganmi — ikki marta sanalmasin
                t = db.conn.execute("""SELECT l.id FROM report_lines l JOIN reports r ON r.id=l.report_id
                                       WHERE r.day=? AND r.person_id<>? AND l.product_id=? AND l.takror_of IS NULL
                                         AND COALESCE(l.holat,'') NOT IN ('olinmagan') ORDER BY l.id LIMIT 1""",
                                    (rep["day"], rep["person_id"], x["product_id"])).fetchone()
                takror = t[0] if t else None
            cur = db.conn.execute(
                "INSERT INTO report_lines(report_id, raw, name, qty, product_id, ishonch, manba, taxmin_id, taxmin_qty, "
                "holat, takror_of) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (rid, x["raw"], x["name"], x["qty"], x["product_id"], x["ishonch"], x["manba"], x["product_id"], x["qty"],
                 "kutilmoqda", takror))
            ids.append(cur.lastrowid)
        db.conn.execute("UPDATE reports SET status='tekshiruvda', text=? WHERE id=?", (text.strip(), rid))
    return ids


def line(db, lid: int):
    return db.one("""SELECT l.*, r.day, r.person_id, pe.name AS person, p.name AS pname, p.unit,
                            tp.name AS tname, tp.unit AS tunit
                     FROM report_lines l JOIN reports r ON r.id=l.report_id JOIN people pe ON pe.id=r.person_id
                     LEFT JOIN products p ON p.id=l.product_id LEFT JOIN products tp ON tp.id=l.taxmin_id
                     WHERE l.id=?""", (lid,))


def line_text(db, x) -> str:
    """«Sevinch: «ортосол 1» → taxmin: orthosolo, 1 Jr (o'rta)»"""
    if x["pname"]:
        t = f"{x['pname']}, {fq(x['qty'])} {x['unit'] or 'ta'} ({x['ishonch'] or 'past'})"
    else:
        t = f"topilmadi — skladda bunday nom yo'q ({x['ishonch'] or 'past'})"
    s = f"{x['person']}: «{x['raw']}» → taxmin: {t}"
    if x["takror_of"]:
        o = line(db, x["takror_of"])
        if o:
            farq = "" if abs((o["qty"] or 0) - (x["qty"] or 0)) < 1e-9 else f" — soni farq qiladi: {fq(o['qty'])} va {fq(x['qty'])}"
            s += f"\n⚠️ {o['person']} ham shu kuni yozgan: «{o['raw']}»{farq}. Ikki marta sanalmaydi."
    return s


def decide(db, lid: int, holat: str, person: dict, product_id: str | None = None, qty: float | None = None) -> None:
    """Tekshiruvchi qarori. To'g'ri yoki tuzatilgan yozuv lug'atga tushadi (keyingi safar o'zi taniydi)."""
    x = line(db, lid)
    if not x:
        return
    pid = product_id if product_id is not None else x["product_id"]
    q = qty if qty is not None else x["qty"]
    if holat == "tuzatildi" and pid == x["taxmin_id"] and abs((q or 0) - (x["taxmin_qty"] or 0)) < 1e-9:
        holat = "togri"
    with db.tx():
        db.conn.execute("UPDATE report_lines SET holat=?, product_id=?, qty=?, tekshirdi=?, tekshirildi=? WHERE id=?",
                        (holat, pid if holat != "olinmagan" else x["product_id"], q, person["id"], _now(), lid))
        if holat in ("togri", "tuzatildi") and pid:
            key = norm_key(x["name"])
            db.conn.execute("""INSERT INTO sklad_alias(kalit, product_id, soni, kim, vaqt) VALUES(?,?,1,?,?)
                               ON CONFLICT(kalit) DO UPDATE SET product_id=excluded.product_id, soni=soni+1,
                               kim=excluded.kim, vaqt=excluded.vaqt""", (key, pid, person["name"], _now()))
        rid = x["report_id"]
        left = db.conn.execute("SELECT count(*) FROM report_lines WHERE report_id=? AND holat='kutilmoqda'", (rid,)).fetchone()[0]
        if not left:
            db.conn.execute("UPDATE reports SET status='tasdiqlandi', checked_by=?, checked_at=? WHERE id=?",
                            (person["id"], _now(), rid))


def _now() -> str:
    from db import now
    return now()


def confirmed(db, since: str | None = None) -> list:
    """Tasdiqlangan (spisat qilinishi kerak) qatorlar: tekshiruvchi «to'g'ri» yoki tuzatgan, takror emas."""
    return db.q("""SELECT l.*, r.day, pe.name AS person, p.name AS pname, p.unit FROM report_lines l
                   JOIN reports r ON r.id=l.report_id JOIN people pe ON pe.id=r.person_id
                   LEFT JOIN products p ON p.id=l.product_id
                   WHERE l.holat IN ('togri','tuzatildi') AND l.product_id IS NOT NULL AND l.takror_of IS NULL
                     AND r.day >= ? ORDER BY r.day, l.id""", (since or boshi(db),))


def writeoffs(conn, since: str) -> list[tuple]:
    """Cliniccards WRITE_OFF nakladnoylari: [(sana, product_id, soni, raqam)]."""
    return [tuple(r) for r in conn.execute(
        """SELECT substr(i.date,1,10), it.product_id, it.count, i.number FROM stock_invoices i
           JOIN stock_invoice_items it ON it.invoice_id=i.id
           WHERE upper(i.type) LIKE 'WRITE%' AND substr(i.date,1,10) >= ? ORDER BY i.date, i.id""", (since,))]


def compare(db, conn) -> dict:
    """Tasdiqlangan ro'yxat ↔ Cliniccards spisaniyesi (shu mahsulot, shu kun yoki keyin). Har mahsulot bo'yicha
    eng eski qatordan boshlab taqsimlanadi. report_lines.spisat yangilanadi.
    {missing: [qator...], done_now: [qator...], extra: [{product_id, name, soni, sanalar}]}"""
    since = boshi(db)
    rows = confirmed(db, since)
    wo = writeoffs(conn, since) if conn is not None else []
    by_prod: dict[str, list] = {}
    for d, pid, cnt, num in wo:
        by_prod.setdefault(str(pid), []).append([d, float(cnt or 0), num])
    missing, done_now = [], []
    alloc = {}
    for x in rows:
        need = float(x["qty"] or 0)
        got = 0.0
        for w in by_prod.get(str(x["product_id"]), []):
            if w[1] <= 1e-9 or w[0] < x["day"]:
                continue
            take = min(w[1], need - got)
            w[1] -= take
            got += take
            if got >= need - 1e-9:
                break
        alloc[x["id"]] = got
        if got >= need - 1e-9:
            if not x["spisat_at"]:
                done_now.append(x)
        else:
            missing.append({**dict(x), "spisat": got, "farq": need - got})
    with db.tx():
        for x in rows:
            got = alloc[x["id"]]
            full = got >= float(x["qty"] or 0) - 1e-9
            db.conn.execute("UPDATE report_lines SET spisat=?, spisat_at=CASE WHEN ? THEN COALESCE(spisat_at, ?) ELSE NULL END "
                            "WHERE id=?", (got, int(full), _now(), x["id"]))
    names = {r["id"]: (r["name"], r["unit"]) for r in db.q("SELECT id, name, unit FROM products")}
    extra = []
    for pid, ws in by_prod.items():
        left = [w for w in ws if w[1] > 1e-9]
        if left:
            nm, un = names.get(pid, (pid, ""))
            extra.append({"product_id": pid, "name": nm, "unit": un, "soni": sum(w[1] for w in left),
                          "sanalar": sorted({w[0] for w in left})})
    return {"missing": missing, "done_now": done_now, "extra": extra}


def overdraw(db) -> list:
    """Spisat soni kirimdan katta: skladdagi qoldiq manfiy (masalan Rabbit elastik −1 275)."""
    return db.q("SELECT id, name, unit, qty FROM products WHERE qty < -1e-9 ORDER BY qty")


def _age_h(x) -> float:
    t = x.get("tekshirildi") if isinstance(x, dict) else x["tekshirildi"]
    try:
        return (_datetime.fromisoformat(_now()) - _datetime.fromisoformat(t)).total_seconds() / 3600
    except (TypeError, ValueError):
        return 0.0


def missing_text(rows: list) -> str:
    out = ["⏰ Cliniccards'da spisat qilinmagan (tasdiqlangan):"]
    for x in rows[:40]:
        out.append(f"• {x['pname']}: tasdiqlangan {fq(x['qty'])} {x['unit'] or ''}, Cliniccards'da {fq(x['spisat'])}, "
                   f"farq {fq(x['farq'])} — {x['person']}, {_dmy(x['day'])}")
    if len(rows) > 40:
        out.append(f"… yana {len(rows) - 40} ta")
    return "\n".join(out)


def reverse_text(extra: list, over: list) -> str:
    out = []
    if extra:
        out.append("🔁 Cliniccards'da spisat bor, lekin tasdiqlangan ro'yxatda yo'q:")
        out += [f"• {e['name']}: {fq(e['soni'])} {e['unit'] or ''} ({', '.join(_dmy(d) for d in e['sanalar'][:5])})"
                for e in extra[:30]]
    if over:
        out.append("📛 Spisat soni kirimdan katta (skladda qoldiq manfiy):")
        out += [f"• {p['name']}: qoldiq {fq(p['qty'])} {p['unit'] or ''}" for p in over[:30]]
    return "\n".join(out)


def _dmy(d: str) -> str:
    try:
        return _date.fromisoformat(str(d)[:10]).strftime("%d.%m.%Y")
    except ValueError:
        return str(d)


def week_stats(db, dan: str, gacha: str) -> dict:
    rows = db.q("""SELECT l.holat, l.ishonch, l.manba, count(*) n FROM report_lines l JOIN reports r ON r.id=l.report_id
                   WHERE substr(l.tekshirildi,1,10) BETWEEN ? AND ? AND l.holat IN ('togri','tuzatildi','olinmagan')
                   GROUP BY l.holat, l.ishonch, l.manba""", (dan, gacha))
    st = {"togri": 0, "tuzatildi": 0, "olinmagan": 0, "ishonch": {}}
    for r in rows:
        st[r["holat"]] += r["n"]
        d = st["ishonch"].setdefault(r["ishonch"] or "past", {"togri": 0, "tuzatildi": 0, "olinmagan": 0})
        d[r["holat"]] += r["n"]
    st["kutilmoqda"] = db.one("""SELECT count(*) n FROM report_lines l JOIN reports r ON r.id=l.report_id
                                 WHERE l.holat='kutilmoqda' AND r.day <= ?""", (gacha,))["n"]
    st["jami"] = st["togri"] + st["tuzatildi"] + st["olinmagan"]
    return st


def week_text(st: dict, dan: str, gacha: str) -> str:
    j = st["jami"] or 1
    s = [f"📊 Sklad taxminlari, {_dmy(dan)}–{_dmy(gacha)}:",
         f"Tekshirildi: {st['jami']} ta qator",
         f"✅ To'g'ri: {st['togri']} ({round(100 * st['togri'] / j)}%)",
         f"✏️ Xato (tuzatildi): {st['tuzatildi']} ({round(100 * st['tuzatildi'] / j)}%)",
         f"🚫 Olinmagan: {st['olinmagan']}"]
    for k in ("yuqori", "o'rta", "past"):
        d = st["ishonch"].get(k)
        if d:
            s.append(f"  ishonch {k}: to'g'ri {d['togri']}, xato {d['tuzatildi']}, olinmagan {d['olinmagan']}")
    s.append(f"Hali tekshirilmagan: {st['kutilmoqda']}")
    return "\n".join(s)
