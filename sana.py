"""Cliniccards sanalarini aniq o'qish.

Cliniccards kassa harakatida (/cash-flow-operations) sanani klinika sozlamasidagi ko'rinishda beradi:
bu klinikada «dd.mm.yyyy» (05.03.2026 = 5-mart). API hujjatidagi namuna esa «01.21.2025» (mm.dd).
Kuni 12 dan katta bo'lsa farqi ko'rinadi, kichik bo'lsa (05.03) ikki xil o'qish mumkin — eski kod
«mm.dd» ni birinchi sinab, 05.03.2026 ni 2026-05-03 qilib qo'ygan.

Endi tartib:
1. «YYYY-MM-DD» — o'zi.
2. Bir xil javobdagi barcha sanalardan klinika tartibi aniqlanadi (biror sanada birinchi son > 12 → dd.mm;
   ikkinchi son > 12 → mm.dd); aniqlab bo'lmasa — CLINICCARDS_SANA (standart «dmy»).
3. So'ralgan davr (from/to) ma'lum bo'lsa, ikki o'qishdan faqat bittasi davr ichida bo'lsa — o'shasi.
"""
from __future__ import annotations

import os
import re
from collections.abc import Iterable
from datetime import date

_ISO = re.compile(r"^(\d{4})-(\d{1,2})-(\d{1,2})")
_DOT = re.compile(r"^(\d{1,2})[./-](\d{1,2})[./-](\d{4})")
DATE_FIELDS = ("date_issued", "date")


def default_order() -> str:
    return "mdy" if os.environ.get("CLINICCARDS_SANA", "dmy").strip().lower() == "mdy" else "dmy"


def _make(y: int, m: int, d: int) -> date | None:
    try:
        return date(y, m, d)
    except ValueError:
        return None


def detect_order(values: Iterable) -> str | None:
    """Javobdagi sanalardan klinika tartibi: 'dmy', 'mdy' yoki None (aniqlab bo'lmadi / aralash)."""
    dmy = mdy = False
    for v in values:
        m = _DOT.match(str(v or "").strip())
        if not m:
            continue
        a, b = int(m.group(1)), int(m.group(2))
        dmy |= a > 12
        mdy |= b > 12
    if dmy != mdy:
        return "dmy" if dmy else "mdy"
    return None


def parse_day(value, lo: date | None = None, hi: date | None = None, order: str | None = None) -> str:
    """Sana → 'YYYY-MM-DD' ('' — o'qib bo'lmasa)."""
    raw = str(value or "").strip()
    m = _ISO.match(raw)
    if m:
        d = _make(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        return d.isoformat() if d else ""
    m = _DOT.match(raw)
    if not m:
        return ""
    a, b, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
    as_dmy, as_mdy = _make(y, b, a), _make(y, a, b)
    if not as_dmy or not as_mdy or as_dmy == as_mdy:
        d = as_dmy or as_mdy
        return d.isoformat() if d else ""
    if lo and hi:
        inside = [d for d in (as_dmy, as_mdy) if lo <= d <= hi]
        if len(inside) == 1:
            return inside[0].isoformat()
    return (as_mdy if (order or default_order()) == "mdy" else as_dmy).isoformat()


def normalize(rows: list[dict], lo: date | None = None, hi: date | None = None,
              fields: tuple[str, ...] = DATE_FIELDS, order: str | None = None) -> list[dict]:
    """API javobidagi sanalarni joyida 'YYYY-MM-DD' ga o'giradi (bir so'rov javobi — bitta davr)."""
    order = order or detect_order(r.get(f) for r in rows if isinstance(r, dict) for f in fields)
    for r in rows:
        if not isinstance(r, dict):
            continue
        for f in fields:
            if r.get(f) and _DOT.match(str(r[f]).strip()):
                parsed = parse_day(r[f], lo, hi, order)
                if parsed:
                    r[f] = parsed + str(r[f]).strip()[10:]
    return rows
