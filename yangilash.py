"""Dastur ichidan yangilash (terminalsiz).

1) Claude (MCP) ma'lumoti — Cliniccards'dan shu jarayonning o'zida, fonda yuklanadi (mcp_server.mirror).
2) Dasturning o'zi — GitHub'dan. Veb-dastur root emas, shuning uchun faqat «so'rov» faylini qo'yadi;
   serverdagi root xizmati (bident-yangilash.path → deploy/yangila.sh) uni ko'rib, belgilangan buyruqlarni
   bajaradi: git pull, install.sh, mcp-install.sh. Tugmadan hech qanday buyruq yoki matn uzatilmaydi.
"""
from __future__ import annotations

import os
import sqlite3
import threading
import time
from datetime import datetime
from pathlib import Path

DATA = Path(os.environ.get("YANGILASH_PAPKA", "/var/lib/cliniccards_hisobot"))
REQUEST = DATA / "yangilash.request"
LOG = DATA / "yangilash.log"
UNIT = Path("/etc/systemd/system/bident-yangilash.path")


def mirror_path() -> Path:
    return Path(os.environ.get("MCP_BAZA", "/var/lib/bident_mcp/mirror.db"))


_state = {"running": False, "mode": "", "started": "", "result": "", "error": ""}
_lock = threading.Lock()


def mirror_status() -> dict:
    db = mirror_path()
    out = {"installed": db.parent.exists(), "exists": db.exists(), **_state}
    if db.exists():
        try:
            conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            meta = dict(conn.execute("SELECT key, value FROM meta").fetchall())
            out.update(synced=meta.get("synced_at"), full=meta.get("full_synced_at"), start=meta.get("start"),
                       errors=[x for x in (meta.get("xatolar") or "").splitlines() if x])
            conn.close()
        except sqlite3.Error as e:
            out["error"] = out["error"] or f"Faylni o'qib bo'lmadi: {e}"
    return out


def start_mirror(mode: str) -> str:
    """Fonda yangilashni boshlaydi. Qaytaradi: foydalanuvchiga xabar."""
    from mcp_server import mirror
    token = os.environ.get("CLINICCARDS_TOKEN", "").strip()
    if not token:
        return "Cliniccards tokeni sozlanmagan"
    if not mirror_path().parent.exists():
        return "Claude (MCP) server hali o'rnatilmagan"
    with _lock:
        if _state["running"]:
            return "Yangilash allaqachon ishlab turibdi"
        _state.update(running=True, mode=mode, started=datetime.now().strftime("%H:%M"), result="", error="")

    def work():
        try:
            res = mirror.run(mirror.make_client(token), mirror_path(), mode, wait=False, log=lambda *_: None)
            _state["result"] = (f"{res.get('patients', 0)} bemor, {res.get('visits', 0)} qabul, "
                                f"{res.get('payments', 0)} to'lov, {res.get('spendings', 0)} xarajat"
                                + (f", {res['xatolar']} ta API xatosi" if res.get("xatolar") else ""))
        except mirror.Busy:
            _state["error"] = "Server taymeri hozir yangilayapti — bir necha daqiqadan keyin qarang"
        except Exception as e:  # noqa: BLE001 — sahifada ko'rsatiladi
            _state["error"] = str(e)[:300]
        finally:
            _state["running"] = False
    threading.Thread(target=work, daemon=True).start()
    return "Yangilash boshlandi" + (" (to'liq — 5-15 daqiqa)" if mode == "toliq" else " (1-4 daqiqa)")


def app_status() -> dict:
    log = LOG.read_text(encoding="utf-8", errors="replace").splitlines() if LOG.exists() else []
    last = next((x for x in reversed(log) if x.startswith("=== ")), "")
    now_t = time.time()
    # so'rov fayli faqat 5 daqiqa «kutilmoqda» hisoblanadi (xizmat olmasa — osilib qolgan, aylanmasin)
    pending = REQUEST.exists() and now_t - REQUEST.stat().st_mtime < 300
    started = bool(last) and "BOSHLANDI" in last and LOG.exists() and now_t - LOG.stat().st_mtime < 1800
    running = pending or started
    return {"installed": UNIT.exists(), "pending": REQUEST.exists(), "running": running,
            "ok": "MUVAFFAQIYATLI" in last, "failed": "XATO" in last, "last": last.strip("= "), "log": log[-25:]}


def request_app_update() -> str:
    st = app_status()
    if not st["installed"]:
        return "Avtomatik yangilash hali o'rnatilmagan (bir marta terminaldan: bash deploy/install.sh)"
    if st["running"]:
        return "Dastur yangilanmoqda — kuting"
    REQUEST.write_text(datetime.now().isoformat(timespec="seconds"), encoding="utf-8")
    return "So'rov yuborildi: 1-2 daqiqada yangilanish boshlanadi, keyin sahifa qayta ochiladi"


# --- yangi versiya bormi (yuqoridagi ↻ tugmasidagi belgi) -----------------------------------------
_new_cache: dict = {"t": 0.0, "v": None}


def update_available(ttl: int = 900) -> bool | None:
    """GitHub'dagi shu tarmoqning oxirgi commit'i o'rnatilgan versiyadan farq qilsa — True. Bilib bo'lmasa — None.
    install.sh yozgan VERSION fayli: sha, tarmoq, owner/repo. Natija 15 daqiqa saqlanadi; tarmoq xatosi — None."""
    if time.time() - _new_cache["t"] >= ttl:      # fonda tekshiradi — sahifa kutib qolmaydi
        _new_cache["t"] = time.time()
        threading.Thread(target=_check_new, daemon=True).start()
    return _new_cache["v"]


def _check_new() -> None:
    v = None
    try:
        f = Path(__file__).with_name("VERSION")
        sha, branch, repo = (f.read_text(encoding="utf-8").splitlines() + ["", "", ""])[:3]
        if sha and branch and repo and "/" in repo:
            import httpx
            from urllib.parse import quote
            r = httpx.get(f"https://api.github.com/repos/{repo}/commits/{quote(branch, safe='')}", timeout=6,
                          headers={"Accept": "application/vnd.github.sha", "User-Agent": "bident-art"})
            if r.status_code == 200:
                v = r.text.strip() != sha.strip()
    except Exception:
        v = None
    _new_cache["v"] = v


def badge() -> str:
    """Yuqoridagi ↻ tugmasi uchun: running | failed | new | ''."""
    st = app_status()
    if st["running"]:
        return "running"
    if update_available():
        return "new"
    return "failed" if st["failed"] else ""
