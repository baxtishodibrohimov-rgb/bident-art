"""API'dan ma'lumot yig'ish, keshlash va foizlar sozlamasi."""
from __future__ import annotations

import json
import os
import threading
import time
from datetime import date
from pathlib import Path

import details
import finance
import sana
import material_payments
from client import CliniccardsClient, CliniccardsError
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

from report import (apply_moves, DONE_STATUSES, NO_DOCTOR, MonthReport, Period, as_period, build_debts, build_report,
                    dedupe_items, money, month_ranges, patient_name)

DEFAULT_START = "2015-01-01"


def start_date_from_env() -> date:
    """BOSHLANISH_SANA: shu sanadan boshlab barcha ishlar olinadi (Cliniccards'ning butun davri)."""
    raw = (os.environ.get("BOSHLANISH_SANA") or DEFAULT_START).strip()
    try:
        return date.fromisoformat(raw)
    except ValueError:
        raise ValueError(f"BOSHLANISH_SANA YYYY-MM-DD ko'rinishida bo'lishi kerak, berilgan: {raw!r}")

HERE = Path(__file__).resolve().parent


def load_env(path: Path = HERE / ".env") -> None:
    """Oddiy .env o'quvchi (KEY=VALUE), tashqi kutubxonasiz."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


@dataclass
class Summary:
    """Bosh ekrandagi 5 ta jami summa."""
    period: Period
    report: MonthReport
    done_total: Decimal       # shu davrda bajarilgan ishlar summasi
    done_count: int
    kassa_total: Decimal      # shu davrda kassaga tushgan jami pul
    kassa_count: int
    clinic_percent: Decimal   # klinika ulushi, %
    doctors_percent: Decimal  # shifokorlar ulushi, %
    expenses_total: Decimal   # Cliniccards xarajatlari
    expenses_count: int

    @property
    def clinic_share(self) -> Decimal:
        return (self.kassa_total * self.clinic_percent / 100).quantize(Decimal("0.01"), ROUND_HALF_UP)

    @property
    def salary_total(self) -> Decimal:
        return self.report.salary

    @property
    def doctors_share(self) -> Decimal:
        return (self.kassa_total * self.doctors_percent / 100).quantize(Decimal("0.01"), ROUND_HALF_UP)

    @property
    def expense_percent(self) -> Decimal:
        return Decimal(100) - self.clinic_percent - self.doctors_percent

    @property
    def expense_budget(self) -> Decimal:
        return self.kassa_total - self.clinic_share - self.doctors_share


class Percents:
    """Shifokor foizlari: foizlar.json -> {"default": 0, "doctors": {"<doctor_id>": 25}}."""

    def __init__(self, path: Path):
        self.path = path

    def load(self) -> tuple[dict[str, float], float]:
        if not self.path.exists():
            return {}, 0.0
        data = json.loads(self.path.read_text(encoding="utf-8"))
        return {str(k): float(v) for k, v in (data.get("doctors") or {}).items()}, float(data.get("default") or 0)

    def doctor_default(self) -> float:
        """Foizi alohida yozilmagan shifokor uchun (standart 25%)."""
        _, default = self.load()
        return default if default > 0 else float(finance.DOCTOR_PCT)

    def doctor_percent(self, doctor_id: str) -> float:
        doctors, _ = self.load()
        return doctors.get(str(doctor_id), self.doctor_default())

    def clinic_percent(self) -> float:
        """Klinika ulushi: kassaga tushgan pulning necha foizi (standart KLINIKA_FOIZ yoki 20)."""
        fallback = float(os.environ.get("KLINIKA_FOIZ") or 20)
        if not self.path.exists():
            return fallback
        value = json.loads(self.path.read_text(encoding="utf-8")).get("klinika")
        return fallback if value is None else float(value)

    def doctors_percent(self) -> float:
        """Shifokorlar ulushi: kassaning necha foizi (standart SHIFOKOR_FOIZ yoki 25)."""
        fallback = float(os.environ.get("SHIFOKOR_FOIZ") or 25)
        if not self.path.exists():
            return fallback
        value = json.loads(self.path.read_text(encoding="utf-8")).get("shifokorlar")
        return fallback if value is None else float(value)

    def investor(self) -> tuple[str, float]:
        """Investor: (ismi, kassadan foizi). Yo'q bo'lsa ('Investor', 0)."""
        if not self.path.exists():
            return "Investor", 0.0
        inv = json.loads(self.path.read_text(encoding="utf-8")).get("investor") or {}
        return (inv.get("name") or "Investor"), float(inv.get("pct") or 0)

    def salary_links(self) -> dict[str, list[str]]:
        """Shifokor ↔ oylik kontragenti (Sozlamalarda qo'lda): {doctor_id: [kontragent nomi, ...]}."""
        if not self.path.exists():
            return {}
        raw = json.loads(self.path.read_text(encoding="utf-8")).get("oylik_kontragentlari") or {}
        return {str(k): (v if isinstance(v, list) else [v]) for k, v in raw.items()}

    def save_salary_links(self, links: dict[str, list[str]]) -> None:
        data = json.loads(self.path.read_text(encoding="utf-8")) if self.path.exists() else {}
        data["oylik_kontragentlari"] = {k: v for k, v in links.items() if v is not None}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.path)

    def supplier_groups(self) -> dict[str, str]:
        """Kontragent guruhlari (Sozlamalarda qo'lda): {kontragent nomi: guruh}."""
        if not self.path.exists():
            return {}
        return {str(k): str(v) for k, v in (json.loads(self.path.read_text(encoding="utf-8")).get("kontragent_guruhlari")
                                            or {}).items() if v}

    def save_supplier_groups(self, groups: dict[str, str]) -> None:
        data = json.loads(self.path.read_text(encoding="utf-8")) if self.path.exists() else {}
        data["kontragent_guruhlari"] = {k: v for k, v in groups.items() if v}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.path)

    def save_investor(self, name: str, pct: float) -> None:
        data = json.loads(self.path.read_text(encoding="utf-8")) if self.path.exists() else {}
        data["investor"] = {"name": name.strip() or "Investor", "pct": pct}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.path)

    def save(self, doctors: dict[str, float], default: float = 0.0, clinic: float | None = None,
             doctors_share: float | None = None) -> None:
        clinic = self.clinic_percent() if clinic is None else clinic
        doctors_share = self.doctors_percent() if doctors_share is None else doctors_share
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        old = json.loads(self.path.read_text(encoding="utf-8")) if self.path.exists() else {}
        data = {"default": default, "klinika": clinic, "shifokorlar": doctors_share, "doctors": doctors}
        for keep in ("investor", "oylik_kontragentlari", "kontragent_guruhlari"):
            if old.get(keep):
                data[keep] = old[keep]
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2),
                       encoding="utf-8")
        tmp.replace(self.path)


class Service:
    def __init__(self, client: CliniccardsClient, percents: Percents,
                 start_date: date | None = None, cache_ttl: int = 900, chunk_months: int = 6):
        self.client = client
        self.percents = percents
        self.start_date = start_date or date.fromisoformat(DEFAULT_START)
        self.chunk_months = chunk_months
        self.cache_ttl = cache_ttl
        self._cache: dict[str, tuple[float, object]] = {}
        self._lock = threading.Lock()
        self.moves_fn = None   # () -> [{patient_id, paid_at, amount, payment_id, doctor_id}] — qo'lda o'tkazilgan to'lovlar

    # --- kesh ----------------------------------------------------------
    def _cached(self, key: str, fn):
        now = time.time()
        hit = self._cache.get(key)
        if hit and now - hit[0] < self.cache_ttl:
            return hit[1]
        value = fn()
        self._cache[key] = (now, value)
        return value

    def clear_cache(self) -> None:
        self._cache.clear()

    # --- ma'lumot -------------------------------------------------------
    def staff(self) -> list[dict]:
        return self._cached("staff", self.client.staff)

    def items(self, until: date | None = None) -> list[dict]:
        """Butun davr: `start_date` dan bugungacha (yoki tanlangan davr oxirigacha) barcha ishlar.

        Kalit davrga bog'liq emas, shuning uchun bir marta yuklangan ma'lumot hamma davrlar uchun ishlatiladi."""
        start = self.start_date
        end = max(date.today(), until or date.today())

        def fetch():
            out: list[dict] = []
            for a, b in month_ranges(start, end, self.chunk_months):
                for status in DONE_STATUSES:
                    out.extend(self.client.plan_items(status, a, b))
            return out

        with self._lock:
            raw = self._cached(f"items:{start}:{end}", fetch)
        return apply_moves(raw, self.moves()) if self.moves_fn else raw

    def moves(self) -> list[dict]:
        return [dict(m) for m in self.moves_fn()] if self.moves_fn else []

    def treating_doctors(self) -> dict[str, str]:
        """Ish bajargan shifokorlar (xodimlar ro'yxatidagi boshqalar emas): {id: ism}."""
        names = self.doctor_names()
        found: dict[str, str] = {}
        for it in self.items():
            i = str(it.get("done_by_doctor_id") or NO_DOCTOR)
            if i != NO_DOCTOR and i not in found:
                found[i] = names.get(i) or it.get("done_by") or f"#{i}"
        return dict(sorted(found.items(), key=lambda x: x[1].lower()))

    def patient_names(self, ids) -> dict[str, str]:
        names: dict[str, str] = self._cache.setdefault("patients", (float("inf"), {}))[1]
        missing = sorted({str(i) for i in ids if i} - names.keys())
        for p in self.client.patients_by_ids(missing):
            names[str(p.get("patient_id"))] = patient_name(p)
        return names

    def payments(self, period) -> list[dict]:
        p = as_period(period)
        return self._cached(f"payments:{p.start}:{p.end}", lambda: self.client.payments(p.start, p.end))

    def kassa_total(self, period):
        return sum((money(x.get("amount")) for x in self.payments(period)), money(0))

    def spendings(self, period) -> list[dict]:
        p = as_period(period)
        return self._cached(f"spendings:{p.start}:{p.end}", lambda: self.client.spendings(p.start, p.end))

    def done_items(self, period) -> list[dict]:
        """Shu davrda bajarilgan ishlar (`marked_done_date` bo'yicha)."""
        p = as_period(period)
        return [it for it in dedupe_items(self.items(p.end))
                if not it.get("_moved") and p.contains(it.get("marked_done_date"))]

    def summary(self, period) -> "Summary":
        p = as_period(period)
        rep = self.month_report(p)
        done = self.done_items(p)
        spend = self.spendings(p)
        return Summary(
            period=p,
            report=rep,
            done_total=sum((money(it.get("price_with_discount")) for it in done), money(0)),
            done_count=len(done),
            kassa_total=rep.kassa_total,
            kassa_count=len(self.payments(p)),
            clinic_percent=Decimal(str(self.percents.clinic_percent())),
            doctors_percent=Decimal(str(self.percents.doctors_percent())),
            expenses_total=sum((money(s.get("amount")) for s in spend), money(0)),
            expenses_count=len(spend),
        )

    # --- hisobotlar ------------------------------------------------------
    def month_report(self, period, with_kassa: bool = True) -> MonthReport:
        """`period`: Period yoki 'YYYY-MM' (bitta oy)."""
        period = as_period(period)
        items = self.items(period.end)
        relevant = [it for it in items if any(period.contains(p.get("date")) for p in (it.get("payments") or []))]
        names = self.patient_names(it.get("patient_id") for it in relevant)
        # Har bir shifokorning foizi «Sozlamalar»dan (yozilmagan bo'lsa 25%)
        doctors_pct, _ = self.percents.load()
        rep = build_report(relevant, period, self.staff(), doctors_pct, names, self.percents.doctor_default())
        if with_kassa:
            rep.kassa_total = self.kassa_total(period)
        return rep

    def overview(self, period, staff_salary=0, *, with_payments: bool = True) -> "finance.Overview":
        p = as_period(period)
        rep = self.month_report(p)
        done = self.done_items(p)
        groups = finance.split_spendings(self.spendings(p))
        material = groups["material"]
        return finance.Overview(
            clinic_pct=Decimal(str(self.percents.clinic_percent())),
            investor_pct=Decimal(str(self.percents.investor()[1])),
            investor_name=self.percents.investor()[0],
            done_total=sum((money(it.get("price_with_discount")) for it in done), money(0)),
            done_count=len(done),
            kassa_total=rep.kassa_total,
            kassa_count=len(self.payments(p)),
            doctors_salary=rep.salary,
            staff_salary=money(staff_salary),
            material_total=sum((money(s.get("amount")) for s in material), money(0)),
            material_count=len(material),
            clinic_paid=sum((money(s.get("paid")) for s in groups["clinic"]), money(0)),
            material_paid=self.material_payment_report(p).verified_total if with_payments else None,
        )

    def material_detail(self, period) -> list[details.Group]:
        return details.expenses_by_recipient(finance.split_spendings(self.spendings(period))["material"])

    def invoice_detail(self, period: Period, all_recipients: bool = False) -> list[details.Group]:
        """Kontragentlar (Cliniccards «Контрагенты» kabi, oluvchi bo'yicha): kamida bitta kontragent schyoti bor
        oluvchi — uning BARCHA schyotlari bilan (balans Cliniccards bilan bir xil chiqishi uchun). Faqat oylik
        (shifokor/assistent), xodimga berilgan pul yoki «Ishxona» schyotlari bor oluvchi chiqarib tashlanadi."""
        if all_recipients:      # Moliya: Cliniccards «Контрагенты» — oylik va ishxona ham, xodimga (clinic member) yozilgani emas
            supplier_bills, _members = self._supplier_split(period)
            return details.expenses_by_recipient(supplier_bills)
        groups, _skip = self._counterparty_groups(period)
        return groups

    def _supplier_split(self, period: Period) -> tuple[list[dict], set[str]]:
        """Kontragentga (supplier) yozilgan schyotlar va faqat xodimga (clinic member) yozilganlarining oluvchi nomlari.
        Cliniccards «Контрагенты» ro'yxatida faqat kontragentlar bor — xodim schyotlari unda ko'rinmaydi."""
        bills, members = [], set()
        for sp in self._spendings_history(period):
            if material_payments.spending_name(sp.get("supplier")):
                bills.append(sp)
            else:
                members.add(" ".join(details.expense_row(sp)["supplier"].split()))
        return bills, {m for m in members if m}

    def _counterparty_groups(self, period: Period) -> tuple[list[details.Group], set[str]]:
        hist = self._spendings_history(period)
        keep = {details.name_key(" ".join(details.expense_row(sp)["supplier"].split()))
                for sp in hist if material_payments.is_counterparty(sp)}
        groups = details.expenses_by_recipient(hist)
        return [g for g in groups if g.key in keep], {g.name for g in groups if g.key not in keep}

    def _cash_flow(self, p: Period) -> list[dict]:
        def load():
            parts = [(a, b, self.client.cash_flow_operations(a, b)) for a, b in month_ranges(p.start, p.end, 12)]
            order = sana.detect_order(r.get("date_issued") for _, _, rows in parts for r in rows)
            # «05.03.2026» = 5-mart: kassa sanalari so'ralgan davr va klinika tartibi bo'yicha ISO ga o'giriladi
            return [row for a, b, rows in parts for row in sana.normalize([dict(r) for r in rows], a, b, order=order)]
        return self._cached(f"cash-flow:{p.start}:{p.end}", load)

    def counterparty_payments(self, p: Period, groups: list[details.Group] | None = None,
                              all_recipients: bool = False) -> list[material_payments.Payment]:
        invoices = (row for group in groups or () for row in group.rows)
        try:
            _groups, skip = (None, self._supplier_split(p)[1]) if all_recipients else self._counterparty_groups(p)
        except CliniccardsError:
            skip = set()
        return material_payments.counterparty_payments(self._cash_flow(p), p, invoices, skip)

    def material_payment_report(self, period, *, with_invoices: bool = False) -> material_payments.PaymentReport:
        p = as_period(period)
        try:
            operations = self._cash_flow(p)
        except CliniccardsError:
            return material_payments.PaymentReport(error="Cliniccards kassa operatsiyalarini yuklab bo'lmadi.")
        report = material_payments.report(operations, p)
        needs_categories = any(row.reason == material_payments.MISSING_CATEGORY for row in report.review)
        if needs_categories or (with_invoices and report.rows):
            try:
                invoices = self.all_spendings()
            except CliniccardsError:
                return report
            return material_payments.report(operations, p, invoices)
        return report

    def material_debts(self) -> list[details.Group]:
        """Qarzimiz — Cliniccards «Баланс» kabi: har oluvchiga barcha to'lovlar (schyotga bog'lanmaganlari ham) minus
        barcha schyotlar. Faqat minus balanslar. Ochiq schyotlar: to'lovlar eng eski schyotdan yopiladi (FIFO)."""
        from finance_ledger import statements_for_period
        p = self.spending_history_period()
        groups = self.invoice_detail(p, all_recipients=True)
        try:
            payments = self.counterparty_payments(p, groups, all_recipients=True)
        except CliniccardsError:
            payments = []
        out = []
        for st in statements_for_period(groups, payments, p, True).values():
            debt = -st.balance
            if debt <= 0:
                continue
            left = st.paid_total
            rows = []
            for r in sorted(st.invoices.rows, key=lambda r: (r["date"] or "", str(r["id"]))):
                paid = min(max(left, Decimal(0)), r["amount"])
                left -= paid
                if r["amount"] - paid > 0:
                    rows.append({**r, "paid": paid, "balance": paid - r["amount"]})
            rows.sort(key=lambda r: r["date"] or "", reverse=True)
            g = details.Group(st.invoices.key, st.invoices.name, rows)
            out.append(g)
        return sorted(out, key=lambda g: g.balance)

    def audit_detail(self, period) -> tuple[dict[str, details.AuditSection], list[details.AuditSection]]:
        return details.audit_sections(finance.split_spendings(self.spendings(period)))

    # --- sotuvchilar bilan hisob-kitob (butun davr) -------------------------
    def stock_invoices(self) -> list[dict]:
        import stock as _stock
        return self._cached(f"stock_invoices:{self.start_date}",
                            lambda: _stock.fetch_invoices(self.client, self.start_date, date.today()))

    def spending_history_period(self) -> Period:
        from db import today as clinic_today
        return Period(self.start_date, date.fromisoformat(clinic_today()))

    def _spendings_history(self, period: Period) -> list[dict]:
        def fetch():
            records = []
            seen = set()
            for start, end in month_ranges(period.start, period.end, 12):
                for row in self.spendings(Period(start, end)):
                    invoice_id = str(row.get("id") or "")
                    if invoice_id and invoice_id in seen:
                        continue
                    seen.add(invoice_id)
                    records.append(row)
            return records

        return self._cached(f"spendings_all:{period.start}:{period.end}", fetch)

    def all_spendings(self) -> list[dict]:
        return self._spendings_history(self.spending_history_period())

    def supplier_ledger(self, suppliers: list, products: dict) -> dict:
        """{supplier_id: {"bought": [...], "paid": [...], "b": Decimal, "pd": Decimal, "debt": Decimal}}"""
        import stock as _stock
        by_cc = {str(s["cc_supplier_id"]): s["id"] for s in suppliers if s["cc_supplier_id"]}
        by_name = {(s["name"] or "").strip().lower(): s["id"] for s in suppliers}
        out = {s["id"]: {"bought": [], "paid": [], "b": money(0), "pd": money(0)} for s in suppliers}

        def find(cc_id, name):
            return by_cc.get(str(cc_id or "")) or by_name.get((name or "").strip().lower())

        for inv in self.stock_invoices():
            if _stock.invoice_sign(inv) <= 0:
                continue
            sid = find(inv.get("supplier_id"), inv.get("supplier_name"))
            if sid not in out:
                continue
            for it in inv.get("invoice_items") or []:
                qty, price = money(it.get("count")), money(it.get("price"))
                total = money(it.get("total_price")) or qty * price
                pid = str(it.get("product_id"))
                out[sid]["bought"].append({"date": str(inv.get("date") or "")[:10], "doc": inv.get("invoice_number") or inv.get("invoice_id"),
                                           "product": products.get(pid, {}).get("name", f"#{pid}"),
                                           "unit": products.get(pid, {}).get("unit", it.get("measure_name") or ""),
                                           "qty": qty, "price": price, "sum": total})
                out[sid]["b"] += total
        for sp in self.all_spendings():
            sup = sp.get("supplier") or {}
            sid = find(sup.get("id"), sup.get("name"))
            if sid not in out:
                continue
            amount = money(sp.get("paid") if sp.get("paid") not in (None, "") else sp.get("amount"))
            out[sid]["paid"].append({"date": str(sp.get("date_issued") or "")[:10], "amount": amount, "note": sp.get("note") or ""})
            out[sid]["pd"] += amount
        for v in out.values():
            v["bought"].sort(key=lambda r: r["date"])
            v["paid"].sort(key=lambda r: r["date"])
            v["debt"] = v["b"] - v["pd"]
        return out

    # --- tafsilotlar -----------------------------------------------------
    def done_detail(self, period):
        items = self.done_items(period)
        return details.done_work(items, self.staff(), self.patient_names(it.get("patient_id") for it in items))

    def kassa_detail(self, period):
        pays = self.payments(period)
        moved = set()
        for m in self.moves():
            moved.add((str(m["patient_id"]), str(m["paid_at"]), str(m["amount"])))
            if m.get("payment_id"):
                moved.add(str(m["payment_id"]))
        return details.kassa(pays, self.patient_names(p.get("patient_id") for p in pays),
                             self.payment_doctors(period), self.doctor_names(), moved)

    def doctor_names(self) -> dict[str, str]:
        from report import staff_name
        return {str(s.get("doctor_id")): staff_name(s) for s in self.staff()}

    def payment_doctors(self, period) -> dict:
        """Kassadagi to'lov qaysi shifokor ishi uchun: {payment_id yoki (bemor, vaqt, summa): doctor_id}."""
        p = as_period(period)
        out: dict = {}
        for it in dedupe_items(self.items(p.end)):
            doc = str(it.get("done_by_doctor_id") or NO_DOCTOR)
            for pay in it.get("payments") or []:
                if not p.contains(pay.get("date")):
                    continue
                if pay.get("payment_id") not in (None, ""):
                    out[str(pay.get("payment_id"))] = doc
                out[details.pay_key(it.get("patient_id"), pay.get("date"), pay.get("amount"))] = doc
        return out

    def doctor_lines(self, doctor_id: str, period) -> list[dict]:
        """Shifokor ishlari uchun shu davrda kassaga tushgan har bir to'lov: sana, bemor, summa."""
        p = as_period(period)
        lines = []
        for it in dedupe_items(self.items(p.end)):
            if str(it.get("done_by_doctor_id") or NO_DOCTOR) != str(doctor_id):
                continue
            for pay in it.get("payments") or []:
                if p.contains(pay.get("date")):
                    lines.append({"date": str(pay.get("date"))[:10], "patient_id": str(it.get("patient_id") or ""),
                                  "amount": money(pay.get("amount"))})
        names = self.patient_names(x["patient_id"] for x in lines)
        for x in lines:
            x["patient"] = names.get(x["patient_id"], f"#{x['patient_id']}")
        lines.sort(key=lambda x: (x["date"], x["patient"]))
        return lines

    def expenses_detail(self, period):
        return details.expenses(self.spendings(period))

    def debts(self, _period=None):
        items = self.items()
        unpaid = [it for it in items if money(it.get("price_with_discount")) > money(it.get("paid"))]
        names = self.patient_names(it.get("patient_id") for it in unpaid)
        return build_debts(unpaid, self.staff(), names)
