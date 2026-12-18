"""Telegram akkauntlar: har biri o'z ismi bilan.

Avval xabar yozgan odamning ismi `people.chat_id` bo'yicha olinardi. Bitta chat bir nechta `people` qatoriga
ulanib qolishi mumkin edi (bir telefondan ikki havola ochilsa yoki hamshiralar ro'yxatida Telegram ID noto'g'ri
kiritilsa) va havolalar qayta ishlatilardi (boshqa odamga yuborilgan havola uni o'sha xodim nomiga o'tkazardi).
Natijada xabar boshqa odam nomi bilan («Aziza») saqlanardi.

Endi: bitta Telegram akkaunt — bitta xodim; boshqa akkauntga ulangan havola qayta ishlamaydi; ism xabar
o'qilayotgan paytda shu yerdagi bog'lanishdan olinadi (admin tuzatsa, eski xabarlar ham to'g'ri ko'rinadi).
"""
from __future__ import annotations

from db import DB, now

MANBA_UZ = {"admin": "admin kiritgan", "ozi": "o'zi yozgan", "tanlagan": "o'zi ro'yxatdan tanlagan", "": ""}


def touch(db: DB, user: dict, chat_id=None) -> int:
    """Telegram akkauntni ro'yxatga qo'shadi / profil ismini yangilaydi."""
    tg_id = int(user.get("id") or chat_id)
    tg_ism = " ".join(x for x in (user.get("first_name"), user.get("last_name")) if x)
    username = user.get("username") or ""
    t = now()
    db.run("""INSERT INTO tg_users(tg_id, tg_ism, username, birinchi, oxirgi) VALUES(?,?,?,?,?)
              ON CONFLICT(tg_id) DO UPDATE SET
                tg_ism = CASE WHEN excluded.tg_ism <> '' THEN excluded.tg_ism ELSE tg_users.tg_ism END,
                username = CASE WHEN excluded.username <> '' THEN excluded.username ELSE tg_users.username END,
                oxirgi = excluded.oxirgi""", (tg_id, tg_ism, username, t, t))
    return tg_id


def person_of(db: DB, tg_id):
    """Shu akkauntga ulangan dastur xodimi (oxirgi ulangani)."""
    return db.one("SELECT * FROM people WHERE chat_id=? ORDER BY linked_at IS NULL, linked_at DESC, id DESC", (tg_id,))


def identity(db: DB, tg_id) -> dict:
    """Akkaunt kim: ism (ustuvorlik: admin kiritgan ism → Cliniccards xodimi → dastur xodimi → sotuvchi →
    o'zi aytgan ism → Telegram profili) va bog'lanishlar."""
    u = db.one("SELECT * FROM tg_users WHERE tg_id=?", (tg_id,))
    st = db.one("SELECT * FROM tg_staff WHERE tg_id=?", (tg_id,))
    p = person_of(db, tg_id)
    sup = db.one("SELECT * FROM suppliers WHERE chat_id=?", (tg_id,))
    u_ism = (u["ism"] if u else "") or ""
    manba = (u["ism_manba"] if u else "") or ""
    candidates = [(u_ism if manba == "admin" else "", "admin"),
                  (st["staff_ism"] if st else "", "cliniccards"),
                  (p["name"] if p else "", "dastur"),
                  (((sup["contact"] or sup["name"]) if sup else ""), "sotuvchi"),
                  (u_ism, manba or "ozi"),
                  (((u["tg_ism"] or (f"@{u['username']}" if u["username"] else "")) if u else ""), "telegram")]
    ism, asos = next(((n, a) for n, a in candidates if n), (str(tg_id), "telegram"))
    return {"tg_id": tg_id, "ism": ism, "ism_asosi": asos,
            "ozi_aytgan": u_ism if manba in ("ozi", "tanlagan") else "",
            "tg_ism": u["tg_ism"] if u else "", "username": u["username"] if u else "",
            "person_id": p["id"] if p else None, "person": p["name"] if p else "",
            "worker_id": p["worker_id"] if p else None,
            "supplier": (sup["name"] if sup else ""),
            "staff_id": st["staff_id"] if st else None, "staff_ism": st["staff_ism"] if st else "",
            "staff_avto": bool(st["avto"]) if st else False,
            "birinchi": u["birinchi"] if u else None, "oxirgi": u["oxirgi"] if u else None}


def known(db: DB, tg_id) -> bool:
    """Bot bu odamni taniydimi (ismini so'rash kerak emasmi)."""
    i = identity(db, tg_id)
    return i["ism_asosi"] != "telegram"


def set_name(db: DB, tg_id: int, ism: str, manba: str) -> None:
    ism = " ".join(str(ism or "").split())[:80]
    db.run("INSERT OR IGNORE INTO tg_users(tg_id, birinchi) VALUES(?,?)", (tg_id, now()))
    db.run("UPDATE tg_users SET ism=?, ism_manba=? WHERE tg_id=?", (ism, manba if ism else "", tg_id))


def link_person(db: DB, tg_id: int, person_id) -> None:
    """Admin: akkauntni dastur xodimiga (people) ulaydi — boshqa xodimlardan shu akkaunt olib tashlanadi."""
    with db.lock:
        db.run("UPDATE people SET chat_id=NULL WHERE chat_id=?", (tg_id,))
        if person_id:
            u = db.one("SELECT * FROM tg_users WHERE tg_id=?", (tg_id,))
            tg_name = ((u["tg_ism"] or "") + (f" @{u['username']}" if u and u["username"] else "")).strip() if u else ""
            db.run("UPDATE people SET chat_id=?, tg_name=?, linked_at=? WHERE id=?", (tg_id, tg_name, now(), int(person_id)))


def bind_chat(db: DB, person_id: int, chat_id: int, tg_name: str) -> None:
    """Botda ulanish: shu chat boshqa xodimlarga ulangan bo'lsa, ulardan olib tashlanadi (bitta akkaunt — bitta xodim)."""
    with db.lock:
        db.run("UPDATE people SET chat_id=NULL WHERE chat_id=? AND id<>?", (chat_id, person_id))
        db.run("UPDATE people SET chat_id=?, tg_name=?, linked_at=? WHERE id=?", (chat_id, tg_name, now(), person_id))


def choices(db: DB, limit: int = 40) -> list[tuple[str, str]]:
    """Yangi odamga tanlash uchun ro'yxat: (callback, ism) — hamshiralar va Cliniccards xodimlari."""
    out, seen = [], set()
    for w in db.q("SELECT id, full_name FROM workers WHERE active=1 ORDER BY full_name"):
        out.append((f"nm:w:{w['id']}", w["full_name"]))
        seen.add(w["full_name"].lower())
    try:
        import ichki
        for s in ichki.staff_list():
            if s["full_name"] and s["full_name"].lower() not in seen:
                out.append((f"nm:s:{s['id']}", s["full_name"]))
    except Exception:
        pass
    return out[:limit]


def conflicts(db: DB) -> list[dict]:
    """Bitta Telegram akkaunt bir nechta xodimga ulangan holatlar (eski xato natijasi)."""
    return [dict(r) for r in db.q("""SELECT chat_id, GROUP_CONCAT(name, ', ') AS xodimlar, COUNT(*) AS n FROM people
                                     WHERE chat_id IS NOT NULL GROUP BY chat_id HAVING n > 1""")]
