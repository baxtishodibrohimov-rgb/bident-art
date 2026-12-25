"""Moliya: xarajatlarning 4 toifasi — Oylik, Laboratoriya, Material, Boshqa (faqat ko'rinish, bazadagi pul o'zgarmaydi).

Oylik — faqat oylik oluvchilar ro'yxatidagi 6 ta oluvchiga (ishxona ham shu yerda). Qolganlari Cliniccards kategoriyasi
bo'yicha: «Laboratoriya» → Laboratoriya; Material (xo'jalik va qarzlardan tashqari) → Material; qolgani → Boshqa.
Oylik oluvchilar ro'yxati Sozlamalarda o'zgaradi (meta moliya_oylik, har qatorda bitta nom).
"""
from __future__ import annotations

TOIFALAR = ("Oylik", "Laboratoriya", "Material", "Boshqa")
OYLIK_STANDART = ("Ahrorxon Sobirov", "Abdulatif", "Senich", "Dilnoza", "Havoxon", "Ishxona (Saidahmad aka)")
_AP = str.maketrans({"ʻ": "'", "ʼ": "'", "‘": "'", "’": "'", "`": "'"})


def key(v) -> str:
    return " ".join(str(v or "").translate(_AP).casefold().split())


def oylik_names(db) -> list[str]:
    raw = db.meta("moliya_oylik") if db is not None else None
    names = [x.strip() for x in (raw or "").splitlines() if x.strip()]
    return names or list(OYLIK_STANDART)


def classify(oluvchi, cat, sub, oylik_keys: set[str]) -> str:
    if key(oluvchi) in oylik_keys:
        return "Oylik"
    c, s = key(cat), key(sub)
    if "labor" in s or "labar" in s or "labor" in c:
        return "Laboratoriya"
    if "material" in c and not any(w in s for w in ("xo'jalik", "xojalik", "qarz")):
        return "Material"
    return "Boshqa"


def odd_salary(oluvchi, cat, sub, oylik_keys: set[str]) -> bool:
    """Oylik deb yozilgan, lekin oluvchi oylik ro'yxatida yo'q (masalan SAROY → «Shifokor oyligi»)."""
    return key(oluvchi) not in oylik_keys and ("oylik" in key(cat) or "oylig" in key(sub))
