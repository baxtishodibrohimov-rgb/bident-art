# Cliniccards API → Bident art MCP: nima ko'chiriladi

Manba: Cliniccards API hujjati (Postman). Faqat GET usullari; POST/PUT/DELETE ishlatilmaydi.
Davrli ma'lumot `MCP_BOSHLANISH` (2026-01-01) dan bugun+120 kungacha. Har soatda: ro'yxatlar, bemorlar,
davolash tarixi va ±60 kun; sutkada bir marta hammasi qaytadan.

| GET usuli | Jadval | Holat |
|---|---|---|
| /patients (limit/offset) | patients | avvaldan, kengaytirildi (kurator, tavsiya qilgan, rejalar, sug'urta, oila) |
| /patients/{id}, /patients?phone= | — | /patients bilan bir xil ma'lumot |
| /visits | visits | avvaldan (+ kim tahrirlagan) |
| /schedule-shifts | schedule_shifts | yangi |
| /schedule-spaces | schedule_spaces | yangi |
| /schedule-settings | settings | yangi |
| /plans | plans | yangi (bemor — patients.plans orqali) |
| /planItems/{NEW,DONE,INVOICED} | plan_items | avvaldan, kengaytirildi (bosqich, diagnoz, assistentlar, to'lovlar) |
| /planItems/invoiced | plan_items | /planItems/INVOICED bilan bir xil |
| /stages/ (limit/offset) | stages, stage_comments | yangi |
| /stages/{patient_id} | — | /stages/ bilan bir xil |
| /payments | payments | avvaldan, kengaytirildi |
| /invoices | invoices, invoice_items | yangi |
| /receipts | receipts | yangi |
| /deposits-list/{patient_id} | deposits | yangi — faqat avansi bor bemorlar, kechasi |
| /staff | staff | avvaldan (+ rang) |
| /cabinets | cabinets | avvaldan |
| /sub-clinics | subclinics | yangi |
| /clinic-profile | settings | yangi (logotipsiz) |
| /patientStatuses | patient_statuses | avvaldan (+ rang, tartib) |
| /insurance-companies | insurance_companies | yangi |
| /reminders | reminders | yangi |
| /waitings/ | waitings | yangi |
| /prices | prices | avvaldan |
| /cash-desks | cash_desks | avvaldan |
| /spendings/ | spendings, spending_payments | yangi |
| /cash-flow-operations | cash_flow | yangi |
| /booking-settings | settings | yangi |
| /booking-items | booking_items | yangi |
| /stock-products | stock_products | yangi |
| /stock-invoices | stock_invoices, stock_invoice_items | yangi |
| /files/{patient_id}, /file?name= | — | ko'chirilmaydi: bemor bo'yicha 1500 so'rov, fayllar (rasm/PDF) matn emas |

Hisoblab chiqariladigan jadvallar: `suppliers` (kontragentlar — xarajat va nakladnoylardan),
`doctor_percents` (hisobot dasturi «Sozlamalar»idan).

## API bermaydigan ma'lumot
- Laboratoriya buyurtmalari — API'da usul yo'q.
- Ombor qoldig'i va omborlar ro'yxati — faqat nakladnoylar bor; qoldiq ulardan hisoblanadi.
- Kontragentlar ro'yxati, rekvizitlari va Cliniccards hisoblagan qarz balansi — faqat xarajat/nakladnoydagi nomi.
- Xarajat toifalari ro'yxati — faqat ishlatilganlari (xarajatlar ichida).
- Cliniccards'ning o'zi hisoblagan shifokor oyligi/foizi (зарплата sozlamalari, hisoblangan summalar) — faqat
  berilgan pul xarajat sifatida keladi; foiz hisobot dasturidan olinadi.
- Kassa qoldig'i — faqat harakatlar bor.
- Arxivdagi bemorlar, o'chirilgan xarajatlar, yashirilgan bosqichlar.
- Tish formulasi (zubnaya formula), tish yuzalari, rentgen va boshqa tasvirlar.
- SMS/xabarlar tarixi, foydalanuvchi huquqlari, o'zgarishlar jurnali, narxlar tarixi.
- API kalitining egasida maoshlarga ruxsat bo'lmasa, oylik xarajatlari kelmaydi.
