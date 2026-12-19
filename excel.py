"""Hisobotni Excel (.xlsx) faylga chiqarish."""
from __future__ import annotations

import io
import re

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from decimal import ROUND_HALF_UP, Decimal

from report import DoctorReport, MonthReport

HEAD = Font(bold=True, color="FFFFFF")
FILL = PatternFill("solid", fgColor="2F5D8A")
MONEY = '#,##0.00'


def _header(ws, cols):
    ws.append(cols)
    for c in ws[ws.max_row]:
        c.font, c.fill, c.alignment = HEAD, FILL, Alignment(horizontal="center", vertical="center", wrap_text=True)


def fit_for_print(wb) -> None:
    """Chop etish: A4, albom (yotiq), barcha ustunlar bitta varaq kengligiga sig'adi; sarlavha har varaqda takrorlanadi."""
    for ws in wb.worksheets:
        ws.page_setup.orientation = "landscape"
        ws.page_setup.paperSize = ws.PAPERSIZE_A4
        ws.page_setup.fitToWidth = 1
        ws.page_setup.fitToHeight = 0
        ws.sheet_properties.pageSetUpPr.fitToPage = True
        ws.print_options.horizontalCentered = True
        ws.page_margins.left = ws.page_margins.right = 0.4
        ws.page_margins.top = ws.page_margins.bottom = 0.5
        header = next((r for r in range(1, min(ws.max_row, 6) + 1)
                       if ws.cell(r, 1).fill is not None and ws.cell(r, 1).fill.fgColor.rgb not in (None, "00000000")), None)
        if header:
            ws.print_title_rows = f"{header}:{header}"


def _widths(ws, widths):
    for i, w in enumerate(widths, 1):
        ws.column_dimensions[get_column_letter(i)].width = w


def _doctor_sheet(wb, d: DoctorReport, oy: str):
    """Shifokor varag'i: har bir to'lov alohida qatorda, katta shrift bilan (chop etish uchun)."""
    from openpyxl.styles import Border, Side
    title = re.sub(r"[\[\]:*?/\\]", "-", d.name)[:28] or d.doctor_id
    ws = wb.create_sheet(title)
    big, bold = Font(size=14), Font(size=14, bold=True)
    line = Side(style="thin", color="999999")
    box = Border(left=line, right=line, top=line, bottom=line)
    ws.append([f"{d.name} — {oy}"])
    ws["A1"].font = Font(bold=True, size=16)
    ws.append([])
    _header(ws, ["№", "Bemor", "To'lov sanasi", "To'langan", f"Shifokor ulushi ({d.percent:g}%)"])
    for c in ws[3]:
        c.font = Font(bold=True, size=14, color="FFFFFF")
    pays = sorted(((day, r.patient, amount) for r in d.rows for day, amount in r.payments),
                  key=lambda x: (x[0], x[1].lower()))
    total = share_total = Decimal(0)
    for i, (day, patient, amount) in enumerate(pays, 1):
        share = (amount * d.percent / 100).quantize(Decimal("0.01"), ROUND_HALF_UP)
        total, share_total = total + amount, share_total + share
        ws.append([i, patient, f"{day[8:10]}.{day[5:7]}.{day[:4]}", float(amount), float(share)])
    ws.append(["", "JAMI", "", float(total), float(share_total)])
    last = ws.max_row
    for row in ws.iter_rows(min_row=4, max_row=last):
        for c in row:
            c.font = bold if c.row == last else big
            c.border = box
            if c.column in (4, 5):
                c.number_format = "#,##0"
            elif c.column in (1, 3):
                c.alignment = Alignment(horizontal="center")
        ws.row_dimensions[row[0].row].height = 24
    _widths(ws, [6, 44, 18, 20, 24])
    ws.freeze_panes = "A4"


def report_xlsx(rep: MonthReport, doctor_id: str | None = None) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "Jami"
    if doctor_id is None:
        ws.append([f"Barcha shifokorlar — {rep.oy}"])
        ws["A1"].font = Font(bold=True, size=13)
        ws.append([])
        _header(ws, ["Shifokor", "Bemorlar", "Tushgan", "Foiz", "Maosh"])
        for d in rep.doctors:
            ws.append([d.name, d.patients, float(d.total), float(d.percent), float(d.salary)])
        ws.append(["JAMI", "", float(rep.total), "", float(rep.salary)])
        for c in ws[ws.max_row]:
            c.font = Font(bold=True)
        if rep.kassa_total is not None:
            ws.append([])
            ws.append(["Kassa bo'yicha jami (GET /payments)", "", float(rep.kassa_total)])
            ws.append(["Farq (ishga bog'lanmagan to'lovlar)", "", float(rep.difference)])
        for row in ws.iter_rows(min_row=4, min_col=3, max_col=5):
            for c in row:
                if isinstance(c.value, float) and c.column != 4:
                    c.number_format = MONEY
        _widths(ws, [34, 10, 16, 8, 16])
        doctors = rep.doctors
    else:
        wb.remove(ws)
        doctors = [d for d in rep.doctors if d.doctor_id == str(doctor_id)]
    for d in doctors:
        _doctor_sheet(wb, d, rep.oy)
    fit_for_print(wb)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _dmy(iso: str) -> str:
    return f"{iso[8:10]}.{iso[5:7]}.{iso[:4]}" if iso and len(iso) >= 10 else iso or ""


def _save(wb) -> bytes:
    fit_for_print(wb)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def payslip_xlsx(name: str, payout, lines: list[dict], percent) -> bytes:
    """Bitta berilgan maosh uchun: Sana | F.I.SH. | Summa | Shifokor, oxirida shifokor olgan summa.

    «Summa» — kassaga haqiqatan tushgan pul (ish narxi emas)."""
    wb = Workbook()
    ws = wb.active
    if payout["kind"] == "avans":
        ws.title = "Avans"
        ws.append([f"Shifokor {name} — avans"])
        ws["A1"].font = Font(bold=True, size=13)
        ws.append([])
        for label, value in (("Berilgan sana", _dmy(payout["paid_on"])), ("Summa", payout["amount"])):
            ws.append([label, value])
            ws.cell(ws.max_row, 1).font = Font(bold=True)
        ws.cell(4, 2).number_format = '#,##0'
        _widths(ws, [20, 18])
        return _save(wb)
    ws.title = "Maosh"
    s, e = payout["period_from"], payout["period_to"]
    per = f"{_dmy(s)[:5]}–{_dmy(e)[:5]} {e[:4]}-yil" if s[:4] == e[:4] else f"{_dmy(s)}–{_dmy(e)}"
    ws.append([f"Shifokor {name} {per} uchun oylik maoshi"])
    ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=4)
    ws["A1"].font = Font(bold=True, size=13)
    ws.append([])
    _header(ws, ["Sana", "F.I.SH.", "Summa", "Shifokor"])
    pct = Decimal(str(percent))
    total = share_total = Decimal(0)
    for x in lines:
        share = (x["amount"] * pct / 100).quantize(Decimal(1), ROUND_HALF_UP)
        ws.append([_dmy(x["date"]), x["patient"], float(x["amount"]), float(share)])
        total += x["amount"]
        share_total += share
    ws.append(["Jami", "", float(total), float(share_total)])
    for c in ws[ws.max_row]:
        c.font = Font(bold=True)
    ws.append([])
    if payout["avans_used"]:
        ws.append(["Oldingi avansdan ushlandi", "", "", payout["avans_used"]])
    ws.append(["Shifokor oldi", "", "", payout["amount"]])
    for c in ws[ws.max_row]:
        c.font = Font(bold=True)
    for row in ws.iter_rows(min_row=4, min_col=3, max_col=4):
        for c in row:
            if isinstance(c.value, (int, float)):
                c.number_format = '#,##0'
    _widths(ws, [14, 32, 16, 16])
    return _save(wb)


def payouts_xlsx(name: str, period_label: str, rows) -> bytes:
    """Tanlangan davrda shifokorga berilgan barcha maosh va avanslar."""
    wb = Workbook()
    ws = wb.active
    ws.title = "Berilgan maosh"
    ws.append([f"Shifokor {name} — {period_label}: berilgan maosh"])
    ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=4)
    ws["A1"].font = Font(bold=True, size=13)
    ws.append([])
    _header(ws, ["Qachon berildi", "Qaysi davr uchun", "Maosh", "Avans"])
    sm = sa = 0
    for r in rows:
        if r["kind"] == "avans":
            ws.append([_dmy(r["paid_on"]), "", None, r["amount"]])
            sa += r["amount"]
        else:
            ws.append([_dmy(r["paid_on"]), f"{_dmy(r['period_from'])} – {_dmy(r['period_to'])}", r["amount"], None])
            sm += r["amount"]
    ws.append(["Jami", "", sm, sa])
    for c in ws[ws.max_row]:
        c.font = Font(bold=True)
    for row in ws.iter_rows(min_row=4, min_col=3, max_col=4):
        for c in row:
            if isinstance(c.value, (int, float)):
                c.number_format = '#,##0'
    _widths(ws, [16, 26, 16, 16])
    return _save(wb)


def products_xlsx(rows, status_fn) -> bytes:
    """Skladdagi barcha mahsulotlar ro'yxati."""
    wb = Workbook()
    ws = wb.active
    ws.title = "Sklad"
    _header(ws, ["№", "Mahsulot", "Kategoriya", "Qoldiq", "Birlik", "Chegara", "Narx", "Qiymati", "Sotuvchi", "Holati"])
    for i, r in enumerate(rows, 1):
        ws.append([i, r["name"], r["category"] or "", r["qty"], r["unit"] or "", r["min_qty"] or None,
                   r["last_price"] or None, max(0, r["qty"]) * (r["last_price"] or 0) or None,
                   r["supplier_name"] or "", status_fn(r)])
    for row in ws.iter_rows(min_row=2):
        for c in (row[6], row[7]):
            c.number_format = "#,##0"
    _widths(ws, [5, 40, 18, 9, 9, 9, 12, 14, 24, 10])
    ws.freeze_panes = "A2"
    return _save(wb)


def receivers_xlsx(groups, period_label: str, who: str = "") -> bytes:
    """Kassaga tushgan to'lovlar «kim qabul qildi» bo'yicha. `who` berilsa — faqat o'sha odam."""
    rows = [(r.get("who") or "—", r, g.name) for g in groups for r in g.rows]
    if who:
        rows = [x for x in rows if x[0] == who]
    rows.sort(key=lambda x: (x[0].lower(), x[1]["date"]))
    wb = Workbook()
    ws = wb.active
    ws.title = "Jami"
    ws.append([f"Kassaga tushgan pul — kim qabul qildi · {period_label}"])
    ws["A1"].font = Font(bold=True, size=14)
    _header(ws, ["Kim qabul qildi", "To'lovlar soni", "Summa"])
    totals: dict[str, list] = {}
    for w, r, _ in rows:
        t = totals.setdefault(w, [0, Decimal(0)])
        t[0] += 1
        t[1] += r["amount"]
    for w, (n, s) in totals.items():
        ws.append([w, n, float(s)])
    ws.append(["JAMI", sum(n for n, _ in totals.values()), float(sum((s for _, s in totals.values()), Decimal(0)))])
    for c in ws[ws.max_row]:
        c.font = Font(bold=True)
    for row in ws.iter_rows(min_row=3):
        row[2].number_format = "#,##0"
    _widths(ws, [30, 16, 18])
    for w in totals:
        sh = wb.create_sheet(re.sub(r"[\\/*?:\[\]]", "_", w)[:31] or "—")
        sh.append([f"{w} · {period_label}"])
        sh["A1"].font = Font(bold=True, size=14)
        _header(sh, ["№", "Sana", "Bemor", "Shifokor", "Kassa", "Summa"])
        n, total = 0, Decimal(0)
        for ww, r, desk in rows:
            if ww != w:
                continue
            n += 1
            total += r["amount"]
            sh.append([n, r["date"][8:10] + "." + r["date"][5:7] + "." + r["date"][:4] + r["date"][10:16],
                       r["patient"], r.get("doctor") or "", desk, float(r["amount"])])
        sh.append(["", "", "", "", "JAMI", float(total)])
        for c in sh[sh.max_row]:
            c.font = Font(bold=True)
        for row in sh.iter_rows(min_row=3):
            row[5].number_format = "#,##0"
        _widths(sh, [5, 17, 32, 26, 16, 15])
        sh.freeze_panes = "A3"
    return _save(wb)


def doctor_pay_xlsx(res: dict, period_label: str) -> bytes:
    from mcp_server.oylik import ASOS_UZ
    """Shifokor oyligi (to'lov kuni qabul qilgan shifokor, bo'lmasa kurator bo'yicha): jami, haftalar, har shifokor kunma-kun."""
    def dm(d: str) -> str:
        return f"{d[8:10]}.{d[5:7]}.{d[:4]}"

    def bold_last(ws):
        for c in ws[ws.max_row]:
            c.font = Font(bold=True)

    def money_cols(ws, cols, start=3):
        for row in ws.iter_rows(min_row=start):
            for i in cols:
                if i < len(row):
                    row[i].number_format = "#,##0"

    wb = Workbook()
    ws = wb.active
    ws.title = "Jami"
    ws.append([f"Shifokor oyligi · {period_label}"])
    ws["A1"].font = Font(bold=True, size=14)
    _header(ws, ["Shifokor", "Foiz", "To'lovlar", "Tushum", "shundan: «Платёж принял»", "qabul bo'yicha",
                 "kurator bo'yicha", "Ulush", "Berilgan", "Qoldiq"])
    for d in res["doctors"]:
        ws.append([d["name"], f"{d['percent']:g}%", d["tolovlar"], d["tushum"], d.get("tolov_boyicha", 0), d["qabul_boyicha"],
                   d["kurator_boyicha"], d["ulush"], d["berilgan"], d["qoldiq"]])
    docs = res["doctors"]
    ws.append(["JAMI", "", sum(d["tolovlar"] for d in docs), sum(d["tushum"] for d in docs),
               sum(d.get("tolov_boyicha", 0) for d in docs), sum(d["qabul_boyicha"] for d in docs),
               sum(d["kurator_boyicha"] for d in docs),
               sum(d["ulush"] for d in docs), sum(d["berilgan"] for d in docs), sum(d["qoldiq"] for d in docs)])
    bold_last(ws)
    un = res["unassigned"]
    if un["tolovlar"]:
        ws.append([])
        ws.append([f"Shifokori aniqlanmagan to'lovlar (o'sha kuni qabul ham, kurator ham yo'q): {un['tolovlar']} ta",
                   "", "", un["tushum"]])
    ws.append([])
    ws.append(["Qoida: to'lov «Платёж принял» (to'lovni qabul qilgan shifokor) hisobiga; bu bo'sh bo'lsa — o'sha kuni "
               "qabul qilgan shifokorga, qabul ham bo'lmasa — kartadagi kuratorga. Berilgan — shifokorning oylik schyotlari "
               "(schyotga bog'lanmay berilgan pul ham shu schyotga) va avanslar."])
    money_cols(ws, [3, 4, 5, 6, 7, 8, 9])
    _widths(ws, [30, 8, 10, 16, 20, 16, 16, 16, 16, 16])

    dv = wb.create_sheet("Oylik davrlari")
    dv.append([f"Oylik davrlari (schyotdagi davr bo'yicha) · {period_label}"])
    dv["A1"].font = Font(bold=True, size=14)
    _header(dv, ["Shifokor", "Davr", "To'lovlar", "Tushum", "Ulush", "Berilgan", "Farq (ulush − berilgan)"])
    for d in res["doctors"]:
        for v in d.get("periods") or []:
            dv.append([d["name"], f"{dm(v['dan'])} – {dm(v['gacha'])}", v["tolovlar"], v["tushum"], v["ulush"],
                       v["berilgan"], v["farq"]])
    money_cols(dv, [3, 4, 5, 6])
    _widths(dv, [30, 26, 10, 16, 16, 16, 20])

    wk = wb.create_sheet("Haftalar")
    wb.move_sheet(wk, offset=-1)          # Jami, Haftalar, Oylik davrlari, keyin shifokorlar
    wk.append([f"Haftama-hafta · {period_label}"])
    wk["A1"].font = Font(bold=True, size=14)
    _header(wk, ["Shifokor", "Hafta", "To'lovlar", "Tushum", "Ulush", "Berilgan", "Qoldiq"])
    for d in docs:
        for w in d["weekly"]:
            wk.append([d["name"], f"{dm(w['dan'])} – {dm(w['gacha'])}", w["tolovlar"], w["tushum"], w["ulush"],
                       w["berilgan"], w["qoldiq"]])
        wk.append([d["name"], "JAMI", d["tolovlar"], d["tushum"], d["ulush"], d["berilgan"], d["qoldiq"]])
        bold_last(wk)
    money_cols(wk, [3, 4, 5, 6])
    _widths(wk, [30, 26, 10, 16, 16, 16, 16])

    for d in docs:
        sh = wb.create_sheet(re.sub(r"[\[\]:*?/\\]", "-", d["name"])[:31] or d["id"])
        sh.append([f"{d['name']} · {period_label} · ulush {d['percent']:g}%"])
        sh["A1"].font = Font(bold=True, size=14)
        _header(sh, ["Sana", "To'lovlar", "Tushum", "Ulush", "Berilgan", "Qoldiq", "Jami qoldiq"])
        weeks = {w["dan"]: w for w in d["weekly"]}
        cur_week = None
        for day in d["daily"]:
            from mcp_server.oylik import week_of
            wkey = week_of(day["kun"]).split("|")[0]
            if cur_week and wkey != cur_week:
                w = weeks[cur_week]
                sh.append([f"Hafta {dm(w['dan'])} – {dm(w['gacha'])}", w["tolovlar"], w["tushum"], w["ulush"], w["berilgan"], w["qoldiq"]])
                bold_last(sh)
            cur_week = wkey
            sh.append([dm(day["kun"]), day["tolovlar"], day["tushum"], day["ulush"], day["berilgan"], day["qoldiq"], day["jami_qoldiq"]])
        if cur_week:
            w = weeks[cur_week]
            sh.append([f"Hafta {dm(w['dan'])} – {dm(w['gacha'])}", w["tolovlar"], w["tushum"], w["ulush"], w["berilgan"], w["qoldiq"]])
            bold_last(sh)
        sh.append(["JAMI", d["tolovlar"], d["tushum"], d["ulush"], d["berilgan"], d["qoldiq"]])
        bold_last(sh)
        sh.append([])
        sh.append(["To'lovlar"])
        sh[sh.max_row][0].font = Font(bold=True, size=12)
        _header(sh, ["Vaqt", "Bemor", "Summa", "Ulush", "Asos", "Kassa"])
        for p in d["payments"]:
            sh.append([dm(p["date"]) + p["date"][10:16], p["patient"] or p["patient_id"], p["amount"],
                       round(p["amount"] * d["percent"] / 100, 2),
                       ASOS_UZ.get(p["asos"], p["asos"]), p["cash_desk"] or ""])
        if d["given"]:
            sh.append([])
            sh.append(["Berilgan oylik"])
            sh[sh.max_row][0].font = Font(bold=True, size=12)
            _header(sh, ["Sana", "Kassa", "Berilgan", "Schyot", "Davr", "To'langan kunlar", "Izoh"])
            for g in d["given"]:
                davr = f"{dm(g['davr_dan'])} – {dm(g['davr_gacha'])}" if g.get("davr_dan") and g.get("davr_gacha") else ""
                sh.append([dm(g["date"]), g["cash_desk"] or "", g["summa"],
                           g["schyot"] if g.get("schyot") is not None else "avans (schyotsiz)", davr,
                           ", ".join(dm(x) for x in g.get("tolov_sanalari") or []), g["comment"] or ""])
        money_cols(sh, [2, 3, 4, 5, 6])
        _widths(sh, [24, 28, 16, 16, 18, 16, 16])
    return _save(wb)
