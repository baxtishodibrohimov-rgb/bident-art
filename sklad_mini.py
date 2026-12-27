"""Sklad tortmalari (bo'limlar), mahsulot rasmlari va Telegram Mini App (hamshiralar uchun rasmli tanlash).

- Tortmalar ro'yxati meta «sklad_tortmalar» da (har qatorda bittasi); mahsulotning tortmasi products.tortma.
- Mini App: bot ichida ochiladigan sahifa. Telegram initData imzosi bot tokeni bilan tekshiriladi, foydalanuvchi
  people.chat_id bo'yicha topiladi. Tanlangan mahsulotlar report_lines ga to'g'ridan-to'g'ri (taxminsiz) yoziladi.
- Rasmni Claude (MCP) URL bilan qo'yishi: faqat https, faqat rasm, jurnalga tushadi, bekor qilinadi.
Qoldiq va pul yozuvlariga tegmaydi.
"""
from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import os
import socket
import time
from urllib.parse import parse_qsl, urlparse

from db import DB, now

TORTMA_STANDART = "1-tortma\n2-tortma\n3-tortma\n4-tortma\n5-tortma"
MAX_PHOTO = 1_500_000
IMG_MAGIC = ((b"\xff\xd8\xff", "image/jpeg"), (b"\x89PNG\r\n\x1a\n", "image/png"), (b"GIF8", "image/gif"))


def sayt_url() -> str:
    return (os.environ.get("SAYT_URL") or "https://hisobot.tishduxtir.com").rstrip("/")


def tortmalar(db: DB) -> list[str]:
    raw = db.meta("sklad_tortmalar")
    raw = TORTMA_STANDART if raw is None else raw
    out = []
    for t in raw.splitlines():
        t = " ".join(t.split())[:40]
        if t and t not in out:
            out.append(t)
    return out


def set_tortmalar(db: DB, text: str) -> None:
    db.set_meta("sklad_tortmalar", "\n".join(" ".join(t.split())[:40] for t in str(text).splitlines() if t.strip()))


def tortma_of(p, tl: list[str]) -> str:
    """Qo'lda qo'yilgan tortma; bo'lmasa Cliniccards kategoriyasi tortma nomi bilan bir xil bo'lsa — o'sha."""
    if p["tortma"] in tl:
        return p["tortma"]
    return p["category"] if (p["category"] or "") in tl else ""


def set_tortma(db: DB, pid: str, tortma: str | None) -> None:
    t = " ".join(str(tortma or "").split())[:40] or None
    db.run("UPDATE products SET tortma=? WHERE id=?", (t, pid))


# --- plitka yorlig'i: dugalar va mikroimplantlarning razmeri katta, tagida turi --------------------
import re as _re

_SIZE = _re.compile(r"(\d+(?:[.,]\d+)?)\s*([x×х/])\s*(\d+(?:[.,]\d+)?)", _re.I)
_KIND = (("niti", "NiTi"), ("bioedge", "BioEdge"), ("bioadge", "BioEdge"), ("ss", "SS"), ("gc", "BioEdge"))
_SKIP = {"mikroimplant", "mikroimplat", "implant", "upper", "lower", "ss", "niti", "bioedge", "bioadge", "duga"}


def auto_label(name: str, category: str = "") -> tuple[str, str] | None:
    """«18x25 upper ss» (SS) → ('18x25', 'SS · upper'); «marpe Mikroimplant 1.8/12» → ('1.8/12', 'Marpe').
    Faqat dugalar (NiTi, SS, BioEdge/gc, duga) va mikroimplantlar uchun."""
    text = f"{category or ''} {name or ''}".lower()
    words = _re.findall(r"[a-zа-я']+", text)
    implant = any(w.startswith(("mikroimpl", "implant")) for w in words) or "psm" in words
    kind = next((v for k, v in _KIND if k in words), None)
    if not (implant or kind or "duga" in words):
        return None
    m = _SIZE.search(name or "")
    if not m:
        return None
    a, sep, b = m.group(1).replace(",", "."), m.group(2).lower(), m.group(3).replace(",", ".")
    big = f"{a}{'/' if sep == '/' else 'x'}{b}"
    side = next((w for w in ("upper", "lower") if w in words), "")
    if implant:
        brand = next((w for w in _re.findall(r"[A-Za-z]+", name or "") if w.lower() not in _SKIP), "")
        sub = brand.upper() if len(brand) <= 3 else brand.capitalize()
    else:
        sub = kind or ""
    return big, " · ".join(x for x in (sub, side) if x)


def label(p: dict) -> tuple[str, str]:
    """Qo'lda yozilgani ustun; bo'lmasa avtomatik; bo'lmasa ('', '')."""
    p = dict(p)
    a = auto_label(p.get("name", ""), p.get("category", "")) or ("", "")
    return (p.get("yorliq") or a[0], p.get("yorliq_turi") or a[1]) if (p.get("yorliq") or p.get("yorliq_turi")) else a


def set_label(db: DB, pid: str, big: str | None, sub: str | None) -> None:
    db.run("UPDATE products SET yorliq=?, yorliq_turi=? WHERE id=?",
           (" ".join(str(big or "").split())[:20] or None, " ".join(str(sub or "").split())[:30] or None, pid))


# --- rasm havolasi (Mini App uchun imzolangan, login so'ralmaydi) ---------------------------
def _secret() -> bytes:
    return (os.environ.get("TELEGRAM_BOT_TOKEN") or os.environ.get("SECRET_KEY") or "bident").encode()


def photo_sig(pid: str) -> str:
    return hmac.new(_secret(), f"rasm:{pid}".encode(), hashlib.sha256).hexdigest()[:20]


def photo_ok(pid: str, sig: str) -> bool:
    return hmac.compare_digest(photo_sig(pid), sig or "")


# --- Telegram WebApp initData ---------------------------------------------------------------
def check_init(init: str, token: str | None = None, max_age: int = 24 * 3600) -> dict | None:
    """Telegram imzosi to'g'ri bo'lsa — user (dict), aks holda None."""
    token = token if token is not None else os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token or not init:
        return None
    data = dict(parse_qsl(init, keep_blank_values=True))
    got = data.pop("hash", "")
    check = "\n".join(f"{k}={v}" for k, v in sorted(data.items()))
    key = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    if not hmac.compare_digest(hmac.new(key, check.encode(), hashlib.sha256).hexdigest(), got):
        return None
    try:
        if max_age and time.time() - int(data.get("auth_date", "0")) > max_age:
            return None
        return json.loads(data.get("user") or "null")
    except (ValueError, TypeError):
        return None


def catalog(db: DB) -> dict:
    photos = {r["product_id"] for r in db.q("SELECT product_id FROM product_photos")}
    tl = tortmalar(db)
    items = []
    for p in db.q("SELECT id, name, unit, qty, tortma, category, yorliq, yorliq_turi FROM products WHERE active=1 ORDER BY name"):
        big, sub = label(p)
        items.append({"katta": big, "turi": sub, "id": p["id"], "name": p["name"], "unit": p["unit"] or "ta", "qty": p["qty"],
                      "tortma": tortma_of(p, tl),
                      "rasm": f"/mini/rasm/{p['id']}?k={photo_sig(p['id'])}" if p["id"] in photos else None})
    return {"tortmalar": tl, "items": items}


def save_picked(db: DB, person: dict, items: list) -> tuple[int, list[int]]:
    """Mini App'dan tanlangan [{id, qty}] → bugungi hisobot va report_lines. (report_id, line ids)."""
    from db import today
    import sklad_tanish
    clean = []
    for it in items or []:
        try:
            pid, q = str(it["id"]), float(it["qty"])
        except (KeyError, TypeError, ValueError):
            continue
        if q <= 0 or q > 10000:
            continue
        p = db.one("SELECT id, name, unit FROM products WHERE id=? AND active=1", (pid,))
        if p:
            clean.append((p, q))
    if not clean:
        raise ValueError("Hech narsa tanlanmagan")
    day = today()
    rep = db.one("SELECT id FROM reports WHERE person_id=? AND day=? AND status IN ('soraldi','kiritilmoqda') "
                 "ORDER BY id DESC LIMIT 1", (person["id"], day))
    tanish = sklad_tanish.enabled(db)
    ids = []
    with db.tx():
        rid = rep["id"] if rep else db.conn.execute(
            "INSERT INTO reports(person_id, day, status, created_at) VALUES(?,?,?,?)",
            (person["id"], day, "kiritilmoqda", now())).lastrowid
        text = []
        for p, q in clean:
            qs = f"{q:g}"
            raw = f"{p['name']} {qs} {p['unit'] or 'ta'}"
            text.append(raw)
            takror = None
            if tanish:
                t = db.conn.execute("""SELECT l.id FROM report_lines l JOIN reports r ON r.id=l.report_id
                                       WHERE r.day=? AND r.person_id<>? AND l.product_id=? AND l.takror_of IS NULL
                                         AND COALESCE(l.holat,'') NOT IN ('olinmagan') ORDER BY l.id LIMIT 1""",
                                    (day, person["id"], p["id"])).fetchone()
                takror = t[0] if t else None
            cur = db.conn.execute(
                "INSERT INTO report_lines(report_id, raw, name, qty, product_id, ishonch, manba, taxmin_id, taxmin_qty, "
                "holat, takror_of) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (rid, raw, p["name"], q, p["id"], "yuqori", "tanlov", p["id"], q, "kutilmoqda" if tanish else None, takror))
            ids.append(cur.lastrowid)
        db.conn.execute("UPDATE reports SET status=?, text=? WHERE id=?",
                        ("tekshiruvda" if tanish else "adminda", "\n".join(text), rid))
    return rid, ids


# --- Claude: rasmni URL dan qo'yish (jurnal + bekor qilish) ------------------------------------
class PhotoError(ValueError):
    pass


def _public_host(host: str) -> bool:
    try:
        for info in socket.getaddrinfo(host, 443):
            ip = ipaddress.ip_address(info[4][0])
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
                return False
        return True
    except (socket.gaierror, ValueError):
        return False


def fetch_image(url: str, get=None) -> tuple[bytes, str]:
    u = urlparse(str(url or "").strip())
    if u.scheme != "https" or not u.hostname:
        raise PhotoError("Faqat https:// bilan boshlanadigan rasm havolasi")
    if get is None:
        if not _public_host(u.hostname):
            raise PhotoError("Bu manzildan rasm olinmaydi")
        import httpx
        with httpx.Client(timeout=20, follow_redirects=False, headers={"User-Agent": "bident-art/1"}) as c:
            r = c.get(u.geturl())
            if r.status_code != 200:
                raise PhotoError(f"Rasm yuklanmadi (HTTP {r.status_code})")
            raw = r.content
    else:
        raw = get(u.geturl())
    if len(raw) > MAX_PHOTO:
        raise PhotoError("Rasm juda katta (1,5 MB dan ko'p)")
    for magic, mime in IMG_MAGIC:
        if raw.startswith(magic):
            return raw, mime
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return raw, "image/webp"
    raise PhotoError("Bu havola rasm emas (jpeg/png/webp/gif kerak)")


def decode_image(b64: str) -> tuple[bytes, str]:
    """rasm_base64: toza base64 yoki «data:image/png;base64,...»."""
    import base64
    import binascii
    s = str(b64 or "").strip()
    if s.startswith("data:"):
        s = s.split(",", 1)[-1]
    s = "".join(s.split())
    if len(s) > MAX_PHOTO * 4 // 3 + 8:
        raise PhotoError("Rasm juda katta (1,5 MB dan ko'p)")
    try:
        raw = base64.b64decode(s, validate=True)
    except (binascii.Error, ValueError):
        raise PhotoError("rasm_base64 noto'g'ri (base64 emas)")
    if len(raw) > MAX_PHOTO:
        raise PhotoError("Rasm juda katta (1,5 MB dan ko'p)")
    for magic, mime in IMG_MAGIC:
        if raw.startswith(magic):
            return raw, mime
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return raw, "image/webp"
    raise PhotoError("Bu rasm emas (jpeg/png/webp/gif kerak)")


def set_photo(db: DB, pid: str, url: str | None, kim: str | None, manba: str = "claude", get=None,
              b64: str | None = None) -> dict:
    import ichki
    p = db.one("SELECT id, name FROM products WHERE id=?", (str(pid),))
    if not p:
        raise PhotoError(f"{pid} raqamli mahsulot topilmadi")
    if b64 and url:
        raise PhotoError("rasm_url yoki rasm_base64 — faqat bittasini bering")
    if b64:
        raw, mime = decode_image(b64)
        url = "(fayl)"
    elif url:
        raw, mime = fetch_image(url, get)
    else:
        raise PhotoError("rasm_url yoki rasm_base64 kerak")
    kim = ichki._who(kim, manba)
    with db.lock:
        old = db.one("SELECT * FROM product_photos WHERE product_id=?", (p["id"],))
        inbox = None
        if old:                       # eski rasm yo'qolmaydi — bulutchaga, bekor qilinsa qaytadi
            inbox = db.run("INSERT INTO photo_inbox(mime, data, caption, created_at) VALUES(?,?,?,?)",
                           (old["mime"], old["data"], f"avval: {p['name']}", now()))
        db.run("INSERT INTO product_photos(product_id, mime, data, updated_at) VALUES(?,?,?,?) "
               "ON CONFLICT(product_id) DO UPDATE SET mime=excluded.mime, data=excluded.data, updated_at=excluded.updated_at",
               (p["id"], mime, raw, now()))
        jid = ichki.journal(db, kim, manba, "mahsulot_rasmi", "product_photos", p["id"],
                            {"bulutcha_id": inbox} if inbox else None, {"url": str(url)[:300], "hajm": len(raw)},
                            f"«{p['name']}» rasmi")
    return {"mahsulot_id": p["id"], "mahsulot": p["name"], "hajm_kb": round(len(raw) / 1024), "eski_rasm_bulutchada": bool(inbox),
            "jurnal_id": jid, "kim": kim}


def undo_photo(db: DB, j: dict) -> str:
    pid = j["yozuv_id"]
    eski = json.loads(j["eski"] or "null") or {}
    with db.tx():
        db.conn.execute("DELETE FROM product_photos WHERE product_id=?", (pid,))
        ib = eski.get("bulutcha_id")
        row = db.conn.execute("SELECT * FROM photo_inbox WHERE id=?", (ib,)).fetchone() if ib else None
        if row:
            db.conn.execute("INSERT INTO product_photos(product_id, mime, data, updated_at) VALUES(?,?,?,?)",
                            (pid, row["mime"], row["data"], now()))
            db.conn.execute("DELETE FROM photo_inbox WHERE id=?", (ib,))
    return "Rasm olib tashlandi" + (", eski rasm qaytarildi" if row else "")
