"""Sklad, sotuvchilar, xodimlar va bot holati uchun SQLite baza.

Fayl doimiy diskda turishi kerak (Contabo: DB_FAYL=/var/lib/cliniccards_hisobot/hisobot.db).
"""
from __future__ import annotations

import json
import os
import secrets
import sqlite3
import threading
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

TZ = ZoneInfo(os.environ.get("VAQT_ZONASI", "Asia/Tashkent"))

SCHEMA = """
CREATE TABLE IF NOT EXISTS products (
    id TEXT PRIMARY KEY,              -- Cliniccards product_id
    name TEXT NOT NULL,
    category TEXT DEFAULT '',
    unit TEXT DEFAULT '',
    qty REAL NOT NULL DEFAULT 0,      -- joriy qoldiq (movements yig'indisi)
    min_qty REAL NOT NULL DEFAULT 0,  -- shundan kam bo'lsa buyurtma taklif qilinadi
    order_qty REAL NOT NULL DEFAULT 0,
    supplier_id INTEGER REFERENCES suppliers(id),
    last_price REAL NOT NULL DEFAULT 0,
    active INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS suppliers (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    phone TEXT DEFAULT '',
    cc_supplier_id TEXT,
    chat_id INTEGER,
    token TEXT UNIQUE NOT NULL
);
CREATE TABLE IF NOT EXISTS people (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    is_taker INTEGER NOT NULL DEFAULT 0,    -- har kuni "skladdan narsa oldingizmi?" so'raladi
    is_checker INTEGER NOT NULL DEFAULT 0,  -- skladni tekshiradi
    is_admin INTEGER NOT NULL DEFAULT 0,    -- tasdiq va buyurtma takliflari keladi
    is_attendance INTEGER NOT NULL DEFAULT 0, -- har kuni davomat (kim keldi) so'raladi
    chat_id INTEGER,
    token TEXT UNIQUE NOT NULL
);
CREATE TABLE IF NOT EXISTS movements (
    id INTEGER PRIMARY KEY,
    product_id TEXT NOT NULL REFERENCES products(id),
    delta REAL NOT NULL,
    kind TEXT NOT NULL,     -- boshlangich | kirim | chiqim | tuzatish
    ref TEXT DEFAULT '',
    note TEXT DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS seen_invoices (invoice_id TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS reports (
    id INTEGER PRIMARY KEY,
    person_id INTEGER NOT NULL REFERENCES people(id),
    day TEXT NOT NULL,
    status TEXT NOT NULL,   -- soraldi | olinmadi | kiritilmoqda | tekshiruvda | tasdiqlandi | farq | cc_chiqarildi
    created_at TEXT NOT NULL,
    checked_by INTEGER REFERENCES people(id),
    checked_at TEXT,
    cc_done_at TEXT
);
CREATE TABLE IF NOT EXISTS report_items (
    id INTEGER PRIMARY KEY,
    report_id INTEGER NOT NULL REFERENCES reports(id),
    product_id TEXT NOT NULL REFERENCES products(id),
    qty REAL NOT NULL,
    expected_after REAL,
    actual_after REAL
);
CREATE TABLE IF NOT EXISTS report_lines (   -- xodim botga yozgan erkin matn qatorlari: «Mikroimplant 2 ta»
    id INTEGER PRIMARY KEY,
    report_id INTEGER NOT NULL REFERENCES reports(id),
    raw TEXT NOT NULL,
    name TEXT NOT NULL,
    qty REAL NOT NULL,
    product_id TEXT REFERENCES products(id)   -- skladdagi mahsulotga moslangan bo'lsa
);
CREATE TABLE IF NOT EXISTS sklad_alias (    -- tekshiruvchi tasdiqlagan yozuv → mahsulot (keyingi safar o'zi taniydi)
    kalit TEXT PRIMARY KEY,
    product_id TEXT NOT NULL,
    soni INTEGER NOT NULL DEFAULT 1,
    kim TEXT DEFAULT '',
    vaqt TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS qurilma_users (  -- barmoq izi qurilmasidagi foydalanuvchilar (agent yuboradi)
    serial TEXT NOT NULL,
    user_id TEXT NOT NULL,                  -- qurilmadagi raqam (User ID)
    name TEXT DEFAULT '',
    privilege INTEGER DEFAULT 0,
    worker_id INTEGER REFERENCES workers(id),  -- qaysi xodim (saytda bog'lanadi)
    updated_at TEXT,
    PRIMARY KEY (serial, user_id)
);
CREATE TABLE IF NOT EXISTS qurilma_loglari (  -- barmoq izi yozuvlari: kim, qachon (qurilma vaqti, Toshkent)
    id INTEGER PRIMARY KEY,
    serial TEXT NOT NULL,
    user_id TEXT NOT NULL,
    vaqt TEXT NOT NULL,                     -- YYYY-MM-DD HH:MM:SS
    status INTEGER, punch INTEGER,
    keldi_at TEXT NOT NULL,                 -- serverga kelgan vaqt
    UNIQUE (serial, user_id, vaqt)
);
CREATE TABLE IF NOT EXISTS davomat_shtraf (   -- kechikish shtraflari (barmoq izi bo'yicha, kuniga bittadan)
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    serial TEXT NOT NULL,
    user_id TEXT NOT NULL,
    kun TEXT NOT NULL,
    kerak TEXT NOT NULL,          -- belgilangan kelish vaqti (HH:MM)
    keldi TEXT NOT NULL,          -- haqiqiy kelgan vaqti
    daqiqa INTEGER NOT NULL,
    summa INTEGER NOT NULL,
    tolandi INTEGER NOT NULL DEFAULT 0,
    tolandi_at TEXT,
    UNIQUE(serial, user_id, kun)
);
CREATE TABLE IF NOT EXISTS maxfiy (        -- maxfiy kalitlar (Claude so'rovlari bu jadvalni umuman o'qiy olmaydi)
    kalit TEXT PRIMARY KEY,
    qiymat TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS orders (
    id INTEGER PRIMARY KEY,
    product_id TEXT NOT NULL REFERENCES products(id),
    supplier_id INTEGER REFERENCES suppliers(id),
    qty REAL NOT NULL,
    price REAL NOT NULL DEFAULT 0,
    status TEXT NOT NULL,   -- taklif | yuborildi | qabul | bekor
    created_at TEXT NOT NULL,
    sent_at TEXT,
    answered_at TEXT
);
CREATE TABLE IF NOT EXISTS workers (       -- shifokor bo'lmagan xodimlar (maosh shabloni)
    id INTEGER PRIMARY KEY,
    full_name TEXT NOT NULL,
    position TEXT DEFAULT '',
    daily_rate INTEGER NOT NULL DEFAULT 0,  -- kunlik summa, so'm
    extra_rate INTEGER NOT NULL DEFAULT 0,  -- noqulay kun / normadan ko'p ishlagan kun uchun qo'shimcha
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS clinic_days (   -- klinika shu kuni ishladimi
    day TEXT PRIMARY KEY,
    worked INTEGER NOT NULL,
    reported_by INTEGER REFERENCES people(id),
    answered_at TEXT
);
CREATE TABLE IF NOT EXISTS attendance (
    day TEXT NOT NULL,
    worker_id INTEGER NOT NULL REFERENCES workers(id),
    extra INTEGER NOT NULL DEFAULT 0,       -- 1: normadan ko'p ishladi (+qo'shimcha), -1: kamroq ishladi (−qo'shimcha)
    source TEXT DEFAULT 'bot',
    PRIMARY KEY (day, worker_id)
);
CREATE TABLE IF NOT EXISTS bot_guruhlar (   -- bot qo'shilgan Telegram guruhlari
    chat_id INTEGER PRIMARY KEY, nomi TEXT, oxirgi TEXT
);
CREATE TABLE IF NOT EXISTS xulosalar (   -- barmoq izi: ketgandan keyingi kunlik xulosa kimga yuborilgani
    id INTEGER PRIMARY KEY, serial TEXT NOT NULL, user_id TEXT NOT NULL, kun TEXT NOT NULL, ketdi TEXT NOT NULL,
    doctor_id TEXT, vaqt TEXT NOT NULL, yuborildi INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS oylik_xabarlari (   -- «Oylik berildi»: botdagi oylik xabari va xodim tasdig'i
    id INTEGER PRIMARY KEY,
    serial TEXT NOT NULL, user_id TEXT NOT NULL, ism TEXT NOT NULL, person_id INTEGER,
    dan TEXT NOT NULL, gacha TEXT NOT NULL, summa INTEGER NOT NULL, izoh TEXT DEFAULT '',
    yuborildi TEXT, holat TEXT NOT NULL DEFAULT 'kutilmoqda',   -- kutilmoqda | tasdiqladi | etiroz | yuborilmadi
    javob_vaqti TEXT, kim TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS product_photos (
    product_id TEXT PRIMARY KEY,
    mime TEXT NOT NULL,
    data BLOB NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS photo_inbox (     -- «bulutcha»: bosh admin botga yuborgan, hali mahsulotga biriktirilmagan rasmlar
    id INTEGER PRIMARY KEY,
    mime TEXT NOT NULL,
    data BLOB NOT NULL,
    caption TEXT DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS worker_tasks (
    id INTEGER PRIMARY KEY,
    worker_id INTEGER NOT NULL REFERENCES workers(id),
    text TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS doctor_payouts (  -- dastur orqali shifokorga berilgan maosh va avanslar
    id INTEGER PRIMARY KEY,
    doctor_id TEXT NOT NULL,
    doctor_name TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL,                     -- maosh | avans
    period_from TEXT,                       -- maosh qaysi davr uchun (avansda bo'sh)
    period_to TEXT,
    amount INTEGER NOT NULL,                -- qo'lga berilgan summa, so'm
    avans_used INTEGER NOT NULL DEFAULT 0,  -- shu maoshdan ushlangan oldingi avans
    paid_on TEXT NOT NULL,                  -- berilgan sana
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS doctor_opening (  -- hisob boshlanishigacha berilmay qolgan summa
    doctor_id TEXT PRIMARY KEY,
    amount INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS bot_xabarlari (     -- botga xodimlardan kelgan hamma xabar (Claude o'qiydi)
    id INTEGER PRIMARY KEY,
    vaqt TEXT NOT NULL,                 -- Toshkent vaqti
    tg_id INTEGER NOT NULL,             -- yozgan odamning Telegram ID si
    tg_ism TEXT NOT NULL DEFAULT '',    -- Telegram'dagi ismi (@username bilan)
    person_id INTEGER,                  -- botdagi xodim (people.id), bo'lsa
    xodim TEXT NOT NULL DEFAULT '',     -- botdagi ismi
    staff_id TEXT,                      -- Cliniccards xodim id si (tg_staff bo'yicha), bo'lsa
    staff_ism TEXT NOT NULL DEFAULT '',
    matn TEXT NOT NULL DEFAULT '',
    javob TEXT NOT NULL DEFAULT '',     -- bot shu xabarga nima deb javob berdi
    tur TEXT NOT NULL DEFAULT 'boshqa', -- tushum | material | qabul | boshqa
    summa REAL                          -- tushum xabarida aytilgan summa (so'm)
);
CREATE INDEX IF NOT EXISTS ix_botx_vaqt ON bot_xabarlari(vaqt);
CREATE TABLE IF NOT EXISTS tg_staff (          -- Telegram akkaunt ↔ Cliniccards xodimi
    tg_id INTEGER PRIMARY KEY,
    staff_id TEXT NOT NULL,
    staff_ism TEXT NOT NULL DEFAULT '',
    avto INTEGER NOT NULL DEFAULT 0,    -- 1: ism bo'yicha o'zi bog'langan, 0: admin tanlagan
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS tg_users (          -- botga yozgan / ulangan har bir Telegram akkaunt va uning O'Z ismi
    tg_id INTEGER PRIMARY KEY,
    ism TEXT NOT NULL DEFAULT '',       -- dasturdagi ismi
    ism_manba TEXT NOT NULL DEFAULT '', -- '' | 'ozi' (o'zi yozgan) | 'tanlagan' (ro'yxatdan) | 'admin'
    tg_ism TEXT NOT NULL DEFAULT '',    -- Telegram profilidagi ism
    username TEXT NOT NULL DEFAULT '',
    birinchi TEXT, oxirgi TEXT
);
CREATE TABLE IF NOT EXISTS signallar (          -- datchik: Cliniccards'dagi shubhali o'zgarishlar (super adminga boradi)
    id INTEGER PRIMARY KEY,
    vaqt TEXT NOT NULL,
    tur TEXT NOT NULL,                  -- datchik.TUR_UZ: boshqa_bemor | ikki_marta | qabulsiz | tolov_ozgardi | oylik_haftasi | orqa_sana | tolov_shifokor | ...
    kalit TEXT NOT NULL,
    bemor_id TEXT, bemor TEXT, sana TEXT, summa REAL,
    xabar TEXT NOT NULL,
    yuborildi INTEGER NOT NULL DEFAULT 0,   -- nechta super adminga yuborildi
    korildi INTEGER NOT NULL DEFAULT 0,     -- veb-sahifada «ko'rildi» bosilgan
    shifokor_id TEXT, shifokor TEXT,        -- orqa_sana: to'lov kimning hisobiga
    ulush REAL, davr TEXT,                  -- orqa_sana: shifokor ulushi, oylik davri «dan|gacha»
    qoshimcha REAL,                         -- orqa_sana: davr oyligi berilgan — keyingi oylikka qo'shiladigan summa
    oylikka INTEGER NOT NULL DEFAULT 0,     -- «oylikka qo'shildi» bosilgan
    tarixiy INTEGER NOT NULL DEFAULT 0,     -- birinchi tekshiruvdagi eski holat (Telegram'ga yuborilmagan)
    UNIQUE (tur, kalit)
);
CREATE TABLE IF NOT EXISTS datchik_kuzatuv (    -- datchik: oxirgi ko'rgan holat (ish, akt, to'lov summalari)
    tur TEXT NOT NULL, kalit TEXT NOT NULL, qiymat REAL, malumot TEXT,
    PRIMARY KEY (tur, kalit)
);
CREATE TABLE IF NOT EXISTS tushum_tasdiqlari (  -- kunlik tushum tasdiqlari (Claude yoki veb orqali)
    id INTEGER PRIMARY KEY,
    sana TEXT NOT NULL,
    summa INTEGER NOT NULL,
    kassa_summa INTEGER,                -- tasdiq paytida Cliniccards'dagi shu kungi to'lovlar jami
    tasdiqladi TEXT NOT NULL,
    vaqt TEXT NOT NULL,
    bekor_vaqt TEXT,                    -- bekor qilingan bo'lsa
    bekor_qildi TEXT
);
CREATE TABLE IF NOT EXISTS qabul_belgilari (    -- qabul holati belgilari: keldi / kelmadi
    id INTEGER PRIMARY KEY,
    visit_id TEXT NOT NULL,
    patient_id TEXT,
    sana TEXT,
    eski_holat TEXT,                    -- Cliniccards'dagi oldingi holat (bekor qilinganda qaytariladi)
    yangi_holat TEXT NOT NULL,          -- VISITED | DID_NOT_COME
    cliniccards TEXT NOT NULL DEFAULT '',  -- 'yozildi' yoki xato matni
    kim TEXT NOT NULL,
    vaqt TEXT NOT NULL,
    bekor_vaqt TEXT,
    bekor_qildi TEXT
);
CREATE TABLE IF NOT EXISTS yozuv_jurnali (      -- har bir yozish: kim, qachon, nima o'zgardi; bekor qilish shu yerdan
    id INTEGER PRIMARY KEY,
    vaqt TEXT NOT NULL,
    kim TEXT NOT NULL,
    manba TEXT NOT NULL,                -- claude | veb
    amal TEXT NOT NULL,                 -- tushum_tasdiq | qabul_holati | bekor
    jadval TEXT NOT NULL,
    yozuv_id INTEGER,
    eski TEXT,                          -- JSON
    yangi TEXT,                         -- JSON
    izoh TEXT NOT NULL DEFAULT '',
    bekor_qilingan INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS bot_state (chat_id INTEGER PRIMARY KEY, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS payment_moves (   -- eski xatolar: to'lov boshqa shifokorga o'tkazilgan
    patient_id TEXT NOT NULL,
    paid_at TEXT NOT NULL,       -- to'lov vaqti, daqiqagacha (YYYY-MM-DD HH:MM)
    amount TEXT NOT NULL,
    payment_id TEXT DEFAULT '',
    doctor_id TEXT NOT NULL,     -- pul shu shifokorga yoziladi
    created_at TEXT NOT NULL,
    PRIMARY KEY (patient_id, paid_at, amount)
);
"""


def now() -> str:
    return datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S")


def today() -> str:
    return datetime.now(TZ).strftime("%Y-%m-%d")


def new_token() -> str:
    return secrets.token_urlsafe(9).replace("-", "x").replace("_", "y")


class DB:
    def __init__(self, path: str | Path):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.lock = threading.RLock()
        with self.lock:
            self.conn.executescript(SCHEMA)
            for table, col, ddl in (
                ("people", "is_attendance", "INTEGER NOT NULL DEFAULT 0"),
                ("people", "worker_id", "INTEGER"),
                ("suppliers", "contact", "TEXT DEFAULT ''"),
                ("workers", "tg", "TEXT DEFAULT ''"),
                ("people", "tg_name", "TEXT DEFAULT ''"),      # ulangan Telegram akkaunt (ism @username)
                ("suppliers", "tg_name", "TEXT DEFAULT ''"),
                ("people", "linked_at", "TEXT"),
                ("reports", "text", "TEXT DEFAULT ''"),
                ("people", "is_owner", "INTEGER NOT NULL DEFAULT 0"),   # bosh admin: bulutchaga rasm yuboradi
                ("suppliers", "linked_at", "TEXT"),
                ("people", "created_at", "TEXT"),
                ("people", "is_super", "INTEGER NOT NULL DEFAULT 0"),   # super admin: datchik signallari, davomatni tahrirlash
                ("signallar", "shifokor_id", "TEXT"), ("signallar", "shifokor", "TEXT"),
                ("signallar", "ulush", "REAL"), ("signallar", "davr", "TEXT"), ("signallar", "qoshimcha", "REAL"),
                ("signallar", "oylikka", "INTEGER NOT NULL DEFAULT 0"),
                ("signallar", "tarixiy", "INTEGER NOT NULL DEFAULT 0"),
                # sklad tanish: taxmin, tekshiruvchi qarori, spisaniye nazorati
                ("report_lines", "ishonch", "TEXT"), ("report_lines", "manba", "TEXT"),
                ("report_lines", "taxmin_id", "TEXT"), ("report_lines", "taxmin_qty", "REAL"),
                ("report_lines", "holat", "TEXT"),          # kutilmoqda | togri | tuzatildi | olinmagan | takror
                ("report_lines", "takror_of", "INTEGER"),   # boshqa xodim shu kuni shu mahsulotni yozgan
                ("report_lines", "tekshirdi", "INTEGER"), ("report_lines", "tekshirildi", "TEXT"),
                ("report_lines", "spisat", "REAL NOT NULL DEFAULT 0"), ("report_lines", "spisat_at", "TEXT"),
                ("report_lines", "ogoh24", "TEXT"),
                # barmoq izi: qurilma soati noto'g'ri bo'lsa — to'g'rilangan vaqt; guruhga xabar yuborildimi
                ("qurilma_loglari", "real_vaqt", "TEXT"), ("qurilma_loglari", "xabar", "INTEGER NOT NULL DEFAULT 0"),
                ("qurilma_loglari", "tur", "TEXT"),
                # barmoq izi xodimlari: guruh, ish vaqti, kechikish shtrafi
                ("qurilma_users", "guruh", "TEXT"), ("qurilma_users", "kelish", "TEXT"), ("qurilma_users", "ketish", "TEXT"),
                ("qurilma_users", "shtraf_summa", "INTEGER NOT NULL DEFAULT 0"),
                ("qurilma_users", "shtraf_birlik", "TEXT NOT NULL DEFAULT 'daqiqa'"),
                ("qurilma_users", "tartib", "INTEGER"),
                # Sozlamalar → Xodimlar: oylik turi (foiz/fiks), fiks oylik, Cliniccards kontragenti, Telegram (people.id)
                ("qurilma_users", "oylik_turi", "TEXT"), ("qurilma_users", "fiks_oylik", "INTEGER NOT NULL DEFAULT 0"),
                ("qurilma_users", "kontragent", "TEXT"), ("qurilma_users", "person_id", "INTEGER"),
                ("products", "tortma", "TEXT"),   # sklad bo'limi (klinikadagi tortma)
                ("products", "yorliq", "TEXT"), ("products", "yorliq_turi", "TEXT"),  # plitkadagi katta yozuv (razmer) va turi
                ("people", "token_vaqt", "TEXT"),  # taklif havolasi berilgan vaqt (1 kun amal qiladi)
            ):  # eski bazaga yangi ustunlar
                cols = {r["name"] for r in self.conn.execute(f"PRAGMA table_info({table})")}
                if col not in cols:
                    self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")
                    if (table, col) == ("people", "token_vaqt"):
                        self.conn.execute("UPDATE people SET token_vaqt=datetime('now', '+5 hours')")
            self.conn.execute("""CREATE TRIGGER IF NOT EXISTS people_token_new AFTER INSERT ON people
                                 WHEN NEW.token_vaqt IS NULL BEGIN
                                 UPDATE people SET token_vaqt = datetime('now', '+5 hours') WHERE id = NEW.id; END""")
            self.conn.execute("""CREATE TRIGGER IF NOT EXISTS people_token_upd AFTER UPDATE OF token ON people
                                 WHEN NEW.token IS NOT OLD.token BEGIN
                                 UPDATE people SET token_vaqt = datetime('now', '+5 hours') WHERE id = NEW.id; END""")
            self.conn.execute("""CREATE TRIGGER IF NOT EXISTS people_created AFTER INSERT ON people
                                 WHEN NEW.created_at IS NULL BEGIN
                                 UPDATE people SET created_at = datetime('now', '+5 hours') WHERE id = NEW.id; END""")
            # eski ma'lumotdan Telegram akkauntlar ro'yxati (bir marta, takrorlanmaydi)
            self.conn.execute("""INSERT OR IGNORE INTO tg_users(tg_id, tg_ism, birinchi, oxirgi)
                                 SELECT tg_id, MAX(tg_ism), MIN(vaqt), MAX(vaqt) FROM bot_xabarlari GROUP BY tg_id""")
            self.conn.execute("""INSERT OR IGNORE INTO tg_users(tg_id, tg_ism, birinchi)
                                 SELECT chat_id, COALESCE(tg_name, ''), linked_at FROM people WHERE chat_id IS NOT NULL""")

    # --- umumiy ----------------------------------------------------------
    def q(self, sql: str, args: tuple = ()) -> list[sqlite3.Row]:
        with self.lock:
            return self.conn.execute(sql, args).fetchall()

    def one(self, sql: str, args: tuple = ()) -> sqlite3.Row | None:
        rows = self.q(sql, args)
        return rows[0] if rows else None

    def run(self, sql: str, args: tuple = ()) -> int:
        with self.lock:
            return self.conn.execute(sql, args).lastrowid

    def tx(self):
        """`with db.tx():` — bir nechta o'zgarishni bitta tranzaksiyada bajarish."""
        db = self

        class _Tx:
            def __enter__(self):
                db.lock.acquire()
                db.conn.execute("BEGIN")

            def __exit__(self, exc_type, *_):
                try:
                    db.conn.execute("ROLLBACK" if exc_type else "COMMIT")
                finally:
                    db.lock.release()
        return _Tx()

    def meta(self, key: str, default: str | None = None) -> str | None:
        row = self.one("SELECT value FROM meta WHERE key=?", (key,))
        return row["value"] if row else default

    def set_meta(self, key: str, value: str) -> None:
        self.run("INSERT INTO meta(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                 (key, value))

    # --- bot holati -------------------------------------------------------
    def state(self, chat_id: int) -> dict:
        row = self.one("SELECT data FROM bot_state WHERE chat_id=?", (chat_id,))
        return json.loads(row["data"]) if row else {}

    def set_state(self, chat_id: int, data: dict | None) -> None:
        if not data:
            self.run("DELETE FROM bot_state WHERE chat_id=?", (chat_id,))
        else:
            self.run("INSERT INTO bot_state(chat_id, data) VALUES(?, ?) "
                     "ON CONFLICT(chat_id) DO UPDATE SET data=excluded.data", (chat_id, json.dumps(data)))

    # --- qoldiq -----------------------------------------------------------
    def move(self, product_id: str, delta: float, kind: str, ref: str = "", note: str = "") -> None:
        """Harakat yozadi va qoldiqni yangilaydi (chaqiruvchi tranzaksiya ichida bo'lishi mumkin)."""
        with self.lock:
            self.conn.execute("INSERT INTO movements(product_id, delta, kind, ref, note, created_at) VALUES(?,?,?,?,?,?)",
                              (product_id, delta, kind, ref, note, now()))
            self.conn.execute("UPDATE products SET qty = qty + ? WHERE id=?", (delta, product_id))

    def set_qty(self, product_id: str, actual: float, ref: str = "", note: str = "") -> float:
        """Qoldiqni haqiqiy songa tenglashtiradi (inventarizatsiya). Farqni qaytaradi."""
        row = self.one("SELECT qty FROM products WHERE id=?", (product_id,))
        diff = actual - (row["qty"] if row else 0)
        if diff:
            self.move(product_id, diff, "tuzatish", ref, note)
        return diff
