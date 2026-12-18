"""Klinika moliyasi: o'zgarmas ulushlar, xarajatlar tarkibi, sof foyda, shifokorlarga berilgan maosh.

Qoidalar («Sozlamalar» sahifasida o'zgartiriladi):
- Klinika ulushi — kassaga tushgan pulning X% (standart 20%).
- Har bir shifokorning ulushi — unga shu davrda tushgan pulning o'z foizi (standart 25%).
- Hamshiralar — kunlik summa × kelgan kunlar.

Xarajatlar = klinika ulushi + shifokorlar maoshi + hamshiralar maoshi + material schyotlari.
Sof foyda = kassa − klinika ulushi − investor ulushi − shifokorlar maoshi − hamshiralar maoshi − amalda to'langan material puli.

Cliniccards'dagi «Ishxona → Ishxonaga» hamda oylik yozuvlari auditda ko'rsatiladi.
Qolgan xarajatlar material rasxodga kiradi.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from html import unescape

from report import money

CLINIC_PCT = Decimal(20)
DOCTOR_PCT = Decimal(25)
EXPENSE_BUDGET_PCT = Decimal(100) - CLINIC_PCT - DOCTOR_PCT

SALARY_WORDS = ("зарплат", "заработ", "maosh", "oylik", "salary", "payroll")
AUDIT_LABELS = {"clinic": "Klinikaga berilgan", "assistants": "Assistentlar oyligi",
                "doctors": "Shifokorlar oyligi"}
SPENDING_CATEGORIES = {
    ("ishxona", "ishxonaga"): "clinic",
    ("ishxona", "oshxonaga"): "material",
    ("oyliklar", "asistentlar oyligi"): "assistants",
    ("oyliklar", "assistentlar oyligi"): "assistants",
    ("oyliklar", "shifokor oyligi"): "doctors",
    ("заработная плата", "заработная плата ассистентов"): "assistants",
    ("заработная плата", "заработная плата врачей"): "doctors",
}


def clinic_share(kassa_total: Decimal, pct=CLINIC_PCT) -> Decimal:
    return (kassa_total * Decimal(str(pct)) / 100).quantize(Decimal("0.01"), ROUND_HALF_UP)


def member_info(sp: dict) -> tuple[str, str]:
    """Xarajat qaysi xodimga bog'langan: (id, ism). Bog'lanmagan bo'lsa ('', '')."""
    m = sp.get("member") or sp.get("clinic_member") or sp.get("spendings_clinicmember")
    mid = str(sp.get("clinic_member_id") or sp.get("member_id") or sp.get("spendings_clinicmember_id") or "")
    if isinstance(m, dict):
        mid = str(m.get("id") or m.get("doctor_id") or m.get("member_id") or mid or "")
        name = " ".join(x for x in (m.get("lastname"), m.get("firstname")) if x) or m.get("name") or ""
        return mid, name.strip()
    if isinstance(m, str):
        return mid, m.strip()
    return mid, ""


def spending_name(value) -> str:
    if isinstance(value, dict):
        value = value.get("name")
    return " ".join(unescape(str(value or "")).split())


def is_salary(sp: dict) -> bool:
    mid, name = member_info(sp)
    if mid or name:
        return True
    text = " ".join(spending_name(sp.get(k)) for k in ("spendings_category", "spendings_subcategory")).casefold()
    return any(w in text for w in SALARY_WORDS)


def spending_kind(spending: dict) -> str:
    category = spending_name(spending.get("spendings_category")).casefold()
    subcategory = spending_name(spending.get("spendings_subcategory")).casefold()
    kind = SPENDING_CATEGORIES.get((category, subcategory))
    if kind is not None:
        return kind
    return "salary" if is_salary(spending) else "material"


def split_spendings(spendings: list[dict]) -> dict[str, list[dict]]:
    groups = {kind: [] for kind in (*AUDIT_LABELS, "salary", "material")}
    for sp in spendings:
        groups[spending_kind(sp)].append(sp)
    return groups


def _norm(name: str) -> str:
    return " ".join(sorted(name.lower().replace("'", "").replace("ʻ", "").split()))


def payouts_by_doctor(salary_spendings: list[dict], staff: list[dict]) -> dict[str, Decimal]:
    """Shifokorlarga berilgan maosh: {doctor_id: summa}. Xodimni ID yoki ism bo'yicha topadi."""
    by_id = {str(s.get("doctor_id")): str(s.get("doctor_id")) for s in staff}
    by_name = {_norm(" ".join(x for x in (s.get("lastname"), s.get("firstname")) if x)): str(s.get("doctor_id")) for s in staff}
    out: dict[str, Decimal] = {}
    for sp in salary_spendings:
        mid, name = member_info(sp)
        doc = by_id.get(mid) or by_name.get(_norm(name)) if (mid or name) else None
        if doc:
            out[doc] = out.get(doc, Decimal(0)) + money(sp.get("paid") if sp.get("paid") not in (None, "") else sp.get("amount"))
    return out


@dataclass
class Overview:
    done_total: Decimal
    done_count: int
    kassa_total: Decimal
    kassa_count: int
    doctors_salary: Decimal
    staff_salary: Decimal
    material_total: Decimal
    material_count: int
    clinic_paid: Decimal
    material_paid: Decimal | None = None
    clinic_pct: Decimal = CLINIC_PCT
    investor_pct: Decimal = Decimal(0)
    investor_name: str = "Investor"

    @property
    def investor_share(self) -> Decimal:
        return clinic_share(self.kassa_total, self.investor_pct)

    @property
    def clinic_share(self) -> Decimal:
        return clinic_share(self.kassa_total, self.clinic_pct)

    @property
    def expenses_total(self) -> Decimal:
        return self.clinic_share + self.investor_share + self.doctors_salary + self.staff_salary + self.material_total

    @property
    def expense_budget(self) -> Decimal:
        """Kassadan klinika, investor ulushi va shifokorlar maoshi ayrilgandan keyin qolgani."""
        return self.kassa_total - self.clinic_share - self.investor_share - self.doctors_salary

    @property
    def profit(self) -> Decimal | None:
        if self.material_paid is None:
            return None
        return self.expense_budget - self.staff_salary - self.material_paid

    def parts(self) -> list[tuple[str, str, Decimal]]:
        """Xarajat qismlari: (havola, nomi, summa)."""
        return [
            ("/klinika", f"Klinika ulushi ({self.clinic_pct.normalize():f}%)", self.clinic_share),
            *([("/sozlamalar", f"{self.investor_name} ({self.investor_pct.normalize():f}%)", self.investor_share)]
              if self.investor_pct else []),
            ("/shifokorlar", "Shifokorlar maoshi", self.doctors_salary),
            ("/xodimlar", "Hamshiralar maoshi", Decimal(self.staff_salary)),
            ("/material", "Material rasxod", self.material_total),
        ]
