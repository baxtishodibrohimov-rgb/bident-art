"""Bident davomat agenti — klinika kompyuterida ishlaydi.

ZKTeco barmoq izi qurilmasidan (UI60 va boshqalar, ZK protokoli, 4370-port, avval TCP, bo'lmasa UDP)
foydalanuvchilar va davomat yozuvlarini oladi va Bident art serveriga yuboradi.
- Qurilmadagi hech narsani o'chirmaydi va o'zgartirmaydi (faqat o'qiydi).
- Yuborilmagan yozuvlar navbat.json da turadi: internet bo'lmasa keyin yuboriladi.
- Oxirgi yuborilgan vaqt holat.json da: bir yozuv ikki marta yuborilmaydi (server ham takrorni qabul qilmaydi).
Ishga tushirish:
    BidentDavomat.exe            — doimiy ish (Windows Task Scheduler orqali, oynasiz)
    BidentDavomat.exe --sinov    — bir marta: qurilmaga ulanish va serverga yuborishni tekshiradi
"""
from __future__ import annotations

import configparser
import json
import logging
import logging.handlers
import os
import socket
import ssl
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta

VERSION = "1.0"
BASE = os.path.dirname(sys.executable if getattr(sys, "frozen", False) else os.path.abspath(__file__))
CHUNK = 2000
OVERLAP_DAYS = 3        # qurilma soati orqaga ketsa ham yozuv yo'qolmasin: oxirgi 3 kun qayta yuboriladi (server takrorni tashlaydi)
log = logging.getLogger("davomat")


def path(name: str) -> str:
    return os.path.join(BASE, name)


def load_config(file: str | None = None) -> dict:
    cp = configparser.ConfigParser()
    if not cp.read(file or path("config.ini"), encoding="utf-8-sig"):
        raise SystemExit(f"config.ini topilmadi: {file or path('config.ini')}")
    q, s, i = cp["qurilma"], cp["server"], cp["ish"] if cp.has_section("ish") else {}
    return {"ip": q.get("ip", "192.168.2.201").strip(), "port": int(q.get("port", "4370")),
            "protokol": q.get("protokol", "avto").strip().lower(), "parol": int(q.get("parol", "0") or 0),
            "timeout": int(q.get("timeout", "10")), "url": s.get("url", "").strip().rstrip("/"),
            "kalit": s.get("kalit", "").strip(), "har_daqiqa": max(1, int(i.get("har_daqiqa", "5")))}


def read_json(name: str, default):
    try:
        with open(path(name), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def write_json(name: str, data) -> None:
    tmp = path(name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(tmp, path(name))


# --- qurilma ------------------------------------------------------------------------------------
def _zk(cfg: dict, udp: bool):
    from zk import ZK
    return ZK(cfg["ip"], port=cfg["port"], timeout=cfg["timeout"], password=cfg["parol"], force_udp=udp, ommit_ping=True)


def read_device(cfg: dict, zk_factory=None) -> dict:
    """{serial, qurilma:{...}, users:[...], logs:[...], protokol}. Ulanib bo'lmasa — istisno."""
    zk_factory = zk_factory or _zk
    modes = {"tcp": [False], "udp": [True]}.get(cfg["protokol"], [False, True])
    errors = []
    for udp in modes:
        conn = None
        try:
            conn = zk_factory(cfg, udp).connect()
            info = {}
            for key, fn in (("model", "get_device_name"), ("firmware", "get_firmware_version"), ("platform", "get_platform")):
                try:
                    info[key] = getattr(conn, fn)()
                except Exception:
                    pass
            try:
                serial = str(conn.get_serialnumber() or "").strip()
            except Exception:
                serial = ""
            serial = serial or f"{cfg['ip']}"
            try:
                info["soat"] = conn.get_time().strftime("%Y-%m-%d %H:%M:%S")
            except Exception:
                pass
            users = [{"user_id": str(u.user_id), "name": (u.name or "").strip(), "privilege": int(u.privilege or 0)}
                     for u in (conn.get_users() or [])]
            logs = [{"user_id": str(a.user_id), "vaqt": a.timestamp.strftime("%Y-%m-%d %H:%M:%S"),
                     "status": a.status, "punch": a.punch} for a in (conn.get_attendance() or [])]
            return {"serial": serial, "qurilma": info, "users": users, "logs": logs, "protokol": "udp" if udp else "tcp"}
        except Exception as e:  # keyingi protokolni sinaymiz
            errors.append(f"{'UDP' if udp else 'TCP'}: {e}")
        finally:
            if conn is not None:
                try:
                    conn.disconnect()
                except Exception:
                    pass
    raise ConnectionError("; ".join(errors))


# --- server -------------------------------------------------------------------------------------
def post(cfg: dict, payload: dict, opener=None) -> dict:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(cfg["url"] + "/davomat-qurilma/yuborish", data=data, method="POST",
                                 headers={"Content-Type": "application/json", "X-Davomat-Kalit": cfg["kalit"],
                                          "User-Agent": f"BidentDavomat/{VERSION}"})
    if opener:
        return opener(req)
    with urllib.request.urlopen(req, timeout=60, context=ssl.create_default_context()) as r:
        return json.loads(r.read() or b"{}")


# --- bir aylanish -------------------------------------------------------------------------------
def cycle(cfg: dict, zk_factory=None, opener=None) -> dict:
    """Qurilmadan o'qish → navbatga qo'shish → serverga yuborish. Natija: {olindi, yuborildi, navbatda, xato}."""
    state = read_json("holat.json", {})
    queue = read_json("navbat.json", [])
    res = {"olindi": 0, "yuborildi": 0, "navbatda": len(queue), "xato": ""}
    dev = None
    try:
        dev = read_device(cfg, zk_factory)
        last = state.get(dev["serial"], "")
        since = ""
        if last:
            since = (datetime.fromisoformat(last) - timedelta(days=OVERLAP_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
        have = {(q["serial"], q["user_id"], q["vaqt"]) for q in queue}
        new = [dict(x, serial=dev["serial"]) for x in dev["logs"]
               if x["vaqt"] >= since and (dev["serial"], x["user_id"], x["vaqt"]) not in have]
        queue.extend(new)
        res["olindi"] = len(new)
        res["protokol"] = dev["protokol"]
        write_json("navbat.json", queue)
        log.info("qurilma %s (%s): %d foydalanuvchi, %d yozuv, navbatga %d", dev["serial"], dev["protokol"],
                 len(dev["users"]), len(dev["logs"]), len(new))
    except Exception as e:
        res["xato"] = f"Qurilmaga ulanib bo'lmadi ({cfg['ip']}:{cfg['port']}): {e}"
        log.warning(res["xato"])
    # yuborish: navbat bo'laklarga bo'linib; har serial alohida
    try:
        serials = sorted({q["serial"] for q in queue}) or ([dev["serial"]] if dev else [state.get("_serial", "noma'lum")])
        for serial in serials:
            mine = [q for q in queue if q["serial"] == serial]
            first = True
            while first or mine:
                part, mine = mine[:CHUNK], mine[CHUNK:]
                payload = {"serial": serial, "logs": [{k: v for k, v in q.items() if k != "serial"} for q in part],
                           "agent": VERSION, "xato": res["xato"]}
                if first and dev and dev["serial"] == serial:
                    payload.update(users=dev["users"], qurilma={**dev["qurilma"], "protokol": dev["protokol"],
                                                               "ip": cfg["ip"]})
                ans = post(cfg, payload, opener)
                first = False
                sent = {(serial, q["user_id"], q["vaqt"]) for q in part}
                queue = [q for q in queue if (q["serial"], q["user_id"], q["vaqt"]) not in sent]
                write_json("navbat.json", queue)
                res["yuborildi"] += len(part)
                if part:
                    top = max(q["vaqt"] for q in part)
                    if top > state.get(serial, ""):
                        state[serial] = top
                state["_serial"] = serial
                write_json("holat.json", state)
                log.info("serverga: %d yuborildi (yangi %s, takror %s)", len(part), ans.get("yangi"), ans.get("takror"))
    except urllib.error.HTTPError as e:
        msg = "Kalit noto'g'ri — saytdan yangi config.ini oling" if e.code == 401 else f"Server xatosi {e.code}"
        res["xato"] = (res["xato"] + "; " if res["xato"] else "") + msg
        log.warning(msg)
    except Exception as e:
        res["xato"] = (res["xato"] + "; " if res["xato"] else "") + f"Serverga yuborib bo'lmadi: {e}"
        log.warning("serverga yuborib bo'lmadi: %s", e)
    res["navbatda"] = len(queue)
    return res


def setup_logging(console: bool) -> None:
    log.setLevel(logging.INFO)
    h = logging.handlers.RotatingFileHandler(path("agent.log"), maxBytes=1_000_000, backupCount=3, encoding="utf-8")
    h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    log.addHandler(h)
    if console:
        log.addHandler(logging.StreamHandler(sys.stdout))


def single_instance():
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", 47370))
    except OSError:
        return None
    s.listen(1)
    return s


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    sinov = "--sinov" in argv
    for stream in (sys.stdout, sys.stderr):      # rus Windows konsoli (cp866): belgi chiqmasa ham yiqilmasin
        try:
            stream.reconfigure(errors="replace")
        except Exception:
            pass
    setup_logging(sinov)
    cfg = load_config()
    if sinov:
        print(f"Bident davomat {VERSION}. Qurilma: {cfg['ip']}:{cfg['port']} ({cfg['protokol']}), server: {cfg['url']}")
        r = cycle(cfg)
        print("\nNATIJA:")
        print(f"  qurilmadan yangi yozuv: {r['olindi']}  (protokol: {r.get('protokol', '-')})")
        print(f"  serverga yuborildi: {r['yuborildi']}, navbatda qoldi: {r['navbatda']}")
        print("  " + ("XATO: " + r["xato"] if r["xato"] else "Hammasi joyida (OK)"))
        return 1 if r["xato"] else 0
    lock = single_instance()
    if lock is None:
        log.info("agent allaqachon ishlayapti")
        return 0
    log.info("agent ishga tushdi (%s), har %d daqiqada", VERSION, cfg["har_daqiqa"])
    while True:
        try:
            cfg = load_config()
            cycle(cfg)
        except Exception as e:
            log.exception("kutilmagan xato: %s", e)
        time.sleep(cfg["har_daqiqa"] * 60)


if __name__ == "__main__":
    sys.exit(main())
