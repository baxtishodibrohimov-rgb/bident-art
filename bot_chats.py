"""«Telegram bot» sahifasidagi suhbat namunalari: bot kim bilan qanday gaplashadi."""

# [kimdan ("bot" | "men"), matn, tugmalar]
CHATS = {
    "Sklad hisoboti": {"who": "Xodim · Oladi", "msgs": [
        ("bot", "Assalomu alaykum, azizlar!\nBugun (18.12.2026) skladdan biror narsa oldingizmi?", ["Ha, oldim", "Yo'q"]),
        ("men", "Ha, oldim", None),
        ("bot", "Olgan mahsulotlaringiz nomi va sonini yozing, har birini yangi qatordan. Masalan:\n"
                "Mikroimplant 2 ta\nBreket 4 ta\nKompozit A2 1 ta", None),
        ("men", "Mikroimplant 2 ta\nBreket 4 ta\nKompozit A2 1 ta", None),
        ("bot", "Rahmat, sog' bo'ling! 🙏", None),
    ]},
    "Admin": {"who": "Admin", "msgs": [
        ("bot", "📦 Sevinch 18.12.2026 kuni skladdan oldi:\n• Mikroimplant — 2 ta\n• Breket — 4 ta\n• Kompozit A2 — 1 ta",
         ["Tekshiruvchiga yuborish"]),
        ("men", "Tekshiruvchiga yuborish", None),
        ("bot", "Tekshiruvchiga yuborildi: Havoxon.", None),
        ("bot", "✅ Havoxon tekshirdi: Sevinch 18.12.2026 kuni olgan narsalar.", None),
        ("bot", "⚠️ Cliniccards'da spisat qilinmagan (Склад → Списание):\n• Mikroimplant — 2 ta (Sevinch)", None),
        ("bot", "Skladda kam qoldi: Kompozit plomba A2 — 4 dona (chegara 5).\nTaklif: 10 dona × 45 000 = ~450 000 so'm\n"
                "Sotuvchi: Dental Market\n\nSotuvchiga buyurtma yuborilsinmi?", ["Yuborish", "Bekor"]),
    ]},
    "Sklad tekshiruvi": {"who": "Tekshiruvchi", "msgs": [
        ("bot", "🔍 Tekshiring: Sevinch 18.12.2026 kuni skladdan oldi:\n• Mikroimplant — 2 ta\n• Breket — 4 ta\n"
                "• Kompozit A2 — 1 ta\n\nYuborgan: Havoxon", ["Tekshirdim ✓"]),
        ("men", "Tekshirdim ✓", None),
        ("bot", "Rahmat! Belgilandi: tekshirildi.", None),
    ]},
    "Sotuvchi": {"who": "Sotuvchi", "msgs": [
        ("bot", "Assalomu alaykum! Biodent klinikasidan buyurtma:\nKompozit plomba A2 — 10 dona\n\n"
                "Iltimos, qabul qilganingizni tasdiqlang.", ["Qabul qildim"]),
        ("men", "Qabul qildim", None),
        ("bot", "Rahmat! Buyurtmangiz qayd etildi.", None),
    ]},
    "Davomat": {"who": "Xodim · Davomat", "msgs": [
        ("bot", "Davomat: bugun klinika ishladimi?", ["Ha, ishladi", "Yo'q, dam olish"]),
        ("men", "Ha, ishladi", None),
        ("bot", "Kimlar keldi? Kelmaganlarni bosib olib tashlang, keyin «Tayyor».",
         ["✅ Aziza Karimova", "✅ Bekzod Aliyev", "⬜ Dilnoza Rasulova", "Tayyor"]),
        ("men", "Tayyor", None),
        ("bot", "Kimlar normadan ko'p ishladi? Belgilang (hech kim bo'lmasa, darhol «Tayyor»).",
         ["⬜ Aziza Karimova", "✅ Bekzod Aliyev", "Tayyor"]),
        ("men", "Tayyor", None),
        ("bot", "Rahmat! Davomat:\n• Aziza Karimova — 150 000 so'm\n• Bekzod Aliyev (+qo'shimcha) — 160 000 so'm\n"
                "Jami: 310 000 so'm.", None),
    ]},
}
