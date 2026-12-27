"""Telegram bot — soddalashtirilgan tartib.

1. Har kuni DAVOMAT vaqtida (standart 12:00) «Davomat» xodimlariga: «Bugun klinika ishladimi?» — [Ishladi] [Ishlamadi].
   «Ishlamadi» — shu bilan tugaydi. «Ishladi» — har xodim uchun: ✅ Keldi · ❌ Kelmadi · ➕ Qo'shimcha ishladi.
   ✅ — bir kunlik to'liq smena; ➕ — smena + qo'shimcha summa. Natija super adminga [✏️ Tahrirlash] bilan.
2. Har kuni SKLAD vaqtida (standart 19:00), klinika ishlagan bo'lsa, «Oladi» xodimlariga ismi bilan:
   «Bugun skladdan nima oldingiz? Ro'yxatni raqamlab yozing: 1. Mikroimplant 2 ta ...» — [Hech narsa olmadim].
   Ro'yxat super adminga boradi va Claude (bot_xabarlari, sklad_holati) ko'radi.
3. Skladda mahsulot chegarasidan kam qolsa — super adminga «Kam qoldi, olish kerak».
4. Datchik signallari — super adminga.
Hozircha barcha «admin» xabarlari super adminga boradi (alohida «Admin» vazifasi o'chirilgan).
Vaqtlar dasturdagi ⚙ Sozlamalar → Telegram bo'limida o'zgartiriladi.

Telegram boti odamga birinchi bo'lib yoza olmaydi: har bir xodim va sotuvchi dasturdagi
maxsus havolani bir marta ochib «Start» bosadi (`/start <token>`).
"""
from __future__ import annotations

import os
import threading
import time
import traceback
from datetime import datetime, timedelta

import httpx

import staff
import botlog
import tgusers
import stock
import barmoq
import sklad_tanish
from db import DB, TZ, now, today

fq = stock.fmt_qty


def pul(v) -> str:
    return f"{float(v):,.0f}".replace(",", " ")


class TelegramAPI:
    def __init__(self, token: str, transport: httpx.BaseTransport | None = None):
        self.token = token
        self.http = httpx.Client(base_url=f"https://api.telegram.org/bot{token}/", timeout=40, transport=transport)

    def call(self, method: str, **params):
        r = self.http.post(method, json={k: v for k, v in params.items() if v is not None})
        body = r.json()
        if not body.get("ok"):
            raise RuntimeError(f"Telegram {method}: {body.get('description')} ({body.get('error_code')})")
        return body["result"]

    def download(self, file_id: str) -> bytes:
        path = self.call("getFile", file_id=file_id)["file_path"]
        r = self.http.get(f"https://api.telegram.org/file/bot{self.token}/{path}")
        r.raise_for_status()
        return r.content


def kb(*rows) -> dict:
    """kb([("Ha", "data"), ...], ...) → inline klaviatura."""
    return {"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in row] for row in rows]}


class Bot:
    def __init__(self, db: DB, api: TelegramAPI, clinic: str = "Klinika"):
        self.db = db
        self.api = api
        self.clinic = clinic
        self.username = db.meta("bot_username") or os.environ.get("TELEGRAM_BOT_USERNAME", "")
        self.last_error = ""
        self._msg_id = None
        self._log: tuple | None = None   # (chat_id, bot_xabarlari.id, tur, summa) — hozir ishlanayotgan xabar

    # ------------------------------------------------------------------ yordamchi
    def send(self, chat_id, text, markup=None):
        if self._log and self._log[0] == chat_id:   # javobni xabar yoniga yozib qo'yamiz (Claude ko'radi)
            try:
                botlog.add_reply(self.db, self._log[1], text)
            except Exception:
                pass
        try:
            return self.api.call("sendMessage", chat_id=chat_id, text=text, reply_markup=markup)
        except Exception as e:  # bitta xabar yuborilmasa, qolgan ish to'xtamasin
            self.last_error = str(e)
            return None

    def link(self, token: str) -> str:
        return f"https://t.me/{self.username}?start={token}" if self.username else f"(bot nomi noma'lum) /start {token}"

    @property
    def ok(self) -> bool:
        """Bot Telegram bilan ishlayaptimi (nomi ma'lum va oxirgi so'rov xatosiz)."""
        return bool(self.username) and not self.last_error

    @staticmethod
    def tg_name(user: dict) -> str:
        name = " ".join(x for x in (user.get("first_name"), user.get("last_name")) if x)
        if user.get("username"):
            name = f"{name} @{user['username']}".strip()
        return name or str(user.get("id") or "")

    def person(self, chat_id):
        return self.db.one("SELECT * FROM people WHERE chat_id=?", (chat_id,))

    def admins(self):
        """Hozircha barcha admin xabarlari super adminga boradi."""
        return self.db.q("SELECT * FROM people WHERE is_super=1 AND chat_id IS NOT NULL")

    def checkers(self):
        return self.db.q("SELECT * FROM people WHERE is_checker=1 AND chat_id IS NOT NULL")

    def to_admins(self, text, markup=None):
        for a in self.admins():
            self.send(a["chat_id"], text, markup)

    def identify(self) -> None:
        try:
            me = self.api.call("getMe")
            self.username = me.get("username", "")
            self.db.set_meta("bot_username", self.username)
        except Exception as e:
            self.last_error = str(e)

    # ------------------------------------------------------------------ kunlik so'rov
    def ask_takers(self, force: bool = False) -> int:
        """«Oladi» xodimlariga ismi bilan: bugun skladdan nima oldingiz? (klinika ishlamagan kuni so'ralmaydi)."""
        day = today()
        cd = self.db.one("SELECT worked FROM clinic_days WHERE day=?", (day,))
        if cd and not cd["worked"] and not force:
            return 0
        absent = staff.day_marks(self.db, day) if cd else {}
        sent = 0
        for p in self.db.q("SELECT * FROM people WHERE is_taker=1 AND chat_id IS NOT NULL"):
            if not force and self.db.one("SELECT 1 FROM reports WHERE person_id=? AND day=?", (p["id"], day)):
                continue
            if p["worker_id"] and absent.get(p["worker_id"]) == "yoq":
                continue                                   # bugun ishga kelmagan
            if not self.db.meta(f"sklad_tugma_{p['id']}"):      # eski xodimlarga ham «📦 Sklad so'rovi» tugmasi bir marta
                self.taker_button(p["chat_id"], True)
            rid = self.db.run("INSERT INTO reports(person_id, day, status, created_at) VALUES(?,?,?,?)",
                              (p["id"], day, "kiritilmoqda", now()))
            self.db.set_state(p["chat_id"], {"step": "list", "report": rid})
            self.send(p["chat_id"], f"{p['name']}, bugun ({datetime.fromisoformat(day):%d.%m.%Y}) skladdan nima oldingiz?\n"
                                    + self.ASK_LIST, self.mini_kb([[("Hech narsa olmadim", f"r:no:{rid}")]]))
            sent += 1
        return sent

    def supers(self):
        return self.db.q("SELECT * FROM people WHERE is_super=1 AND chat_id IS NOT NULL")

    def to_supers(self, text, markup=None) -> int:
        n = 0
        for a in self.supers():
            self.send(a["chat_id"], text, markup)
            n += 1
        return n

    # ------------------------------------------------------------------ davomat
    ATT_BTN = (("keldi", "✅ Keldi"), ("yoq", "❌ Kelmadi"), ("qoshimcha", "➕ Qo'shimcha"))

    def ask_attendance(self, force: bool = False) -> int:
        day = today()
        if not force and self.db.one("SELECT 1 FROM clinic_days WHERE day=?", (day,)):
            return 0
        sent = 0
        d = datetime.fromisoformat(day)
        for p in self.db.q("SELECT * FROM people WHERE is_attendance=1 AND chat_id IS NOT NULL"):
            self.send(p["chat_id"], f"Bugun {d:%d.%m.%Y} ({staff.WEEKDAYS[d.weekday()]}) klinika ishladimi?",
                      kb([("✅ Ishladi", f"att:w:{day}:1"), ("❌ Ishlamadi", f"att:w:{day}:0")]))
            sent += 1
        return sent

    def open_attendance(self, chat_id, day, edit: bool) -> bool:
        marks = staff.day_marks(self.db, day)
        if not marks:
            return False
        if not self.db.one("SELECT 1 FROM attendance WHERE day=?", (day,)):
            marks = {w: "keldi" for w in marks}          # yangi kun: hamma «keldi», kelmaganini o'zgartiradi
        self.db.set_state(chat_id, {"step": "att", "day": day, "marks": {str(k): v for k, v in marks.items()},
                                    "edit": edit})
        d = datetime.fromisoformat(day)
        head = "✏️ Davomatni tahrirlash" if edit else "Qaysi xodim ishga keldi?"
        self.send(chat_id, f"{head} — {d:%d.%m.%Y} ({staff.WEEKDAYS[d.weekday()]})\n"
                           "Har xodim uchun bosing: ✅ Keldi (bir kunlik smena) · ❌ Kelmadi · ➕ Qo'shimcha ishladi "
                           "(smena + qo'shimcha summa). Keyin «💾 Saqlash».", self._att_kb(day, marks))
        return True

    def _att_kb(self, day, marks: dict):
        names = {w["id"]: w["full_name"] for w in self.db.q("SELECT id, full_name FROM workers")}
        rows = []
        for wid, state in marks.items():
            wid = int(wid)
            rows.append([(f"{names.get(wid, f'#{wid}')}: {staff.STATE_UZ[state]}", "att:n")])
            rows.append([(("• " if state == k else "") + icon, f"att:s:{day}:{wid}:{k}") for k, icon in self.ATT_BTN])
        rows.append([("💾 Saqlash", f"att:save:{day}")])
        return kb(*rows)

    def _att_summary(self, day) -> str:
        d = datetime.fromisoformat(day).date()
        cd = self.db.one("SELECT worked FROM clinic_days WHERE day=?", (day,))
        if cd and not cd["worked"]:
            return f"Davomat {d:%d.%m.%Y}: klinika ishlamadi."
        pays = {wp.worker["id"]: wp for wp in staff.payroll(self.db, d, d)}
        lines = []
        for wid, state in staff.day_marks(self.db, day).items():
            wp = pays.get(wid)
            name = wp.worker["full_name"] if wp else f"#{wid}"
            money = f" — {pul(wp.total)} so'm" if wp and wp.worked else ""
            lines.append(f"• {name}: {staff.STATE_UZ[state]}{money}")
        total = sum(wp.total for wp in pays.values())
        rest = "\nBugun dam olish kuni: kelganlarga qo'shimcha hisoblandi." if staff.is_rest_day(d) else ""
        return f"Davomat {d:%d.%m.%Y}:\n" + "\n".join(lines) + f"\nJami: {pul(total)} so'm.{rest}"

    def on_attendance(self, chat_id, p, parts):
        action = parts[0]
        st = self.db.state(chat_id)
        is_super = bool(p["is_super"])
        if action == "n":
            return
        if action == "e":                                  # super admin: tahrirlash
            if not is_super:
                self.send(chat_id, "Davomatni faqat super admin tahrirlaydi.")
                return
            d = datetime.fromisoformat(parts[1])
            self.send(chat_id, f"✏️ {d:%d.%m.%Y} — klinika ishladimi?",
                      kb([("✅ Ishladi", f"att:w:{parts[1]}:1"), ("❌ Ishlamadi", f"att:w:{parts[1]}:0")]))
            return
        if action == "w":                                  # «Bugun klinika ishladimi?»
            day = parts[1]
            done = self.db.one("SELECT c.*, pe.name FROM clinic_days c LEFT JOIN people pe ON pe.id=c.reported_by "
                               "WHERE c.day=?", (day,))
            if done and not is_super and done["reported_by"] != p["id"]:
                self.send(chat_id, f"Bugungi davomatni {done['name'] or 'boshqa xodim'} allaqachon yubordi. "
                                   "Xato bo'lsa, super admin tahrirlaydi.")
                return
            if parts[2] == "1":
                self.open_attendance(chat_id, day, edit=bool(done))
                return
            old = self._att_summary(day) if done else ""
            staff.save_day(self.db, day, False, [], [], p["id"])
            self._att_finish(chat_id, p, day, old, bool(done))
            return
        if action in ("t", "ok"):                          # eski formatdagi xabar
            self.send(chat_id, "Bu eski davomat xabari. Yangisi bilan belgilang.")
            return
        day = parts[1]
        if st.get("step") != "att" or st.get("day") != day:
            self.send(chat_id, "Bu davomat xabari eskirgan yoki allaqachon saqlangan.")
            return
        done = self.db.one("SELECT c.*, pe.name FROM clinic_days c LEFT JOIN people pe ON pe.id=c.reported_by WHERE c.day=?",
                           (day,))
        if done and not st.get("edit") and not is_super and done["reported_by"] != p["id"]:
            self.db.set_state(chat_id, None)
            self.send(chat_id, f"Bugungi davomatni {done['name'] or 'boshqa xodim'} allaqachon yubordi. "
                               "Xato bo'lsa, super admin tahrirlaydi.")
            return
        if action == "s":
            st["marks"][parts[2]] = parts[3] if parts[3] in ("keldi", "yoq", "qoshimcha") else "keldi"
            self.db.set_state(chat_id, st)
            try:
                self.api.call("editMessageReplyMarkup", chat_id=chat_id, message_id=self._msg_id,
                              reply_markup=self._att_kb(day, st["marks"]))
            except Exception:
                pass
            return
        old = self._att_summary(day) if done else ""
        if action == "off":
            staff.save_day(self.db, day, False, [], [], p["id"])
        elif action == "save":
            staff.save_marks(self.db, day, {int(k): v for k, v in st["marks"].items()}, p["id"])
        else:
            return
        self._att_finish(chat_id, p, day, old, bool(st.get("edit")) or bool(done))

    def _att_finish(self, chat_id, p, day, old: str, edited: bool):
        """Saqlangandan keyin: yuborganga rahmat, super adminga natija + [✏️ Tahrirlash]."""
        self.db.set_state(chat_id, None)
        text = self._att_summary(day)
        self.send(chat_id, "Rahmat! Yozib qo'ydim ✅\n" + text)
        note = f"✏️ {p['name']} davomatni tahrirladi.\nOldin: {old}\nEndi: {text}" if edited and old else f"{text}\nYubordi: {p['name']}"
        sent_to = {chat_id}
        for a in self.supers():
            if a["chat_id"] not in sent_to:
                self.send(a["chat_id"], note, kb([("✏️ Tahrirlash", f"att:e:{day}")]))
                sent_to.add(a["chat_id"])
        if p["is_super"]:   # super admin o'zi yuborgan bo'lsa ham, keyin tahrirlash tugmasi qolsin
            self.send(chat_id, "Kerak bo'lsa yana tahrirlang:", kb([("✏️ Tahrirlash", f"att:e:{day}")]))

    # ------------------------------------------------------------------ yangilanishlar
    def remember_group(self, chat: dict, active: bool = True) -> None:
        """Bot qo'shilgan guruhlar ro'yxati (Sozlamalar → Xodimlar'da davomat guruhini tanlash uchun)."""
        if chat.get("type") not in ("group", "supergroup"):
            return
        try:
            if active:
                self.db.run("""INSERT INTO bot_guruhlar(chat_id, nomi, oxirgi) VALUES(?,?,?) ON CONFLICT(chat_id)
                               DO UPDATE SET nomi=excluded.nomi, oxirgi=excluded.oxirgi""",
                            (int(chat["id"]), str(chat.get("title") or "")[:120], datetime.now(TZ).strftime("%Y-%m-%d %H:%M")))
            else:
                self.db.run("DELETE FROM bot_guruhlar WHERE chat_id=?", (int(chat["id"]),))
                if self.db.meta("davomat_guruh") == str(chat["id"]):
                    self.db.set_meta("davomat_guruh", "")
        except Exception as e:
            self.last_error = f"Guruhni saqlab bo'lmadi: {e}"

    def handle(self, upd: dict) -> None:
        if "my_chat_member" in upd:                     # bot guruhga qo'shildi / chiqarildi
            m = upd["my_chat_member"]
            st = (m.get("new_chat_member") or {}).get("status")
            self.remember_group(m.get("chat") or {}, st in ("member", "administrator", "creator", "restricted"))
            return
        if "callback_query" in upd:
            cq = upd["callback_query"]
            chat_id = cq["message"]["chat"]["id"]
            try:
                self.api.call("answerCallbackQuery", callback_query_id=cq["id"])
            except Exception:
                pass
            data = cq.get("data") or ""
            self._msg_id = cq["message"]["message_id"]
            if not data.startswith("att:t:"):  # belgilash tugmalari qoladi, qolganlari bosilgach olinadi
                try:
                    self.api.call("editMessageReplyMarkup", chat_id=chat_id, message_id=self._msg_id,
                                  reply_markup={"inline_keyboard": []})
                except Exception:
                    pass
            if cq["message"]["chat"].get("type", "private") == "private" and not self.registered(chat_id):
                self.send(chat_id, self.NOT_REGISTERED)
                return
            self.on_button(chat_id, data)
        elif "message" in upd:
            msg = upd["message"]
            chat_id = msg["chat"]["id"]
            if msg["chat"].get("type") in ("group", "supergroup"):
                self.remember_group(msg["chat"])
                self.on_group(msg)              # guruhda faqat /ulash va /uzish; boshqa yozuvlarga javob bermaydi
                return
            try:
                step = self.db.state(chat_id).get("step")
                rid = botlog.log(self.db, msg, step)
                row = self.db.one("SELECT tur, summa FROM bot_xabarlari WHERE id=?", (rid,))
                self._log = (chat_id, rid, row["tur"], row["summa"])
            except Exception as e:  # yozib bo'lmasa ham bot ishlayversin
                self.last_error = f"Xabarni saqlab bo'lmadi: {e}"
                self._log = None
            try:
                if not self.maybe_ask_name(msg, chat_id):
                    self._handle_message(msg, chat_id)
            finally:
                self._log = None

    # ------------------------------------------------------------------ davomat guruhi
    def on_group(self, msg: dict) -> None:
        text = (msg.get("text") or "").strip().split("@")[0].lower()
        if text not in ("/ulash", "/uzish"):
            return
        chat_id = msg["chat"]["id"]
        who = (msg.get("from") or {}).get("id")
        p = self.db.one("SELECT * FROM people WHERE chat_id=? AND is_super=1", (who,)) if who else None
        if not p:
            self.send(chat_id, "Guruhni faqat super admin ulaydi (bot bilan shaxsiy chatda ulangan bo'lishi kerak).")
            return
        if text == "/ulash":
            self.db.set_meta("davomat_guruh", str(chat_id))
            self.db.set_meta("davomat_guruh_nomi", str(msg["chat"].get("title") or ""))
            self.send(chat_id, "✅ Bu guruh davomat guruhi sifatida ulandi. Barmoq izi xabarlari shu yerga keladi.")
        else:
            self.db.set_meta("davomat_guruh", "")
            self.send(chat_id, "Guruh uzildi: davomat xabarlari endi bu yerga kelmaydi.")

    def to_group(self, text) -> bool:
        g = self.db.meta("davomat_guruh")
        if not g:
            return False
        self.send(int(g), text)
        return True

    # ------------------------------------------------------------------ yangi odam: ismini so'rash
    ASK_NAME = ("Assalomu alaykum! Siz kimsiz? Ro'yxatdan o'zingizni tanlang yoki ism-familiyangizni yozib yuboring.")

    NOT_REGISTERED = "Siz ro'yxatdan o'tmagansiz."

    def registered(self, chat_id) -> bool:
        return bool(self.person(chat_id) or self.db.one("SELECT 1 FROM suppliers WHERE chat_id=?", (chat_id,)))

    def maybe_ask_name(self, msg: dict, chat_id) -> bool:
        """Ro'yxatdan o'tmagan odam: faqat amaldagi taklif havolasi (/start token) ishlaydi, boshqa hamma narsaga —
        «Siz ro'yxatdan o'tmagansiz». Ism so'ralmaydi, ro'yxat ko'rsatilmaydi."""
        if msg["chat"].get("type", "private") != "private":
            return False
        if self.registered(chat_id):
            return False
        text = (msg.get("text") or "").strip()
        if text.startswith("/start") and text[6:].strip():
            return False                           # on_start tekshiradi
        self.send(chat_id, self.NOT_REGISTERED)
        return True

    def save_own_name(self, chat_id, ism, manba, staff=None) -> None:
        ism = " ".join(ism.split())[:80]
        if len(ism) < 2:
            self.send(chat_id, "Ismingizni to'liq yozing (masalan: Karimova Madina).")
            return
        tgusers.set_name(self.db, chat_id, ism, manba)
        if staff:
            import ichki
            ichki.link_staff(self.db, chat_id, staff, avto=True)
        self.db.set_state(chat_id, None)
        u = tgusers.identity(self.db, chat_id)
        tg = (u["tg_ism"] + (f" @{u['username']}" if u["username"] else "")).strip()
        self.send(chat_id, f"Rahmat, {ism}! Yozib oldim ✅ Endi xabarlaringiz shu ism bilan saqlanadi.")
        self.to_admins(f"🆕 Botga yangi odam yozdi: «{ism}» ({tg or chat_id}, ID {chat_id}).\n"
                       "Tekshirib, kerak bo'lsa dasturda bog'lang: Sozlamalar → Xodimlar.")

    def _handle_message(self, msg: dict, chat_id) -> None:
        text = (msg.get("text") or "").strip()
        if msg.get("photo") or str((msg.get("document") or {}).get("mime_type", "")).startswith("image/"):
            self.on_photo(chat_id, msg)
        elif text.startswith("/start"):
            self.on_start(chat_id, text[6:].strip(), msg.get("from") or {})
        elif text in ("/oldim", self.SKLAD_BTN):
            self.start_manual_report(chat_id)
        elif text in ("/bekor", "/cancel"):
            self.db.set_state(chat_id, None)
            self.send(chat_id, "Bekor qilindi.")
        else:
            self.on_text(chat_id, text)

    def token_ok(self, p) -> bool:
        """Taklif havolasi: bir martalik (ulangandan keyin almashtiriladi) va 1 kun amal qiladi."""
        if p["chat_id"]:
            return False
        v = p["token_vaqt"] if "token_vaqt" in p.keys() else None
        if not v:
            return True
        try:
            return datetime.fromisoformat(v) >= datetime.fromisoformat(now()) - timedelta(days=1)
        except ValueError:
            return False

    def on_start(self, chat_id, token, user):
        if token:
            p = self.db.one("SELECT * FROM people WHERE token=?", (token,))
            if p and p["chat_id"] == chat_id:
                self.send(chat_id, f"{p['name']}, siz {self.clinic} botiga ulangansiz.")
                return
            if p and not self.token_ok(p):
                if p["chat_id"]:
                    self.to_admins(f"⚠️ {p['name']} havolasini boshqa akkaunt ochdi: {self.tg_name(user)} (ID {chat_id}). Ulanmadi.")
                p = None
            if p and self.person(chat_id):              # bu akkaunt boshqa xodimga ulangan
                self.send(chat_id, "Bu Telegram akkaunt boshqa xodimga ulangan. Administratorga murojaat qiling.")
                return
            if p:
                from db import new_token
                tgusers.bind_chat(self.db, p["id"], chat_id, self.tg_name(user))
                self.db.run("UPDATE people SET token=? WHERE id=?", (new_token(), p["id"]))   # havola endi ishlamaydi
                if p["chat_id"] != chat_id:
                    self.to_admins(f"✅ Botga ulandi: {p['name']} ({self.tg_name(user)})")
                roles = [r for r, f in (("sklad hisoboti", p["is_taker"]), ("sklad tekshiruvi", p["is_checker"]),
                                        ("tasdiq va buyurtmalar", p["is_admin"]), ("kunlik davomat", p["is_attendance"])) if f]
                self.send(chat_id, f"{p['name']}, siz {self.clinic} botiga ulandingiz.\nVazifangiz: {', '.join(roles) or '—'}."
                          + ("\nSkladdan narsa olganingizda istalgan vaqtda /oldim deb yozishingiz mumkin." if p["is_taker"] else ""))
                return
            s = self.db.one("SELECT * FROM suppliers WHERE token=?", (token,))
            if s:
                if s["chat_id"] and s["chat_id"] != chat_id:
                    self.send(chat_id, "Bu havola boshqa Telegram akkauntga ulangan. Administratordan yangi havola so'rang.")
                    return
                self.db.run("UPDATE suppliers SET chat_id=?, tg_name=?, linked_at=? WHERE id=?",
                            (chat_id, self.tg_name(user), now(), s["id"]))
                self.send(chat_id, f"Assalomu alaykum! Siz {self.clinic} klinikasining sotuvchilar ro'yxatiga ulandingiz "
                                   f"({s['name']}). Buyurtmalar shu yerga keladi.")
                self.to_admins(f"✅ Sotuvchi botga ulandi: {s['name']}"
                               + (f" — {s['contact']}" if s["contact"] else "") + f" ({self.tg_name(user)})")
                return
        p = self.person(chat_id)
        if p:
            self.send(chat_id, f"{p['name']}, siz {self.clinic} botiga ulangansiz.")
            return
        if self.db.one("SELECT 1 FROM suppliers WHERE chat_id=?", (chat_id,)):
            self.send(chat_id, f"Siz {self.clinic} sotuvchilar ro'yxatiga ulangansiz.")
            return
        self.send(chat_id, self.NOT_REGISTERED)

    def link_worker(self, chat_id, user) -> bool:
        """Hamshiralar ro'yxatida Telegram ID yoki @username kiritilgan bo'lsa, havolasiz ham taniydi."""
        uname = (user.get("username") or "").lower()
        uid = str(user.get("id") or chat_id)
        w = next((w for w in self.db.q("SELECT * FROM workers WHERE active=1 AND tg<>''")
                  if w["tg"] == uid or (uname and w["tg"].lower() == "@" + uname)), None)
        if not w:
            return False
        p = self.db.one("SELECT * FROM people WHERE worker_id=?", (w["id"],))
        if p and p["chat_id"] and p["chat_id"] != chat_id:   # boshqa akkauntga ulangan — o'g'irlanmaydi
            self.to_admins(f"⚠️ Hamshiralar ro'yxatida {w['full_name']} uchun kiritilgan Telegram ({w['tg']}) bilan boshqa "
                           f"akkaunt kirdi: {self.tg_name(user)} (ID {chat_id}). Ulanmadi — ro'yxatdagi Telegram ID ni tekshiring.")
            return False
        if not p:
            from db import new_token
            self.db.run("INSERT INTO people(name, worker_id, token) VALUES(?,?,?)", (w["full_name"], w["id"], new_token()))
            p = self.db.one("SELECT * FROM people WHERE worker_id=?", (w["id"],))
        tgusers.bind_chat(self.db, p["id"], chat_id, self.tg_name(user))
        roles = [r for r, f in (("sklad hisoboti", p["is_taker"]), ("sklad tekshiruvi", p["is_checker"]),
                                ("tasdiq va buyurtmalar", p["is_admin"]), ("kunlik davomat", p["is_attendance"])) if f]
        self.send(chat_id, f"{w['full_name']}, siz {self.clinic} botiga ulandingiz.\n"
                  f"Vazifangiz: {', '.join(roles) or 'hali belgilanmagan (administrator belgilaydi)'}.")
        self.to_admins(f"✅ Botga ulandi: {w['full_name']} ({self.tg_name(user)})")
        return True

    SKLAD_BTN = "📦 Sklad so'rovi"
    TAKER_KB = {"keyboard": [[{"text": SKLAD_BTN}]], "resize_keyboard": True, "is_persistent": True}

    def taker_button(self, chat_id, on: bool) -> None:
        """Sklad so'rovini oladigan xodimga botda doimiy «📦 Sklad so'rovi» tugmasi (olinsa — tugma yo'qoladi)."""
        p = self.person(chat_id)
        if p:
            self.db.set_meta(f"sklad_tugma_{p['id']}", "1" if on else "")
        if on:
            self.send(chat_id, "📦 Sizga sklad so'rovi ulandi. Skladdan nima olsangiz, pastdagi «📦 Sklad so'rovi» "
                               "tugmasini bosing (har kuni belgilangan soatda ham so'raladi).", self.TAKER_KB)
        else:
            self.send(chat_id, "Sklad so'rovi sizdan olindi.", {"remove_keyboard": True})

    def start_manual_report(self, chat_id):
        p = self.person(chat_id)
        if not p or not p["is_taker"]:
            self.send(chat_id, "Bu buyruq faqat sklad hisobotini beradigan xodimlar uchun.")
            return
        rid = self.db.run("INSERT INTO reports(person_id, day, status, created_at) VALUES(?,?,?,?)",
                          (p["id"], today(), "kiritilmoqda", now()))
        self.ask_list(chat_id, rid)

    ASK_LIST = ("Ro'yxatni raqamlab, har birini yangi qatordan yozing. Masalan:\n"
                "1. Mikroimplant 2 ta\n2. ICC 4 ta\n3. Kompozit A2 1 ta")

    def ask_list(self, chat_id, rid):
        self.db.set_state(chat_id, {"step": "list", "report": rid})
        self.send(chat_id, self.ASK_LIST, self.mini_kb())

    @staticmethod
    def mini_kb(extra=None) -> dict:
        """«📦 Skladdan tanlash (rasmli)» — bot ichida ochiladigan sahifa (Mini App)."""
        import sklad_mini
        rows = [[{"text": "📦 Skladdan tanlash (rasmli)", "web_app": {"url": sklad_mini.sayt_url() + "/mini/sklad"}}]]
        if extra:
            rows += [[{"text": t, "callback_data": d} for t, d in row] for row in extra]
        return {"inline_keyboard": rows}

    def after_picked(self, p, rid, ids):
        """Mini App'dan yuborilgan ro'yxat: xodimga rahmat, tekshiruvchi/adminga — matnli hisobot bilan bir xil yo'l."""
        rep = self.db.one("SELECT r.*, pe.name FROM reports r JOIN people pe ON pe.id=r.person_id WHERE r.id=?", (rid,))
        if p["chat_id"] and self.db.state(p["chat_id"]).get("report") == rid:
            self.db.set_state(p["chat_id"], None)
        if p["chat_id"]:
            self.send(p["chat_id"], f"Rahmat, sog' bo'ling! 🙏 Yuborildi ({len(ids)} ta):\n{self.report_lines(rid)}")
        day = datetime.fromisoformat(rep["day"])
        if sklad_tanish.enabled(self.db):
            checkers = self.sk_checkers()
            if not checkers:
                self.last_error = "Tekshiruvchi ham, super admin ham botga ulanmagan — sklad ro'yxati hech kimga bormadi"
            for c in checkers:
                self.send(c["chat_id"], f"📦 Tekshiring: {rep['name']} {day:%d.%m.%Y} kuni skladdan oldi ({len(ids)} qator, "
                                        "rasmli ro'yxatdan tanlangan). Har qatorni belgilang, keyin Cliniccards'da spisat qiling.")
                for lid in ids:
                    self.send_line(c["chat_id"], lid)
            return
        if not self.admins():
            self.last_error = "Super admin botga ulanmagan — sklad hisoboti hech kimga bormadi"
        self.to_admins(f"📦 {rep['name']} {day:%d.%m.%Y} kuni skladdan oldi (rasmli ro'yxatdan):\n{self.report_lines(rid)}")

    # ------------------------------------------------------------------ tugmalar
    def on_button(self, chat_id, data: str):
        parts = data.split(":")
        kind = parts[0]
        p = self.person(chat_id)
        try:
            if kind == "bm" and p:                      # xodim: kunlik xulosa → ko'rgan bemorlari
                import ichki
                import kunlik_xulosa
                conn = ichki.mirror()
                try:
                    self.send(chat_id, kunlik_xulosa.patients_text(self.db, int(parts[1]), chat_id, conn))
                finally:
                    if conn is not None:
                        conn.close()
            elif kind == "r" and p:                       # xodim: Ha / Yo'q
                self.on_report_answer(chat_id, p, parts[1], int(parts[2]))
            elif kind == "fwd" and p and p["is_super"]:    # admin: tekshiruvchiga yuborish
                self.forward_to_checkers(chat_id, p, int(parts[1]))
            elif kind == "chk" and p and p["is_checker"]:  # tekshiruvchi: tekshirdim
                self.on_check(chat_id, p, parts[1], int(parts[2]))
            elif kind == "cc" and p and p["is_super"]:     # admin: Cliniccards'dan chiqarildi
                self.db.run("UPDATE reports SET status='cc_chiqarildi', cc_done_at=? WHERE id=?", (now(), int(parts[1])))
                self.send(chat_id, "Belgilandi: Cliniccards'dan chiqarildi.")
            elif kind == "ord" and p and p["is_super"]:    # admin: buyurtma
                self.on_order_decision(chat_id, parts[1], int(parts[2]))
            elif kind == "sup":                           # sotuvchi: qabul qildim
                self.on_supplier_ack(chat_id, int(parts[1]))
            elif kind == "att" and p and (p["is_attendance"] or p["is_super"]):  # davomat
                self.on_attendance(chat_id, p, parts[1:])
            elif kind == "sk" and p and (p["is_checker"] or p["is_super"]):   # tekshiruvchi: sklad qatori
                self.on_sklad_button(chat_id, p, parts)
            elif kind == "nm" and self.db.state(chat_id).get("step") == "ism":   # yangi odam o'zini tanladi
                self.on_pick_name(chat_id, parts[1], parts[2])
        except Exception as e:
            self.last_error = f"{e}"
            traceback.print_exc()
            self.send(chat_id, "Xatolik yuz berdi, qaytadan urinib ko'ring yoki /bekor deb yozing.")

    def on_pick_name(self, chat_id, kind, ident) -> None:
        if kind == "w":
            w = self.db.one("SELECT full_name FROM workers WHERE id=?", (int(ident),))
            if w:
                self.save_own_name(chat_id, w["full_name"], "tanlagan")
                return
        elif kind == "s":
            import ichki
            st = next((s for s in ichki.staff_list() if s["id"] == ident), None)
            if st:
                self.save_own_name(chat_id, st["full_name"], "tanlagan", staff=st["id"])
                return
        self.send(chat_id, "Ro'yxatdan topilmadi — ism-familiyangizni yozib yuboring.")

    def on_report_answer(self, chat_id, p, answer, rid):
        rep = self.db.one("SELECT * FROM reports WHERE id=? AND person_id=?", (rid, p["id"]))
        if not rep or rep["status"] not in ("soraldi", "kiritilmoqda"):
            self.send(chat_id, "Bu so'rovga javob allaqachon berilgan.")
            return
        if answer == "no":
            self.db.run("UPDATE reports SET status='olinmadi' WHERE id=?", (rid,))
            if self.db.state(chat_id).get("report") == rid:
                self.db.set_state(chat_id, None)
            self.send(chat_id, "Rahmat, yozib qo'ydim: bugun skladdan hech narsa olinmadi.")
        else:
            self.db.run("UPDATE reports SET status='kiritilmoqda' WHERE id=?", (rid,))
            self.ask_list(chat_id, rid)

    # ------------------------------------------------------------------ matn
    def on_text(self, chat_id, text):
        st = self.db.state(chat_id)
        step = st.get("step")
        if step == "list":
            self.save_list(chat_id, st["report"], text)
        elif step in ("sk_fix", "sk_qty") and self.person(chat_id):
            self.on_sklad_text(chat_id, self.person(chat_id), st, text)
        else:
            p = self.person(chat_id)
            tur, summa = (self._log[2], self._log[3]) if self._log else ("boshqa", None)
            if p and tur == "tushum":
                self.send(chat_id, "Rahmat, yozib oldim ✅" + (f" Tushum: {pul(summa)} so'm." if summa else ""))
                return
            if p and tur in ("qabul", "material"):
                self.send(chat_id, "Rahmat, yozib oldim ✅"
                          + ("\nSkladdan olgan bo'lsangiz, ro'yxat uchun /oldim deb yozing." if tur == "material" and p["is_taker"] else ""))
                return
            hint = "\nSkladdan narsa olgan bo'lsangiz, /oldim deb yozing." if p and p["is_taker"] else ""
            self.send(chat_id, "Hozir javob kutilayotgan savol yo'q." + hint)

    @staticmethod
    def parse_num(text):
        try:
            return float(text.replace(",", ".").split()[0])
        except (ValueError, IndexError):
            return None

    def report_lines(self, rid) -> str:
        rows = self.db.q("""SELECT l.*, p.name AS pname, p.unit FROM report_lines l
                            LEFT JOIN products p ON p.id = l.product_id WHERE l.report_id=? ORDER BY l.id""", (rid,))
        if rows:
            return "\n".join(f"• {r['name']} — {fq(r['qty'])} {r['unit'] or 'ta'}" for r in rows)
        rep = self.db.one("SELECT text FROM reports WHERE id=?", (rid,))
        return (rep["text"] if rep else "") or "—"

    # ------------------------------------------------------------------ hisobot → admin → tekshiruvchi
    def save_list(self, chat_id, rid, text):
        rep = self.db.one("SELECT r.*, pe.name FROM reports r JOIN people pe ON pe.id=r.person_id WHERE r.id=?", (rid,))
        if not rep or rep["status"] != "kiritilmoqda":
            self.db.set_state(chat_id, None)
            self.send(chat_id, "Bu hisobot allaqachon yuborilgan. Yana olgan bo'lsangiz, /oldim deb yozing.")
            return
        if sklad_tanish.enabled(self.db):
            self.save_list_guess(chat_id, rep, rid, text)
            return
        lines = stock.parse_taken(text)
        if not lines:
            self.send(chat_id, "Tushunmadim. " + self.ASK_LIST)
            return
        with self.db.tx():
            for raw, name, qty in lines:
                self.db.conn.execute("INSERT INTO report_lines(report_id, raw, name, qty, product_id) VALUES(?,?,?,?,?)",
                                     (rid, raw, name, qty, stock.match_product(self.db, name)))
            self.db.conn.execute("UPDATE reports SET status='adminda', text=? WHERE id=?", (text.strip(), rid))
        self.db.set_state(chat_id, None)
        self.send(chat_id, "Rahmat, sog' bo'ling! 🙏")
        day = datetime.fromisoformat(rep["day"])
        msg = f"📦 {rep['name']} {day:%d.%m.%Y} kuni skladdan oldi:\n{self.report_lines(rid)}"
        if not self.admins():
            self.last_error = "Super admin botga ulanmagan — sklad hisoboti hech kimga bormadi"
        self.to_admins(msg)

    # ------------------------------------------------------------------ sklad: taxmin → tekshiruvchi
    def sk_checkers(self):
        """Tekshiruvchilar; hech kim belgilanmagan bo'lsa — super admin."""
        return self.checkers() or self.supers()

    def save_list_guess(self, chat_id, rep, rid, text):
        ids = sklad_tanish.process_report(self.db, rid, text, sklad_tanish.claude_picker())
        if not ids:
            self.send(chat_id, "Tushunmadim. " + self.ASK_LIST)
            return
        self.db.set_state(chat_id, None)
        self.send(chat_id, "Rahmat, sog' bo'ling! 🙏")
        day = datetime.fromisoformat(rep["day"])
        checkers = self.sk_checkers()
        if not checkers:
            self.last_error = "Tekshiruvchi ham, super admin ham botga ulanmagan — sklad ro'yxati hech kimga bormadi"
        for c in checkers:
            self.send(c["chat_id"], f"📦 Tekshiring: {rep['name']} {day:%d.%m.%Y} kuni skladdan oldi ({len(ids)} qator). "
                                    "Har qatorni belgilang, keyin Cliniccards'da spisat qiling.")
            for lid in ids:
                self.send_line(c["chat_id"], lid)
        if self.checkers():   # super admin o'z nusxasini oladi (tugmasiz)
            for a in self.supers():
                if all(a["chat_id"] != c["chat_id"] for c in checkers):
                    self.send(a["chat_id"], f"📦 {rep['name']} {day:%d.%m.%Y} kuni skladdan oldi:\n"
                              + "\n".join("• " + sklad_tanish.line_text(self.db, sklad_tanish.line(self.db, i)) for i in ids))

    def send_line(self, chat_id, lid):
        x = sklad_tanish.line(self.db, lid)
        if not x:
            return
        rows = [[("✅ To'g'ri", f"sk:ok:{lid}"), ("✏️ Xato", f"sk:fix:{lid}"), ("🚫 Olinmagan", f"sk:no:{lid}")]]
        if not x["product_id"]:
            rows = [[("✏️ Mahsulotni tanlash", f"sk:fix:{lid}"), ("🚫 Olinmagan", f"sk:no:{lid}")]]
        self.send(chat_id, sklad_tanish.line_text(self.db, x), kb(*rows))

    def on_sklad_button(self, chat_id, p, parts):
        act, lid = parts[1], int(parts[2])
        x = sklad_tanish.line(self.db, lid)
        if not x:
            self.send(chat_id, "Bu qator topilmadi.")
            return
        if act in ("ok", "no", "fix") and x["holat"] not in ("kutilmoqda", None) and act != "fix":
            self.send(chat_id, f"Bu qator allaqachon belgilangan: {sklad_tanish.HOLAT_UZ.get(x['holat'], x['holat'])}.")
            return
        if act == "ok":
            if not x["product_id"]:
                return self.ask_fix(chat_id, lid)
            sklad_tanish.decide(self.db, lid, "togri", p)
            self.send(chat_id, f"✅ Tasdiqlandi: {x['pname']}, {fq(x['qty'])} {x['unit'] or 'ta'}. Cliniccards'da spisat qiling.")
        elif act == "no":
            sklad_tanish.decide(self.db, lid, "olinmagan", p)
            self.send(chat_id, f"🚫 Belgilandi: olinmagan («{x['raw']}»).")
        elif act == "fix":
            self.ask_fix(chat_id, lid)
        elif act == "p":                        # mahsulot tanlandi → soni
            pid = parts[3]
            self.db.set_state(chat_id, {"step": "sk_qty", "line": lid, "pid": pid})
            pr = self.db.one("SELECT name, unit FROM products WHERE id=?", (pid,))
            nums = [1, 2, 3, 4, 5, 10]
            self.send(chat_id, f"{pr['name'] if pr else pid}: nechta ({pr['unit'] if pr else ''})? Tugmani bosing yoki sonini yozing.",
                      kb([(str(n), f"sk:q:{lid}:{n}") for n in nums[:3]], [(str(n), f"sk:q:{lid}:{n}") for n in nums[3:]],
                         [(f"Yozilgani: {fq(x['qty'])}", f"sk:q:{lid}:{fq(x['qty'])}")]))
        elif act == "q":
            st = self.db.state(chat_id)
            if st.get("step") != "sk_qty" or st.get("line") != lid:
                self.send(chat_id, "Avval mahsulotni tanlang.")
                return
            self.finish_fix(chat_id, p, lid, st["pid"], float(parts[3]))

    def ask_fix(self, chat_id, lid):
        x = sklad_tanish.line(self.db, lid)
        kat = sklad_tanish.katalog(self.db)
        top = [pp for _, pp in kat.score(x["name"])[:6]]
        self.db.set_state(chat_id, {"step": "sk_fix", "line": lid})
        rows = [[(f"{pp['name']} ({pp.get('unit') or ''})"[:60], f"sk:p:{lid}:{pp['id']}")] for pp in top]
        self.send(chat_id, f"«{x['raw']}» — to'g'ri mahsulotni tanlang yoki nomini yozib yuboring (masalan: orthosolo):",
                  kb(*rows) if rows else None)

    def on_sklad_text(self, chat_id, p, st, text):
        lid = st["line"]
        if st["step"] == "sk_qty":
            n = self.parse_num(text)
            if n is None or n <= 0:
                self.send(chat_id, "Sonini yozing, masalan: 2")
                return
            self.finish_fix(chat_id, p, lid, st["pid"], n)
            return
        kat = sklad_tanish.katalog(self.db)
        top = [pp for _, pp in kat.score(text)[:8]] or stock.search(self.db, text, 8)
        if not top:
            self.send(chat_id, "Topilmadi. Boshqacha yozib ko'ring yoki /bekor.")
            return
        self.send(chat_id, "Qaysi biri?", kb(*[[(f"{pp['name']} ({pp['unit'] or ''})"[:60], f"sk:p:{lid}:{pp['id']}")] for pp in top]))

    def finish_fix(self, chat_id, p, lid, pid, qty):
        sklad_tanish.decide(self.db, lid, "tuzatildi", p, pid, qty)
        self.db.set_state(chat_id, None)
        x = sklad_tanish.line(self.db, lid)
        self.send(chat_id, f"✏️ Saqlandi: {x['pname']}, {fq(qty)} {x['unit'] or 'ta'}. Keyingi safar «{x['name']}» o'zi taniladi. "
                           "Cliniccards'da spisat qiling.")

    # ------------------------------------------------------------------ spisaniye nazorati
    def sklad_compare(self):
        import ichki
        conn = ichki.mirror()
        try:
            res = sklad_tanish.compare(self.db, conn)
        finally:
            if conn:
                conn.close()
        for x in res["done_now"]:   # spisat bo'lganlarga bir marta «spisat qilindi»
            msg = f"✅ Spisat qilindi: {x['pname']}, {fq(x['qty'])} {x['unit'] or ''} ({x['person']}, {datetime.fromisoformat(x['day']):%d.%m.%Y})."
            for c in self._sk_targets():
                self.send(c["chat_id"], msg)
        return res

    def sklad_after_sync(self) -> int:
        """Har soatlik sinxronizatsiyadan keyin: tasdiqlangan ro'yxat ↔ Cliniccards spisaniyesi."""
        if not sklad_tanish.enabled(self.db):
            return 0
        return len(self.sklad_compare()["done_now"])

    def _sk_targets(self):
        seen, out = set(), []
        for c in self.checkers() + self.supers():
            if c["chat_id"] not in seen:
                seen.add(c["chat_id"])
                out.append(c)
        return out

    def remind_spisat(self, reverse: bool = False) -> int:
        """Kuniga 2 marta: spisat qilinmagan yoki soni farq qilganlar; 24 soatdan oshganlar — super adminga alohida."""
        if not sklad_tanish.enabled(self.db):
            return 0
        res = self.sklad_compare()
        if res["missing"]:
            text = sklad_tanish.missing_text(res["missing"])
            for c in self._sk_targets():
                self.send(c["chat_id"], text)
        late = [x for x in res["missing"] if not x["ogoh24"] and sklad_tanish._age_h(x) >= 24]
        if late:
            self.to_supers("🚨 24 soatdan oshdi, hali spisat qilinmagan:\n" + "\n".join(
                f"• {x['pname']}: {fq(x['farq'])} {x['unit'] or ''} ({x['person']}, {datetime.fromisoformat(x['day']):%d.%m.%Y})"
                for x in late[:40]))
            self.db.conn.executemany("UPDATE report_lines SET ogoh24=? WHERE id=?", [(now(), x["id"]) for x in late])
            self.db.conn.commit()
        if reverse:
            text = sklad_tanish.reverse_text(res["extra"], sklad_tanish.overdraw(self.db))
            if text:
                for c in self._sk_targets():
                    self.send(c["chat_id"], text)
        return len(res["missing"])

    def sklad_week(self) -> None:
        from datetime import timedelta
        end = datetime.now(TZ).date() - timedelta(days=1)
        start = end - timedelta(days=6)
        st = sklad_tanish.week_stats(self.db, start.isoformat(), end.isoformat())
        self.to_supers(sklad_tanish.week_text(st, start.isoformat(), end.isoformat()))

    def forward_to_checkers(self, chat_id, admin, rid):
        rep = self.db.one("SELECT r.*, pe.name FROM reports r JOIN people pe ON pe.id=r.person_id WHERE r.id=?", (rid,))
        if not rep or rep["status"] != "adminda":
            self.send(chat_id, "Bu hisobot allaqachon tekshiruvchiga yuborilgan.")
            return
        checkers = self.checkers()
        if not checkers:
            self.send(chat_id, "Tekshiruvchi botga ulanmagan. Saytda «Telegram bot → Xodimlar»dan tekshiruvchini ulang.")
            return
        day = datetime.fromisoformat(rep["day"])
        text = (f"🔍 Tekshiring: {rep['name']} {day:%d.%m.%Y} kuni skladdan oldi:\n{self.report_lines(rid)}\n\n"
                f"Yuborgan: {admin['name']}")
        for c in checkers:
            self.send(c["chat_id"], text, kb([("Tekshirdim ✓", f"chk:ok:{rid}")]))
        self.db.run("UPDATE reports SET status='tekshiruvda' WHERE id=?", (rid,))
        self.send(chat_id, f"Tekshiruvchiga yuborildi: {', '.join(c['name'] for c in checkers)}.")

    def on_check(self, chat_id, p, answer, rid):
        rep = self.db.one("SELECT r.*, pe.name FROM reports r JOIN people pe ON pe.id=r.person_id WHERE r.id=?", (rid,))
        if not rep or rep["status"] != "tekshiruvda":
            self.send(chat_id, "Bu hisobot allaqachon tekshirilgan.")
            return
        self.db.run("UPDATE reports SET status='tekshirildi', checked_by=?, checked_at=? WHERE id=?", (p["id"], now(), rid))
        self.send(chat_id, "Rahmat! Belgilandi: tekshirildi.")
        day = datetime.fromisoformat(rep["day"])
        for a in self.admins():
            if a["chat_id"] != chat_id:
                self.send(a["chat_id"], f"✅ {p['name']} tekshirdi: {rep['name']} {day:%d.%m.%Y} kuni olgan narsalar.")

    def on_photo(self, chat_id, msg):
        """Bosh admin yuborgan rasm «bulutcha»ga tushadi; saytda mahsulotga biriktiriladi."""
        p = self.person(chat_id)
        if not p or not (p["is_owner"] or p["is_super"]):
            self.send(chat_id, "Rasm qabul qilinmadi: rasmni faqat super admin yubora oladi.")
            return
        if msg.get("photo"):
            file_id, mime = msg["photo"][-1]["file_id"], "image/jpeg"   # eng katta o'lcham
        else:
            file_id, mime = msg["document"]["file_id"], msg["document"]["mime_type"]
        if mime not in ("image/jpeg", "image/png", "image/webp", "image/gif"):
            self.send(chat_id, "Bu rasm turi qo'llanmaydi (JPG yoki PNG yuboring).")
            return
        data = self.api.download(file_id)
        if len(data) > 5_000_000:
            self.send(chat_id, "Rasm juda katta (5 MB dan ko'p).")
            return
        self.db.run("INSERT INTO photo_inbox(mime, data, caption, created_at) VALUES(?,?,?,?)",
                    (mime, data, (msg.get("caption") or "").strip(), now()))
        n = self.db.one("SELECT COUNT(*) AS n FROM photo_inbox")["n"]
        self.send(chat_id, f"☁️ Rasm bulutchaga tushdi (jami {n} ta). Saytda Sklad → Bulutcha'dan mahsulotga biriktiring.")

    def remind_unwritten(self) -> int:
        """Adminlarga: xodimlar olgan, lekin Cliniccards'da spisat qilinmagan mahsulotlar."""
        rows = stock.unwritten(self.db)
        if not rows:
            return 0
        lines = "\n".join(f"• {r['name']} — {fq(r['missing'])} {r['unit'] or 'ta'} ({r['who']})" for r in rows[:30])
        self.to_admins("⚠️ Cliniccards'da spisat qilinmagan (Склад → Списание):\n" + lines)
        return len(rows)

    # ------------------------------------------------------------------ buyurtmalar
    def propose_orders(self) -> int:
        n = 0
        for p in stock.needs_order(self.db):
            qty = stock.suggested_qty(p)
            sup = self.db.one("SELECT * FROM suppliers WHERE id=?", (p["supplier_id"],)) if p["supplier_id"] else None
            oid = self.db.run("INSERT INTO orders(product_id, supplier_id, qty, price, status, created_at) VALUES(?,?,?,?,?,?)",
                              (p["id"], sup["id"] if sup else None, qty, p["last_price"], "taklif", now()))
            total = qty * p["last_price"]
            text = (f"📉 Kam qoldi, olish kerak: {p['name']}\nSkladda: {fq(p['qty'])} {p['unit']} (chegara {fq(p['min_qty'])}).\n"
                    f"Taklif: {fq(qty)} {p['unit']}" + (f" × {pul(p['last_price'])} = ~{pul(total)} so'm" if p["last_price"] else "")
                    + (f"\nSotuvchi: {sup['name']}" if sup else ""))
            if sup and sup["chat_id"]:
                self.to_admins(text, kb([("Sotuvchiga yuborish", f"ord:send:{oid}"), ("Kerak emas", f"ord:cancel:{oid}")]))
            else:
                self.to_admins(text, kb([("Kerak emas", f"ord:cancel:{oid}")]))
            n += 1
        return n

    def order_text(self, o) -> str:
        p = self.db.one("SELECT * FROM products WHERE id=?", (o["product_id"],))
        return f"{p['name']} — {fq(o['qty'])} {p['unit']}"

    def on_order_decision(self, chat_id, action, oid):
        o = self.db.one("SELECT * FROM orders WHERE id=?", (oid,))
        if not o or o["status"] != "taklif":
            self.send(chat_id, "Bu buyurtma bo'yicha qaror allaqachon qabul qilingan.")
            return
        if action == "cancel":
            self.db.run("UPDATE orders SET status='bekor', answered_at=? WHERE id=?", (now(), oid))
            self.send(chat_id, "Buyurtma bekor qilindi.")
            return
        sup = self.db.one("SELECT * FROM suppliers WHERE id=?", (o["supplier_id"],)) if o["supplier_id"] else None
        if not sup or not sup["chat_id"]:
            self.send(chat_id, "Sotuvchi botga ulanmagan, buyurtma yuborilmadi.")
            return
        sent = self.send(sup["chat_id"], f"Assalomu alaykum! {self.clinic} klinikasidan buyurtma:\n{self.order_text(o)}\n\n"
                                         "Iltimos, qabul qilganingizni tasdiqlang.", kb([("Qabul qildim", f"sup:{oid}")]))
        if sent is None:
            self.send(chat_id, f"Sotuvchiga yuborib bo'lmadi: {self.last_error}")
            return
        self.db.run("UPDATE orders SET status='yuborildi', sent_at=? WHERE id=?", (now(), oid))
        self.send(chat_id, f"Buyurtma {sup['name']}ga yuborildi: {self.order_text(o)}")

    def on_supplier_ack(self, chat_id, oid):
        o = self.db.one("""SELECT o.*, s.name AS sname FROM orders o JOIN suppliers s ON s.id=o.supplier_id
                           WHERE o.id=? AND s.chat_id=?""", (oid, chat_id))
        if not o or o["status"] != "yuborildi":
            return
        self.db.run("UPDATE orders SET status='qabul', answered_at=? WHERE id=?", (now(), oid))
        self.send(chat_id, "Rahmat! Buyurtmangiz qayd etildi.")
        self.to_admins(f"{o['sname']} buyurtmani qabul qildi: {self.order_text(o)}")

    # ------------------------------------------------------------------ fon jarayonlari
    def poll_forever(self, stop: threading.Event):
        offset = int(self.db.meta("tg_offset", "0") or 0)
        while not stop.is_set():
            try:
                updates = self.api.call("getUpdates", offset=offset, timeout=25,
                                        allowed_updates=["message", "callback_query", "my_chat_member"])
                self.last_error = "" if self.last_error.startswith("Telegram getUpdates") else self.last_error
                for u in updates:
                    offset = u["update_id"] + 1
                    self.db.set_meta("tg_offset", str(offset))
                    try:
                        self.handle(u)
                    except Exception:
                        traceback.print_exc()
            except Exception as e:
                self.last_error = str(e)
                stop.wait(10)

    def schedule_forever(self, stop: threading.Event, at: str, attendance_at: str = "20:00"):
        """Har kuni `at` da sklad so'rovi, `attendance_at` da davomat so'rovi (klinika vaqti, HH:MM)."""
        while not stop.is_set():
            t = datetime.now(TZ)
            # davomat endi faqat barmoq izi qurilmasidan — bot davomat so'ramaydi; xodimga yagona savol: sklad
            jobs = (("last_ask_day", self.db.meta("sklad_vaqti") or at, self.ask_takers),)
            if sklad_tanish.enabled(self.db):
                times = sklad_tanish.eslatma_vaqtlari(self.db)
                jobs = jobs + tuple((f"last_spis_{w}", w, (lambda first=(i == 0): self.remind_spisat(reverse=first)))
                                    for i, w in enumerate(times))
                if t.weekday() == 0:
                    jobs = jobs + (("last_sklad_week", "09:00", self.sklad_week),)
            if self.db.meta("davomat_guruh"):
                jobs = jobs + (("last_barmoq_day", self.db.meta("davomat_hisobot_vaqti") or "19:00",
                                lambda: self.to_group(barmoq.day_report(self.db, t.strftime("%Y-%m-%d")))),)
            for key, when, fn in jobs:
                try:
                    if t.strftime("%H:%M") >= when and self.db.meta(key) != t.strftime("%Y-%m-%d"):
                        self.db.set_meta(key, t.strftime("%Y-%m-%d"))
                        fn()
                except Exception as e:
                    self.last_error = str(e)
            stop.wait(30)


def start_background(db: DB, token: str, clinic: str, at: str, attendance_at: str = "20:00") -> Bot:
    bot = Bot(db, TelegramAPI(token), clinic)
    bot.identify()
    stop = threading.Event()
    threading.Thread(target=bot.poll_forever, args=(stop,), daemon=True).start()
    threading.Thread(target=bot.schedule_forever, args=(stop, at, attendance_at), daemon=True).start()
    bot._stop = stop
    return bot
