"""Botga kelgan xabarlarni yozib borish va turini aniqlash (tushum / material / qabul / boshqa)."""
from __future__ import annotations

import re

from db import DB, now

_NUM = re.compile(r"(?<![\d])(\d{1,3}(?:[ .,\u00a0]\d{3})+|\d+(?:[.,]\d+)?)\s*"
                  r"(mln|million|миллион|млн|mlrd|ming|минг|тысяч|тыс|k|к)?(?![a-zа-я])", re.I)
_TUSHUM = re.compile(r"tushum|тушум|kassa|касса|naqd|нақд|наличн|terminal|терминал|plastik|click|payme|uzum|"
                     r"perechis|перечис|so['ʻ’`]?m\b|сўм|сум|jami|umumiy|tushdi|тушди|выручк", re.I)
_QABUL = re.compile(r"qabul|қабул|прием|keldi|келди|kelmadi|келмади|kelmaydi|yozil|ёзил|ko['ʻ’`]?chir|кўчир|"
                    r"bekor|бекор|отмен|bemor|бемор|пациент|navbat|запис", re.I)
_MATERIAL = re.compile(r"sklad|склад|oldim|олдим|material|материал|ishlatdim|ишлатдим|tugadi|тугади|qoldi\b", re.I)
_JAMI = re.compile(r"(jami|umumiy|hammasi|итого|всего|жами)\D{0,12}$", re.I)


def amounts(text: str) -> list[tuple[float, bool]]:
    """Matndagi pul summalari: [(summa, 'jami' so'zidan keyinmi)]. 1000 dan kichik birliksiz sonlar olinmaydi."""
    out = []
    for m in _NUM.finditer(text or ""):
        raw, unit = m.group(1), (m.group(2) or "").lower()
        if re.search(r"[ .,\u00a0]\d{3}$", raw) and not re.fullmatch(r"\d+[.,]\d{1,2}", raw):
            value = float(re.sub(r"[ .,\u00a0]", "", raw))
        else:
            value = float(raw.replace(",", "."))
        if unit in ("mln", "million", "миллион", "млн"):
            value *= 1_000_000
        elif unit == "mlrd":
            value *= 1_000_000_000
        elif unit:
            value *= 1000
        if value >= 1000 or unit:
            out.append((value, bool(_JAMI.search(text[:m.start()]))))
    return out


def tushum_summa(text: str) -> float | None:
    found = amounts(text)
    if not found:
        return None
    total = [v for v, is_total in found if is_total]
    return total[-1] if total else sum(v for v, _ in found)


def classify(text: str, step: str | None = None) -> tuple[str, float | None]:
    t = text or ""
    if step == "list":
        return "material", None
    if _TUSHUM.search(t) and amounts(t):
        return "tushum", tushum_summa(t)
    if _MATERIAL.search(t):
        return "material", None
    if _QABUL.search(t):
        return "qabul", None
    if amounts(t) and not re.search(r"\d+\s*(ta|dona|шт|та)\b", t, re.I):
        return "tushum", tushum_summa(t)   # faqat summa yozilgan bo'lsa ham — tushum
    return "boshqa", None


def staff_for(db: DB, tg_id: int) -> tuple[str | None, str]:
    row = db.one("SELECT staff_id, staff_ism FROM tg_staff WHERE tg_id=?", (tg_id,))
    return (row["staff_id"], row["staff_ism"]) if row else (None, "")


def log(db: DB, msg: dict, step: str | None = None) -> int:
    """Xabarni bot_xabarlari ga yozadi; qaytaradi: yozuv id si (javob keyin shu qatorga qo'shiladi)."""
    user = msg.get("from") or {}
    chat_id = msg["chat"]["id"]
    tg_id = int(user.get("id") or chat_id)
    text = (msg.get("text") or msg.get("caption") or "").strip()
    if msg.get("photo") or msg.get("document"):
        text = ("[rasm] " if msg.get("photo") else "[fayl] ") + text
    name = " ".join(x for x in (user.get("first_name"), user.get("last_name")) if x)
    if user.get("username"):
        name = f"{name} @{user['username']}".strip()
    import tgusers
    tgusers.touch(db, user, chat_id)
    person = tgusers.person_of(db, tg_id)
    try:
        import ichki
        ichki.auto_link(db, tg_id, person["name"] if person else "", name.split(" @")[0])
    except Exception:
        pass
    who = tgusers.identity(db, tg_id)
    tur, summa = classify(text, step) if not text.startswith("/") else ("boshqa", None)
    # xodim/staff — yozilgan paytdagi holat; o'qishda (bot_messages) har doim joriy bog'lanishdan olinadi
    return db.run("""INSERT INTO bot_xabarlari(vaqt, tg_id, tg_ism, person_id, xodim, staff_id, staff_ism, matn, tur, summa)
                     VALUES(?,?,?,?,?,?,?,?,?,?)""",
                  (now(), tg_id, name, person["id"] if person else None, who["ism"] if who["ism_asosi"] != "telegram" else "",
                   who["staff_id"], who["staff_ism"], text, tur, summa))


def add_reply(db: DB, row_id: int, text: str) -> None:
    db.run("UPDATE bot_xabarlari SET javob = CASE WHEN javob='' THEN ? ELSE javob || char(10) || ? END WHERE id=?",
           (text, text, row_id))
