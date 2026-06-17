#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
RocketX Casino — демо (мультиплеер).

Возможности:
  • Мультиплеер Ракетка — раунды идут на сервере, игроки и боты видят один и тот же полёт.
  • Админ-панель — RTP, кол-во ботов, выдача монет.
  • Telegram Mini App — автовход по initData.

Запуск:   python3 app.py
Потом открой:  http://localhost:8000

Переменные окружения (необязательно):
  PORT            — порт (по умолчанию 8000)
  ADMIN_PASSWORD  — пароль админ-панели (по умолчанию admin123)
  BOT_TOKEN       — токен Telegram-бота (для проверки подписи initData)

Без внешних зависимостей — только стандартная библиотека Python 3.8+.
"""

import os
import json
import time
import math
import sqlite3
import hashlib
import hmac
import secrets
import random
import threading
import datetime
from urllib.parse import parse_qsl
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE_DIR, "rocketx.db")
INDEX_PATH = os.path.join(BASE_DIR, "index.html")
HOST = os.environ.get("HOST", "0.0.0.0")
PORT = int(os.environ.get("PORT", "8000"))
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "admin123")
BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
ONLINE_WINDOW = 90

DEFAULT_CONFIG = {"rtp": 0.95, "bot_count": 5, "start_balance": 1000.0, "min_bet": 1.0}

GAME_LOCK = threading.RLock()
ADMIN_TOKENS = set()


def now_iso():
    return datetime.datetime.utcnow().isoformat()


def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def hash_pw(password, salt):
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 100000).hex()


def init_db():
    conn = db()
    c = conn.cursor()
    c.execute(
        """CREATE TABLE IF NOT EXISTS users(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            login TEXT UNIQUE NOT NULL,
            login_lc TEXT UNIQUE NOT NULL,
            pass_hash TEXT NOT NULL,
            salt TEXT NOT NULL,
            avatar TEXT DEFAULT '',
            balance REAL DEFAULT 1000,
            best REAL DEFAULT 0,
            rounds INTEGER DEFAULT 0,
            is_bot INTEGER DEFAULT 0,
            created TEXT,
            last_seen TEXT
        )"""
    )
    c.execute(
        """CREATE TABLE IF NOT EXISTS sessions(
            token TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL,
            created TEXT
        )"""
    )
    c.execute("""CREATE TABLE IF NOT EXISTS config(key TEXT PRIMARY KEY, value TEXT)""")
    conn.commit()
    for k, v in DEFAULT_CONFIG.items():
        c.execute("INSERT OR IGNORE INTO config(key,value) VALUES(?,?)", (k, json.dumps(v)))
    conn.commit()
    seed_bots(conn)
    conn.close()


def seed_bots(conn):
    c = conn.cursor()
    c.execute("SELECT COUNT(*) AS n FROM users WHERE is_bot=1")
    if c.fetchone()["n"] > 0:
        return
    bots = ["CosmoPilot", "LunaRider", "NovaJet", "OrbitKing", "StarLynx",
            "VegaFox", "AstroWolf", "MeteorMax", "NebulaBY", "PulsarPro"]
    for nick in bots:
        salt = secrets.token_hex(8)
        ph = hash_pw("bot", salt)
        c.execute(
            "INSERT INTO users(login,login_lc,pass_hash,salt,avatar,balance,best,rounds,is_bot,created,last_seen)"
            " VALUES(?,?,?,?,?,?,?,?,1,?,?)",
            (nick, nick.lower(), ph, salt, nick[:1], 800 + random.randint(0, 2600),
             round(1 + random.random() * 40, 2), random.randint(10, 200), now_iso(), now_iso()),
        )
    conn.commit()


def get_config():
    conn = db()
    c = conn.cursor()
    c.execute("SELECT key,value FROM config")
    rows = c.fetchall()
    conn.close()
    cfg = dict(DEFAULT_CONFIG)
    for r in rows:
        try:
            cfg[r["key"]] = json.loads(r["value"])
        except Exception:
            pass
    return cfg


def set_config(updates):
    conn = db()
    c = conn.cursor()
    for k, v in updates.items():
        c.execute(
            "INSERT INTO config(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (k, json.dumps(v)),
        )
    conn.commit()
    conn.close()


def is_online(last_seen):
    if not last_seen:
        return False
    try:
        t = datetime.datetime.fromisoformat(last_seen)
        return (datetime.datetime.utcnow() - t).total_seconds() <= ONLINE_WINDOW
    except Exception:
        return False


def user_public(row, online=None):
    if online is None:
        online = is_online(row["last_seen"])
    return {
        "login": row["login"],
        "avatar": row["avatar"],
        "balance": round(row["balance"], 2),
        "best": round(row["best"] or 0, 2),
        "rounds": row["rounds"] or 0,
        "online": online,
        "bot": bool(row["is_bot"]),
    }


def user_by_token(conn, token):
    if not token:
        return None
    c = conn.cursor()
    c.execute("SELECT u.* FROM users u JOIN sessions s ON s.user_id=u.id WHERE s.token=?", (token,))
    return c.fetchone()


# ===================== РАКЕТКА (серверный движок) =====================
ROCKET = {
    "round_id": 0,
    "phase": "idle",        # betting | flying | crashed
    "phase_start": time.time(),
    "flight_start": 0.0,
    "crash_point": 1.0,
    "final_mult": 1.0,
    "bets": {},             # key -> bet dict
    "history": [],
}
BETTING_DUR = 5.0
CRASHED_DUR = 3.0
GROWTH = 0.18


def gen_crash(rtp):
    he = max(0.0, min(0.30, 1.0 - float(rtp)))
    if random.random() < he:
        return 1.00
    r = random.random()
    c = (1.0 - he) / max(1e-9, (1.0 - r))
    return max(1.01, round(min(c, 500.0), 2))


def cur_mult():
    if ROCKET["phase"] == "flying":
        t = time.time() - ROCKET["flight_start"]
        return min(ROCKET["crash_point"], round(math.exp(GROWTH * t), 2))
    if ROCKET["phase"] == "crashed":
        return ROCKET["final_mult"]
    return 1.00


def _credit(uid, amount, best=None):
    conn = db()
    c = conn.cursor()
    if best is not None:
        c.execute("UPDATE users SET balance=balance+?, best=MAX(best,?), rounds=rounds+1, last_seen=? WHERE id=?",
                  (amount, best, now_iso(), uid))
    else:
        c.execute("UPDATE users SET balance=balance+?, last_seen=? WHERE id=?", (amount, now_iso(), uid))
    conn.commit()
    conn.close()


def _spawn_bot_bets():
    cfg = get_config()
    n = int(cfg.get("bot_count", 5))
    if n <= 0:
        return
    conn = db()
    c = conn.cursor()
    c.execute("SELECT * FROM users WHERE is_bot=1 ORDER BY RANDOM() LIMIT ?", (n,))
    rows = c.fetchall()
    for b in rows:
        bal = b["balance"]
        if bal < 60:
            bal = cfg["start_balance"] + random.randint(0, 1500)
            c.execute("UPDATE users SET balance=? WHERE id=?", (bal, b["id"]))
        amount = round(min(bal * 0.15, 10 + random.random() * 240), 2)
        auto = round(1.2 + random.random() * random.random() * 8.0, 2)
        c.execute("UPDATE users SET balance=balance-?, last_seen=? WHERE id=?", (amount, now_iso(), b["id"]))
        ROCKET["bets"]["b%d" % b["id"]] = {
            "uid": b["id"], "login": b["login"], "bot": True,
            "amount": amount, "auto": auto, "cashed_at": None, "win": 0.0,
        }
    conn.commit()
    conn.close()


def _settle_cashout(key, mult):
    bet = ROCKET["bets"].get(key)
    if not bet or bet["cashed_at"] is not None:
        return 0.0
    bet["cashed_at"] = round(mult, 2)
    bet["win"] = round(bet["amount"] * mult, 2)
    _credit(bet["uid"], bet["win"], best=bet["cashed_at"])
    return bet["win"]


def _settle_losers():
    conn = db()
    c = conn.cursor()
    for k, bet in ROCKET["bets"].items():
        if bet["cashed_at"] is None:
            c.execute("UPDATE users SET rounds=rounds+1, last_seen=? WHERE id=?", (now_iso(), bet["uid"]))
    conn.commit()
    conn.close()


def rocket_loop():
    while True:
        try:
            with GAME_LOCK:
                ROCKET["round_id"] += 1
                ROCKET["phase"] = "betting"
                ROCKET["phase_start"] = time.time()
                ROCKET["crash_point"] = gen_crash(get_config().get("rtp", 0.95))
                ROCKET["final_mult"] = 1.0
                ROCKET["bets"] = {}
                _spawn_bot_bets()
            time.sleep(BETTING_DUR)
            with GAME_LOCK:
                ROCKET["phase"] = "flying"
                ROCKET["flight_start"] = time.time()
            while True:
                with GAME_LOCK:
                    m = cur_mult()
                    cp = ROCKET["crash_point"]
                    for k, bet in list(ROCKET["bets"].items()):
                        au = bet.get("auto")
                        if bet["cashed_at"] is None and au and m >= au and au <= cp:
                            _settle_cashout(k, au)
                    done = m >= cp
                if done:
                    break
                time.sleep(0.08)
            with GAME_LOCK:
                ROCKET["phase"] = "crashed"
                ROCKET["final_mult"] = ROCKET["crash_point"]
                _settle_losers()
                ROCKET["history"].insert(0, ROCKET["crash_point"])
                del ROCKET["history"][14:]
            time.sleep(CRASHED_DUR)
        except Exception:
            time.sleep(1.0)


def rocket_state(me_row):
    with GAME_LOCK:
        phase = ROCKET["phase"]
        m = cur_mult()
        players = []
        your = None
        me_key = ("u%d" % me_row["id"]) if me_row else None
        for key, bet in ROCKET["bets"].items():
            mine = (key == me_key)
            p = {
                "login": bet["login"], "bot": bet["bot"], "amount": round(bet["amount"], 2),
                "cashed_at": bet["cashed_at"], "win": round(bet["win"], 2), "me": mine,
            }
            players.append(p)
            if mine:
                your = {"amount": round(bet["amount"], 2), "auto": bet.get("auto"),
                        "cashed_at": bet["cashed_at"], "win": round(bet["win"], 2)}
        players.sort(key=lambda x: x["amount"], reverse=True)
        betting_left = 0.0
        if phase == "betting":
            betting_left = max(0.0, BETTING_DUR - (time.time() - ROCKET["phase_start"]))
        out = {
            "round_id": ROCKET["round_id"],
            "phase": phase,
            "mult": m,
            "elapsed": (time.time() - ROCKET["flight_start"]) if phase == "flying" else 0.0,
            "betting_left": round(betting_left, 2),
            "crash_point": ROCKET["crash_point"] if phase == "crashed" else None,
            "history": ROCKET["history"][:14],
            "players": players,
            "your": your,
        }
    conn = db()
    c = conn.cursor()
    c.execute("SELECT last_seen FROM users WHERE is_bot=0")
    online = sum(1 for r in c.fetchall() if is_online(r["last_seen"]))
    conn.close()
    out["online"] = online + len([p for p in out["players"] if p["bot"]])
    return out


# ===================== Telegram =====================
def _free_login(c, base):
    base = (base or "Игрок").strip()[:12] or "Игрок"
    login = base
    i = 1
    while True:
        c.execute("SELECT 1 FROM users WHERE login_lc=?", (login.lower(),))
        if not c.fetchone():
            return login
        i += 1
        login = ("%s%d" % (base[:10], i))


def telegram_user(body):
    init_data = body.get("initData") or ""
    user = None
    if init_data:
        try:
            pairs = dict(parse_qsl(init_data, keep_blank_values=True))
        except Exception:
            pairs = {}
        if BOT_TOKEN:
            recv = pairs.pop("hash", "")
            dcs = "\n".join("%s=%s" % (k, pairs[k]) for k in sorted(pairs))
            secret = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
            calc = hmac.new(secret, dcs.encode(), hashlib.sha256).hexdigest()
            if not hmac.compare_digest(calc, recv):
                return None
        try:
            user = json.loads(pairs.get("user", "{}"))
        except Exception:
            user = None
    if not user and isinstance(body.get("user"), dict):
        user = body["user"]
    if not user or not user.get("id"):
        return None
    return user


def tg_login(user):
    tgid = user.get("id")
    login_lc = "tg:%s" % tgid
    cfg = get_config()
    conn = db()
    c = conn.cursor()
    c.execute("SELECT * FROM users WHERE login_lc=?", (login_lc,))
    row = c.fetchone()
    if not row:
        disp = _free_login(c, user.get("username") or user.get("first_name") or ("tg" + str(tgid)))
        salt = secrets.token_hex(8)
        ph = hash_pw(secrets.token_hex(8), salt)
        c.execute(
            "INSERT INTO users(login,login_lc,pass_hash,salt,avatar,balance,best,rounds,is_bot,created,last_seen)"
            " VALUES(?,?,?,?,?,?,0,0,0,?,?)",
            (disp, login_lc, ph, salt, disp[:1].upper(), cfg["start_balance"], now_iso(), now_iso()),
        )
        conn.commit()
        c.execute("SELECT * FROM users WHERE login_lc=?", (login_lc,))
        row = c.fetchone()
    token = secrets.token_hex(24)
    c.execute("INSERT INTO sessions(token,user_id,created) VALUES(?,?,?)", (token, row["id"], now_iso()))
    c.execute("UPDATE users SET last_seen=? WHERE id=?", (now_iso(), row["id"]))
    conn.commit()
    conn.close()
    return token, row


class Handler(BaseHTTPRequestHandler):
    server_version = "RocketX/2.0"

    def log_message(self, fmt, *args):
        pass

    def _send_json(self, obj, status=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization, X-Admin-Token")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self):
        length = int(self.headers.get("Content-Length", 0) or 0)
        if length == 0:
            return {}
        raw = self.rfile.read(length)
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception:
            return {}

    def _token(self):
        auth = self.headers.get("Authorization", "")
        if auth.startswith("Bearer "):
            return auth[7:].strip()
        return None

    def _admin_ok(self):
        return self.headers.get("X-Admin-Token", "") in ADMIN_TOKENS

    def _send_file(self, path, content_type):
        if not os.path.exists(path):
            self._send_json({"error": "index.html не найден рядом с app.py"}, 404)
            return
        with open(path, "rb") as f:
            data = f.read()
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_OPTIONS(self):
        self._send_json({}, 200)

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/" or path == "/index.html":
            return self._send_file(INDEX_PATH, "text/html; charset=utf-8")
        static_path = path.lstrip("/")
        if static_path and "/" not in static_path and "\\" not in static_path and ".." not in static_path:
            ext = os.path.splitext(static_path)[1].lower()
            mimes = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
                     ".gif": "image/gif", ".webp": "image/webp", ".svg": "image/svg+xml",
                     ".ico": "image/x-icon", ".css": "text/css", ".js": "application/javascript"}
            if ext in mimes:
                fpath = os.path.join(BASE_DIR, static_path)
                if os.path.exists(fpath) and os.path.isfile(fpath):
                    return self._send_file(fpath, mimes[ext])
        if path == "/api/config":
            return self.api_config()
        if path == "/api/me":
            return self.api_me()
        if path == "/api/players":
            return self.api_players()
        if path == "/api/rocket/state":
            return self.api_rocket_state()
        if path == "/api/admin/config":
            return self.api_admin_config_get()
        if path == "/api/admin/users":
            return self.api_admin_users()
        self._send_json({"error": "not found"}, 404)

    def do_POST(self):
        path = self.path.split("?")[0]
        routes = {
            "/api/register": self.api_register,
            "/api/login": self.api_login,
            "/api/logout": self.api_logout,
            "/api/balance": self.api_balance,
            "/api/heartbeat": self.api_heartbeat,
            "/api/tg/auth": self.api_tg_auth,
            "/api/rocket/bet": self.api_rocket_bet,
            "/api/rocket/cashout": self.api_rocket_cashout,
            "/api/admin/login": self.api_admin_login,
            "/api/admin/config": self.api_admin_config_set,
            "/api/admin/setbalance": self.api_admin_setbalance,
        }
        fn = routes.get(path)
        if fn:
            return fn()
        self._send_json({"error": "not found"}, 404)

    # ---------- config ----------
    def api_config(self):
        cfg = get_config()
        self._send_json({
            "rtp": cfg["rtp"], "min_bet": cfg["min_bet"],
            "start_balance": cfg["start_balance"], "bot_count": cfg["bot_count"],
            "telegram": bool(BOT_TOKEN),
        })

    # ---------- auth ----------
    def api_register(self):
        d = self._read_json()
        login = (d.get("login") or "").strip()
        password = d.get("password") or ""
        if len(login) < 3 or len(login) > 16:
            return self._send_json({"error": "Логин: от 3 до 16 символов"}, 400)
        if len(password) < 4:
            return self._send_json({"error": "Пароль: минимум 4 символа"}, 400)
        cfg = get_config()
        conn = db()
        c = conn.cursor()
        c.execute("SELECT id FROM users WHERE login_lc=?", (login.lower(),))
        if c.fetchone():
            conn.close()
            return self._send_json({"error": "Такой логин уже занят"}, 409)
        salt = secrets.token_hex(8)
        ph = hash_pw(password, salt)
        c.execute(
            "INSERT INTO users(login,login_lc,pass_hash,salt,avatar,balance,best,rounds,is_bot,created,last_seen)"
            " VALUES(?,?,?,?,?,?,0,0,0,?,?)",
            (login, login.lower(), ph, salt, login[:1].upper(), cfg["start_balance"], now_iso(), now_iso()),
        )
        uid = c.lastrowid
        token = secrets.token_hex(24)
        c.execute("INSERT INTO sessions(token,user_id,created) VALUES(?,?,?)", (token, uid, now_iso()))
        conn.commit()
        c.execute("SELECT * FROM users WHERE id=?", (uid,))
        row = c.fetchone()
        conn.close()
        self._send_json({"token": token, "user": user_public(row, online=True)})

    def api_login(self):
        d = self._read_json()
        login = (d.get("login") or "").strip()
        password = d.get("password") or ""
        conn = db()
        c = conn.cursor()
        c.execute("SELECT * FROM users WHERE login_lc=?", (login.lower(),))
        row = c.fetchone()
        if not row or row["is_bot"] or hash_pw(password, row["salt"]) != row["pass_hash"]:
            conn.close()
            return self._send_json({"error": "Неверный логин или пароль"}, 401)
        token = secrets.token_hex(24)
        c.execute("INSERT INTO sessions(token,user_id,created) VALUES(?,?,?)", (token, row["id"], now_iso()))
        c.execute("UPDATE users SET last_seen=? WHERE id=?", (now_iso(), row["id"]))
        conn.commit()
        c.execute("SELECT * FROM users WHERE id=?", (row["id"],))
        row = c.fetchone()
        conn.close()
        self._send_json({"token": token, "user": user_public(row, online=True)})

    def api_tg_auth(self):
        d = self._read_json()
        user = telegram_user(d)
        if not user:
            return self._send_json({"error": "Telegram: подпись не прошла проверку"}, 401)
        token, row = tg_login(user)
        self._send_json({"token": token, "user": user_public(row, online=True)})

    def api_logout(self):
        token = self._token()
        if token:
            conn = db()
            conn.execute("DELETE FROM sessions WHERE token=?", (token,))
            conn.commit()
            conn.close()
        self._send_json({"ok": True})

    def api_me(self):
        conn = db()
        row = user_by_token(conn, self._token())
        if not row:
            conn.close()
            return self._send_json({"error": "Нужна авторизация"}, 401)
        conn.execute("UPDATE users SET last_seen=? WHERE id=?", (now_iso(), row["id"]))
        conn.commit()
        conn.close()
        self._send_json({"user": user_public(row, online=True)})

    def api_balance(self):
        conn = db()
        row = user_by_token(conn, self._token())
        if not row:
            conn.close()
            return self._send_json({"error": "Нужна авторизация"}, 401)
        d = self._read_json()
        with GAME_LOCK:
            try:
                balance = max(0.0, float(d.get("balance", row["balance"])))
            except Exception:
                balance = row["balance"]
            try:
                best = max(float(row["best"] or 0), float(d.get("best", 0)))
            except Exception:
                best = row["best"] or 0
            rounds = int(d.get("rounds", row["rounds"] or 0))
            conn.execute("UPDATE users SET balance=?, best=?, rounds=?, last_seen=? WHERE id=?",
                         (balance, best, rounds, now_iso(), row["id"]))
            conn.commit()
        conn.close()
        self._send_json({"ok": True, "balance": round(balance, 2), "best": round(best, 2)})

    def api_heartbeat(self):
        conn = db()
        row = user_by_token(conn, self._token())
        if row:
            conn.execute("UPDATE users SET last_seen=? WHERE id=?", (now_iso(), row["id"]))
            conn.commit()
        conn.close()
        self._send_json({"ok": True})

    def api_players(self):
        conn = db()
        c = conn.cursor()
        c.execute("SELECT * FROM users ORDER BY balance DESC LIMIT 60")
        rows = c.fetchall()
        players = [user_public(r) for r in rows]
        online = sum(1 for p in players if p["online"])
        conn.close()
        self._send_json({"players": players, "online": online, "total": len(players)})

    # ---------- ракетка ----------
    def api_rocket_state(self):
        conn = db()
        me = user_by_token(conn, self._token())
        if me:
            conn.execute("UPDATE users SET last_seen=? WHERE id=?", (now_iso(), me["id"]))
            conn.commit()
        conn.close()
        self._send_json(rocket_state(me))

    def api_rocket_bet(self):
        conn = db()
        me = user_by_token(conn, self._token())
        if not me:
            conn.close()
            return self._send_json({"error": "Войдите, чтобы делать ставки"}, 401)
        d = self._read_json()
        cfg = get_config()
        try:
            amount = round(float(d.get("amount", 0)), 2)
        except Exception:
            amount = 0.0
        auto = d.get("auto", None)
        try:
            auto = float(auto) if auto not in (None, "", 0) else None
        except Exception:
            auto = None
        with GAME_LOCK:
            if ROCKET["phase"] != "betting":
                conn.close()
                return self._send_json({"error": "Ставки уже закрыты — ждите следующий раунд"}, 409)
            key = "u%d" % me["id"]
            if key in ROCKET["bets"]:
                conn.close()
                return self._send_json({"error": "Ставка уже сделана в этом раунде"}, 409)
            fresh = conn.execute("SELECT balance FROM users WHERE id=?", (me["id"],)).fetchone()
            bal = fresh["balance"]
            if amount < cfg["min_bet"]:
                conn.close()
                return self._send_json({"error": "Минимальная ставка %g DC" % cfg["min_bet"]}, 400)
            if amount > bal:
                conn.close()
                return self._send_json({"error": "Недостаточно DC"}, 400)
            conn.execute("UPDATE users SET balance=balance-?, last_seen=? WHERE id=?", (amount, now_iso(), me["id"]))
            conn.commit()
            newbal = conn.execute("SELECT balance FROM users WHERE id=?", (me["id"],)).fetchone()["balance"]
            ROCKET["bets"][key] = {
                "uid": me["id"], "login": me["login"], "bot": False,
                "amount": amount, "auto": auto, "cashed_at": None, "win": 0.0,
            }
        conn.close()
        self._send_json({"ok": True, "balance": round(newbal, 2)})

    def api_rocket_cashout(self):
        conn = db()
        me = user_by_token(conn, self._token())
        conn.close()
        if not me:
            return self._send_json({"error": "Нужна авторизация"}, 401)
        with GAME_LOCK:
            if ROCKET["phase"] != "flying":
                return self._send_json({"error": "Сейчас нельзя забрать"}, 409)
            key = "u%d" % me["id"]
            bet = ROCKET["bets"].get(key)
            if not bet or bet["cashed_at"] is not None:
                return self._send_json({"error": "Нет активной ставки"}, 409)
            win = _settle_cashout(key, cur_mult())
        conn = db()
        newbal = conn.execute("SELECT balance FROM users WHERE id=?", (me["id"],)).fetchone()["balance"]
        conn.close()
        self._send_json({"ok": True, "win": round(win, 2), "mult": bet["cashed_at"], "balance": round(newbal, 2)})

    # ---------- админ ----------
    def api_admin_login(self):
        d = self._read_json()
        if (d.get("password") or "") != ADMIN_PASSWORD:
            return self._send_json({"error": "Неверный пароль"}, 401)
        token = secrets.token_hex(24)
        ADMIN_TOKENS.add(token)
        self._send_json({"ok": True, "token": token})

    def api_admin_config_get(self):
        if not self._admin_ok():
            return self._send_json({"error": "Нет доступа"}, 403)
        self._send_json({"config": get_config()})

    def api_admin_config_set(self):
        if not self._admin_ok():
            return self._send_json({"error": "Нет доступа"}, 403)
        d = self._read_json()
        upd = {}
        if "rtp" in d:
            try:
                upd["rtp"] = max(0.50, min(1.20, float(d["rtp"])))
            except Exception:
                pass
        if "bot_count" in d:
            try:
                upd["bot_count"] = max(0, min(10, int(d["bot_count"])))
            except Exception:
                pass
        if "start_balance" in d:
            try:
                upd["start_balance"] = max(0.0, float(d["start_balance"]))
            except Exception:
                pass
        if "min_bet" in d:
            try:
                upd["min_bet"] = max(1.0, float(d["min_bet"]))
            except Exception:
                pass
        if upd:
            set_config(upd)
        self._send_json({"ok": True, "config": get_config()})

    def api_admin_users(self):
        if not self._admin_ok():
            return self._send_json({"error": "Нет доступа"}, 403)
        conn = db()
        c = conn.cursor()
        c.execute("SELECT * FROM users ORDER BY is_bot ASC, balance DESC LIMIT 200")
        rows = c.fetchall()
        conn.close()
        self._send_json({"users": [{
            "id": r["id"], "login": r["login"], "balance": round(r["balance"], 2),
            "bot": bool(r["is_bot"]), "online": is_online(r["last_seen"]), "rounds": r["rounds"] or 0,
        } for r in rows]})

    def api_admin_setbalance(self):
        if not self._admin_ok():
            return self._send_json({"error": "Нет доступа"}, 403)
        d = self._read_json()
        login = (d.get("login") or "").strip()
        try:
            balance = max(0.0, float(d.get("balance", 0)))
        except Exception:
            return self._send_json({"error": "Неверная сумма"}, 400)
        with GAME_LOCK:
            conn = db()
            c = conn.cursor()
            c.execute("SELECT id FROM users WHERE login_lc=?", (login.lower(),))
            row = c.fetchone()
            if not row:
                conn.close()
                return self._send_json({"error": "Игрок не найден"}, 404)
            c.execute("UPDATE users SET balance=? WHERE id=?", (balance, row["id"]))
            conn.commit()
            conn.close()
        self._send_json({"ok": True, "login": login, "balance": round(balance, 2)})


def main():
    init_db()
    t = threading.Thread(target=rocket_loop, daemon=True)
    t.start()
    httpd = ThreadingHTTPServer((HOST, PORT), Handler)
    line = "=" * 50
    print(line)
    print("  RocketX Casino запущен!")
    print("  Открой в браузере:  http://localhost:%d" % PORT)
    print("  Админ-пароль:        %s" % ADMIN_PASSWORD)
    print("  Telegram-проверка:    %s" % ("вкл" if BOT_TOKEN else "выкл (демо-режим)"))
    print("  База данных:        %s" % DB_PATH)
    print("  Остановка:          Ctrl+C")
    print(line)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nОстановлено.")
        httpd.server_close()


if __name__ == "__main__":
    main()
