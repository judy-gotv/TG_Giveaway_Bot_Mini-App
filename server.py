#!/usr/bin/env python3
"""TG 转盘抽奖机器人 + Mini App（多群隔离版）。

一个机器人可被任何人拉进自己的群；每个群一套独立配置：
奖品 / 权重 / 库存 / 每人次数 / 指定必加频道 / 抽奖记录，全部按 chat_id 隔离。
管理员在 Mini App 里改自己群的设置；普通成员必须在群里（且加入管理员指定的频道，如有）才能抽。
抽奖结果在服务器端产生，前端只负责转盘动画，改不了结果。

零第三方依赖：Python 3.10+ 标准库 + SQLite。
配置见 .env.example（BOT_TOKEN / PUBLIC_URL / PORT）。
"""
import hashlib
import hmac
import json
import os
import base64
import random
import re
import sqlite3
import threading
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

BASE = Path(__file__).resolve().parent


def load_env():
    env_file = BASE / ".env"
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


load_env()
BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
PUBLIC_URL = os.environ.get("PUBLIC_URL", "").rstrip("/")
MINI_APP_NAME = os.environ.get("MINI_APP_NAME", "").strip()  # BotFather /newapp 注册的应用短名
PORT = int(os.environ.get("PORT", "19988"))
DB_PATH = os.environ.get("DB_PATH", str(BASE / "lottery.db"))

DEFAULT_PRIZES = [
    {"name": "一等奖", "weight": 1, "stock": 1},
    {"name": "二等奖", "weight": 3, "stock": 3},
    {"name": "三等奖", "weight": 6, "stock": 10},
    {"name": "幸运奖", "weight": 15, "stock": -1},
    {"name": "新年快乐", "weight": 35, "stock": -1},
    {"name": "谢谢参与", "weight": 40, "stock": -1},
]
MEMBER_STATUSES = {"creator", "administrator", "member", "restricted"}
ADMIN_STATUSES = {"creator", "administrator"}

# ---------------------------------------------------------------- Telegram API
_bot_username = None


def tg(method, params=None, timeout=35):
    if not BOT_TOKEN:
        return None
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/{method}"
    data = json.dumps(params or {}).encode()
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            out = json.loads(r.read().decode())
        if not out.get("ok"):
            print(f"[tg] {method} error: {out.get('description')}", flush=True)
            return None
        return out.get("result")
    except Exception as e:  # noqa: BLE001 - 网络错误统一降级
        print(f"[tg] {method} failed: {e}", flush=True)
        return None


def bot_username():
    global _bot_username
    if not _bot_username:
        me = tg("getMe", timeout=10) or {}
        _bot_username = me.get("username", "")
    return _bot_username


def member_status(chat_id, user_id):
    """返回用户在某群/频道的身份状态字符串，查不到返回空串。"""
    r = tg("getChatMember", {"chat_id": chat_id, "user_id": user_id}, timeout=10)
    return (r or {}).get("status", "")


# ---------------------------------------------------------------- 数据库
_db_lock = threading.Lock()


def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with _db_lock, db() as c:
        c.executescript(
            """
            CREATE TABLE IF NOT EXISTS groups(
              chat_id INTEGER PRIMARY KEY,
              title TEXT DEFAULT '',
              campaign_title TEXT DEFAULT '🎡 新年转盘抽奖',
              enabled INTEGER DEFAULT 1,
              draws_per_user INTEGER DEFAULT 3,
              show_poster INTEGER DEFAULT 1,
              required_chat TEXT DEFAULT '',
              required_title TEXT DEFAULT '',
              required_link TEXT DEFAULT '',
              announce_wins INTEGER DEFAULT 1,
              deadline INTEGER DEFAULT 0,
              ended_notified INTEGER DEFAULT 0,
              publisher_id INTEGER DEFAULT 0,
              created_at INTEGER DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS prizes(
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              chat_id INTEGER NOT NULL,
              name TEXT NOT NULL,
              item TEXT DEFAULT '',
              weight REAL DEFAULT 0,
              stock INTEGER DEFAULT -1,
              initial_stock INTEGER DEFAULT -1,
              sort INTEGER DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS idx_prizes_chat ON prizes(chat_id);
            CREATE TABLE IF NOT EXISTS draws(
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              chat_id INTEGER NOT NULL,
              user_id INTEGER NOT NULL,
              username TEXT DEFAULT '',
              prize_name TEXT NOT NULL,
              created_at INTEGER DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS idx_draws_chat_user ON draws(chat_id, user_id);
            """
        )
        pcols = [r[1] for r in c.execute("PRAGMA table_info(prizes)")]
        if "item" not in pcols:
            c.execute("ALTER TABLE prizes ADD COLUMN item TEXT DEFAULT ''")
        cols = [r[1] for r in c.execute("PRAGMA table_info(groups)")]
        if "announce_wins" not in cols:
            c.execute("ALTER TABLE groups ADD COLUMN announce_wins INTEGER DEFAULT 1")
        if "deadline" not in cols:
            c.execute("ALTER TABLE groups ADD COLUMN deadline INTEGER DEFAULT 0")
        if "ended_notified" not in cols:
            c.execute("ALTER TABLE groups ADD COLUMN ended_notified INTEGER DEFAULT 0")
        if "publisher_id" not in cols:
            c.execute("ALTER TABLE groups ADD COLUMN publisher_id INTEGER DEFAULT 0")
        if "poster" not in cols:
            c.execute("ALTER TABLE groups ADD COLUMN poster BLOB")
        if "poster_mime" not in cols:
            c.execute("ALTER TABLE groups ADD COLUMN poster_mime TEXT DEFAULT ''")


def ensure_group(chat_id, title=""):
    with _db_lock, db() as c:
        row = c.execute("SELECT * FROM groups WHERE chat_id=?", (chat_id,)).fetchone()
        if row:
            if title and row["title"] != title:
                c.execute("UPDATE groups SET title=? WHERE chat_id=?", (title, chat_id))
            return dict(row)
        c.execute(
            "INSERT INTO groups(chat_id,title,created_at) VALUES(?,?,?)",
            (chat_id, title, int(time.time())),
        )
        for i, p in enumerate(DEFAULT_PRIZES):
            c.execute(
                "INSERT INTO prizes(chat_id,name,weight,stock,initial_stock,sort) VALUES(?,?,?,?,?,?)",
                (chat_id, p["name"], p["weight"], p["stock"], p["stock"], i),
            )
        return dict(c.execute("SELECT * FROM groups WHERE chat_id=?", (chat_id,)).fetchone())


def save_poster(chat_id, data, mime):
    with _db_lock, db() as c:
        c.execute("UPDATE groups SET poster=?,poster_mime=? WHERE chat_id=?", (data, mime, chat_id))


def get_poster(chat_id):
    with db() as c:
        row = c.execute("SELECT poster,poster_mime FROM groups WHERE chat_id=?", (chat_id,)).fetchone()
    if row and row["poster"]:
        return bytes(row["poster"]), row["poster_mime"] or "image/jpeg"
    return None, ""


def sniff_image(data):
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return ""


def get_prizes(chat_id):
    with db() as c:
        rows = c.execute(
            "SELECT * FROM prizes WHERE chat_id=? ORDER BY sort,id", (chat_id,)
        ).fetchall()
    return [dict(r) for r in rows]


def my_draws(chat_id, user_id, limit=20):
    with db() as c:
        rows = c.execute(
            "SELECT prize_name,created_at FROM draws WHERE chat_id=? AND user_id=? ORDER BY id DESC LIMIT ?",
            (chat_id, user_id, limit),
        ).fetchall()
        total = c.execute(
            "SELECT COUNT(*) n FROM draws WHERE chat_id=? AND user_id=?", (chat_id, user_id)
        ).fetchone()["n"]
    return total, [dict(r) for r in rows]


def recent_winners(chat_id, limit=10):
    with db() as c:
        rows = c.execute(
            "SELECT username,prize_name,created_at FROM draws WHERE chat_id=? "
            "AND prize_name NOT LIKE '%谢谢%' ORDER BY id DESC LIMIT ?",
            (chat_id, limit),
        ).fetchall()
    return [dict(r) for r in rows]


NO_WIN_WORDS = ("谢谢", "未中奖", "新年快乐")


def is_no_win(name):
    return any(w in name for w in NO_WIN_WORDS)


def notify_win(chat_id, group, user, prize):
    """中奖后：群里公告 @中奖人，并私聊通知发布活动的管理员。"""
    if is_no_win(prize["name"]):
        return
    item = prize.get("item") or ""
    prize_text = prize["name"] + (f"：{item}" if item else "")
    name = user.get("first_name") or user.get("username") or str(user["id"])
    mention = f'<a href="tg://user?id={user["id"]}">{name}</a>'
    if group.get("announce_wins", 1):
        tg("sendMessage", {
            "chat_id": chat_id, "parse_mode": "HTML",
            "text": f"🎉 恭喜 {mention} 抽中 <b>{prize_text}</b>！\n请管理员联系中奖人发奖。",
        })
    # 只私聊通知发布活动的管理员；没记录发布人时通知群主
    target = group.get("publisher_id") or 0
    if not target:
        admins = tg("getChatAdministrators", {"chat_id": chat_id}, timeout=10) or []
        for a in admins:
            if a.get("status") == "creator":
                target = (a.get("user") or {}).get("id") or 0
                break
    if target:
        tg("sendMessage", {
            "chat_id": target, "parse_mode": "HTML",
            "text": f"🏆 中奖通知\n群「{group.get('title') or chat_id}」里 {mention} 抽中了 <b>{prize_text}</b>，记得发奖。",
        }, timeout=10)


def pick_prize(prizes):
    pool = [p for p in prizes if p["weight"] > 0 and p["stock"] != 0]
    if not pool:
        return None
    total = sum(p["weight"] for p in pool)
    x = random.random() * total
    for p in pool:
        x -= p["weight"]
        if x < 0:
            return p
    return pool[-1]


def do_draw(chat_id, user):
    """服务器端抽奖：校验次数、扣库存、写记录，同一事务。返回 (prize, prize_index, error)。"""
    group = ensure_group(chat_id)
    if not group["enabled"]:
        return None, -1, "活动暂未开启"
    if group.get("deadline") and int(time.time()) >= group["deadline"]:
        return None, -1, "活动已截止，感谢参与！"
    prizes = get_prizes(chat_id)
    with _db_lock, db() as c:
        used = c.execute(
            "SELECT COUNT(*) n FROM draws WHERE chat_id=? AND user_id=?",
            (chat_id, user["id"]),
        ).fetchone()["n"]
        if group["draws_per_user"] and used >= group["draws_per_user"]:
            return None, -1, "你的抽奖次数已用完"
        # 事务内重读库存，避免并发超发
        rows = [dict(r) for r in c.execute(
            "SELECT * FROM prizes WHERE chat_id=? ORDER BY sort,id", (chat_id,)).fetchall()]
        prize = pick_prize(rows)
        if not prize:
            return None, -1, "奖品已抽完"
        if prize["stock"] > 0:
            c.execute("UPDATE prizes SET stock=stock-1 WHERE id=? AND stock>0", (prize["id"],))
            if c.execute("SELECT changes() n").fetchone()["n"] == 0:
                return None, -1, "奖品已抽完，请重试"
        name = user.get("username") or user.get("first_name") or str(user["id"])
        c.execute(
            "INSERT INTO draws(chat_id,user_id,username,prize_name,created_at) VALUES(?,?,?,?,?)",
            (chat_id, user["id"], name,
             prize["name"] + (f" · {prize['item']}" if prize.get("item") else ""),
             int(time.time())),
        )
        idx = next(i for i, p in enumerate(prizes) if p["id"] == prize["id"])
        return prize, idx, ""


# ---------------------------------------------------------------- initData 校验
def validate_init_data(init_data, token, max_age=86400):
    """校验 Mini App initData 签名，返回 user dict 或 None。"""
    if not init_data or not token:
        return None
    fields = dict(urllib.parse.parse_qsl(init_data, keep_blank_values=True))
    got_hash = fields.pop("hash", "")
    if not got_hash or "user" not in fields:
        return None
    check = "\n".join(f"{k}={fields[k]}" for k in sorted(fields))
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    calc = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(calc, got_hash):
        return None
    if max_age and time.time() - int(fields.get("auth_date", 0)) > max_age:
        return None
    try:
        user = json.loads(fields["user"])
    except (ValueError, TypeError):
        return None
    return user if user.get("id") else None


# ---------------------------------------------------------------- 指定频道
def normalize_required(raw):
    """把管理员填的 @频道名 / t.me 链接 / -100 数字 ID 规范化。返回 (chat_ref, link) 或 ('','')。"""
    raw = (raw or "").strip()
    if not raw:
        return "", ""
    m = re.search(r"(?:t\.me/|@)([A-Za-z][A-Za-z0-9_]{3,31})", raw)
    if m:
        name = m.group(1)
        return f"@{name}", f"https://t.me/{name}"
    if re.fullmatch(r"-?\d+", raw):
        return raw, ""
    return None, None  # 格式不对


# ---------------------------------------------------------------- HTTP API
class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):  # 静默
        pass

    def send_json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def read_json(self):
        try:
            n = int(self.headers.get("Content-Length", 0))
            return json.loads(self.rfile.read(n).decode() or "{}")
        except Exception:  # noqa: BLE001
            return {}

    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        if path in ("/", "/index.html"):
            return self.serve_file(BASE / "web" / "index.html", "text/html; charset=utf-8")
        if path == "/api/poster":
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            try:
                cid = int((qs.get("chat_id") or [""])[0])
            except ValueError:
                return self.send_json({"error": "bad chat_id"}, 400)
            data, mime = get_poster(cid)
            if not data:
                return self.send_json({"error": "no custom poster"}, 404)
            self.send_response(200)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "public, max-age=300")
            self.end_headers()
            self.wfile.write(data)
            return
        if path == "/healthz":
            return self.send_json({"ok": True, "bot": bot_username()})
        self.send_json({"error": "not found"}, 404)

    def serve_file(self, fp, ctype):
        if not fp.exists():
            return self.send_json({"error": "missing file"}, 404)
        body = fp.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def auth(self, data):
        user = validate_init_data(data.get("initData", ""), BOT_TOKEN)
        chat_id = data.get("chat_id")
        try:
            chat_id = int(chat_id)
        except (TypeError, ValueError):
            chat_id = None
        return user, chat_id

    def gate(self, group, chat_id, user_id):
        """返回 (is_member, is_admin, required_ok)。"""
        st = member_status(chat_id, user_id)
        is_member = st in MEMBER_STATUSES
        is_admin = st in ADMIN_STATUSES
        required_ok = True
        if group.get("required_chat"):
            rst = member_status(group["required_chat"], user_id)
            required_ok = rst in MEMBER_STATUSES
        return is_member, is_admin, required_ok

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        data = self.read_json()
        user, chat_id = self.auth(data)
        if not user or not chat_id:
            return self.send_json({"error": "身份校验失败，请从 Telegram 机器人里打开"}, 401)
        group = ensure_group(chat_id)
        is_member, is_admin, required_ok = self.gate(group, chat_id, user["id"])

        if path == "/api/state":
            total, records = my_draws(chat_id, user["id"])
            left = None if not group["draws_per_user"] else max(0, group["draws_per_user"] - total)
            return self.send_json({
                "group": {k: group[k] for k in (
                    "chat_id", "title", "campaign_title", "enabled", "draws_per_user",
                    "show_poster", "required_chat", "required_title", "required_link", "announce_wins", "deadline")},
                "prizes": [{"name": p["name"], "item": p.get("item") or "", "weight": p["weight"], "stock": p["stock"]}
                           for p in get_prizes(chat_id)],
                "is_member": is_member, "is_admin": is_admin, "required_ok": required_ok,
                "remaining": left, "my_records": records,
                "winners": recent_winners(chat_id),
                "bot_username": bot_username(),
                "poster_url": (f"/api/poster?chat_id={chat_id}&v={len(get_poster(chat_id)[0] or b'')}"
                               if get_poster(chat_id)[0] else ""),
            })

        if path == "/api/draw":
            if not is_member:
                return self.send_json({"error": "你不在这个群里，不能抽奖"}, 403)
            if not required_ok:
                return self.send_json(
                    {"error": f"请先加入指定频道 {group['required_chat']} 后再抽奖"}, 403)
            prize, idx, err = do_draw(chat_id, user)
            if err:
                return self.send_json({"error": err}, 400)
            threading.Thread(target=notify_win, args=(chat_id, group, user, prize),
                             daemon=True).start()
            total, _ = my_draws(chat_id, user["id"])
            left = None if not group["draws_per_user"] else max(0, group["draws_per_user"] - total)
            return self.send_json({"prize": prize["name"], "item": prize.get("item") or "",
                                   "index": idx, "remaining": left})

        if path == "/api/admin/save":
            if not is_admin:
                return self.send_json({"error": "只有本群管理员才能改设置"}, 403)
            return self.admin_save(chat_id, data, user)

        if path == "/api/admin/poster":
            if not is_admin:
                return self.send_json({"error": "只有本群管理员才能上传海报"}, 403)
            try:
                raw = base64.b64decode(data.get("image_base64", ""), validate=True)
            except Exception:
                return self.send_json({"error": "图片数据不对"}, 400)
            if not raw or len(raw) > 2 * 1024 * 1024:
                return self.send_json({"error": "图片太大了，请控制在 2MB 以内"}, 400)
            mime = sniff_image(raw)
            if not mime:
                return self.send_json({"error": "只支持 JPG / PNG / WebP 图片"}, 400)
            save_poster(chat_id, raw, mime)
            return self.send_json({"ok": True, "poster_url": f"/api/poster?chat_id={chat_id}&v={len(raw)}"})

        if path == "/api/admin/poster/reset":
            if not is_admin:
                return self.send_json({"error": "只有本群管理员才能改海报"}, 403)
            save_poster(chat_id, None, "")
            return self.send_json({"ok": True})

        if path == "/api/admin/announce":
            if not is_admin:
                return self.send_json({"error": "只有本群管理员才能发开奖通知"}, 403)
            with _db_lock, db() as c:
                c.execute("UPDATE groups SET publisher_id=? WHERE chat_id=?", (user["id"], chat_id))
            msg = send_lottery_card(chat_id, group.get("title", ""),
                                    announce_text=str(data.get("text", ""))[:500], pin=True)
            if not msg:
                return self.send_json({"error": "发送失败，看服务器日志 [tg] 报错"}, 502)
            return self.send_json({"ok": True})

        if path == "/api/admin/reset":
            if not is_admin:
                return self.send_json({"error": "只有本群管理员才能重置"}, 403)
            with _db_lock, db() as c:
                c.execute("DELETE FROM draws WHERE chat_id=?", (chat_id,))
                c.execute("UPDATE prizes SET stock=initial_stock WHERE chat_id=?", (chat_id,))
            return self.send_json({"ok": True})

        self.send_json({"error": "not found"}, 404)

    def admin_save(self, chat_id, data, user=None):
        cfg = data.get("config") or {}
        prizes = cfg.get("prizes") or []
        if not (2 <= len(prizes) <= 12):
            return self.send_json({"error": "奖品数量要在 2–12 个之间"}, 400)
        clean = []
        for p in prizes:
            name = str(p.get("name", "")).strip()[:30]
            if not name:
                return self.send_json({"error": "奖品名不能为空"}, 400)
            try:
                weight = max(0.0, float(p.get("weight", 0)))
                stock = int(p.get("stock", -1))
            except (TypeError, ValueError):
                return self.send_json({"error": "权重和库存要填数字"}, 400)
            clean.append({"name": name, "item": str(p.get("item", "")).strip()[:60],
                          "weight": weight, "stock": max(-1, stock)})
        if all(p["weight"] == 0 for p in clean):
            return self.send_json({"error": "权重不能全是 0"}, 400)

        required_chat, required_link = normalize_required(cfg.get("required_chat", ""))
        if required_chat is None:
            return self.send_json({"error": "指定频道格式不对，填 @频道名 或 t.me 链接或 -100 开头的 ID"}, 400)
        required_title, warn = "", ""
        if required_chat:
            chat = tg("getChat", {"chat_id": required_chat}, timeout=10)
            if chat:
                required_title = chat.get("title", "")
                if chat.get("username"):
                    required_link = f"https://t.me/{chat['username']}"
            else:
                warn = "已保存，但机器人暂时查不到这个频道：请把机器人设为该频道管理员，否则无法验证成员。"

        try:
            draws = min(999, max(0, int(cfg.get("draws_per_user", 3))))
        except (TypeError, ValueError):
            draws = 3
        try:
            deadline = max(0, int(cfg.get("deadline", 0) or 0))
        except (TypeError, ValueError):
            deadline = 0
        with _db_lock, db() as c:
            c.execute(
                "UPDATE groups SET campaign_title=?,enabled=?,draws_per_user=?,show_poster=?,"
                "required_chat=?,required_title=?,required_link=?,announce_wins=?,deadline=?,ended_notified=? WHERE chat_id=?",
                (str(cfg.get("campaign_title", "🎡 转盘抽奖")).strip()[:40] or "🎡 转盘抽奖",
                 1 if cfg.get("enabled", True) else 0, draws,
                 1 if cfg.get("show_poster", True) else 0,
                 required_chat, required_title, required_link,
                 1 if cfg.get("announce_wins", True) else 0, deadline,
                 0 if deadline > int(time.time()) else 1, chat_id),
            )
            if user and user.get("id"):
                c.execute("UPDATE groups SET publisher_id=? WHERE chat_id=? AND publisher_id=0",
                          (user["id"], chat_id))
            c.execute("DELETE FROM prizes WHERE chat_id=?", (chat_id,))
            for i, p in enumerate(clean):
                c.execute(
                    "INSERT INTO prizes(chat_id,name,item,weight,stock,initial_stock,sort) VALUES(?,?,?,?,?,?,?)",
                    (chat_id, p["name"], p["item"], p["weight"], p["stock"], p["stock"], i),
                )
        return self.send_json({"ok": True, "warning": warn})


# ---------------------------------------------------------------- 机器人轮询
def miniapp_url(chat_id):
    return f"{PUBLIC_URL}/?chat_id={chat_id}"


def send_lottery_card(chat_id, title="", announce_text="", pin=False):
    ensure_group(chat_id, title)
    if not PUBLIC_URL:
        tg("sendMessage", {"chat_id": chat_id,
                           "text": "抽奖页地址还没配置（服务器 .env 里的 PUBLIC_URL），请联系机器人管理员。"})
        return
    # 群里不能用 web_app 按钮，必须用 t.me/<bot>/<app>?startapp=<chat_id> 直达链接
    # （应用需先在 BotFather 用 /newapp 注册，URL 填 PUBLIC_URL）
    if MINI_APP_NAME:
        link = f"https://t.me/{bot_username()}/{MINI_APP_NAME}?startapp={chat_id}"
    else:
        # 主 Mini App（BotFather 里 Enable Mini App 并填 URL）直达链接
        link = f"https://t.me/{bot_username()}?startapp={chat_id}"
    button = {"text": "🎁 打开转盘抽奖", "url": link}
    group = ensure_group(chat_id, title)
    prizes = get_prizes(chat_id)
    prize_lines = "\n".join(
        f"• {p['name']}" + (f"：{p['item']}" if p.get("item") else "")
        for p in prizes if not is_no_win(p["name"]))
    text = announce_text.strip() or f"📣 {group.get('campaign_title') or '转盘抽奖'} 开始啦！"
    if prize_lines:
        text += f"\n\n🎁 本期奖品：\n{prize_lines}"
    if group.get("required_chat"):
        text += f"\n\n⚠️ 抽奖前请先加入 {group['required_chat']}"
    if group.get("deadline"):
        import datetime as _dt
        text += "\n\n⏰ 截止时间：" + _dt.datetime.fromtimestamp(
            group["deadline"], _dt.timezone(_dt.timedelta(hours=8))).strftime("%Y-%m-%d %H:%M") + "（北京时间）"
    text += "\n\n👇 点下面按钮打开抽奖页，手快有手慢无！"
    msg = tg("sendMessage", {
        "chat_id": chat_id, "text": text,
        "reply_markup": {"inline_keyboard": [[button]]},
    })
    if pin and msg and msg.get("message_id"):
        tg("pinChatMessage", {"chat_id": chat_id, "message_id": msg["message_id"],
                              "disable_notification": False}, timeout=10)
    return msg


def handle_update(upd):
    # 机器人被拉进群
    mcm = upd.get("my_chat_member")
    if mcm:
        chat = mcm.get("chat", {})
        new_status = (mcm.get("new_chat_member") or {}).get("status", "")
        if chat.get("type") in ("group", "supergroup") and new_status in MEMBER_STATUSES:
            ensure_group(chat["id"], chat.get("title", ""))
            tg("sendMessage", {
                "chat_id": chat["id"],
                "text": "大家好，我是转盘抽奖机器人 🎡\n"
                        "管理员发 /lottery 即可开启本群抽奖；\n"
                        "每个群的奖品、次数、指定必加频道都独立设置，互不冲突。",
            })
        return

    msg = upd.get("message") or {}
    text = (msg.get("text") or "").strip()
    chat = msg.get("chat") or {}
    if not text or not chat.get("id"):
        return
    cmd = text.split()[0].split("@")[0].lower()
    chat_id, chat_type = chat["id"], chat.get("type", "")

    if chat_type == "private":
        if cmd in ("/start", "/help"):
            name = bot_username()
            tg("sendMessage", {
                "chat_id": chat_id,
                "text": "🎡 我是转盘抽奖机器人，谁都可以邀请我到自己的群里办抽奖。\n\n"
                        "用法：\n1. 点下面按钮把我加进你的群（建议设为管理员）\n"
                        "2. 在群里发 /lottery 开启抽奖\n"
                        "3. 群管理员打开抽奖页即可改奖品、每人次数，"
                        "还可以设置「必须先加入的指定频道」\n\n"
                        "每个群配置独立，多群同时办活动互不冲突。",
                "reply_markup": {"inline_keyboard": [[
                    {"text": "➕ 把我加进群组",
                     "url": f"https://t.me/{name}?startgroup=true"}
                ]]},
            })
        return

    if chat_type in ("group", "supergroup"):
        if cmd in ("/lottery", "/抽奖", "/setup", "/设置", "/start"):
            send_lottery_card(chat_id, chat.get("title", ""))
        elif cmd in ("/announce", "/通知", "/开奖"):
            sender = (msg.get("from") or {}).get("id")
            member = tg("getChatMember", {"chat_id": chat_id, "user_id": sender}, timeout=10) or {}
            if member.get("status") in ("creator", "administrator"):
                with _db_lock, db() as c:
                    c.execute("UPDATE groups SET publisher_id=? WHERE chat_id=?", (sender, chat_id))
                extra = text.split(None, 1)[1] if len(text.split(None, 1)) > 1 else ""
                send_lottery_card(chat_id, chat.get("title", ""), announce_text=extra, pin=True)
            else:
                tg("sendMessage", {"chat_id": chat_id, "text": "只有管理员才能发开奖通知。"})
        elif cmd == "/help":
            tg("sendMessage", {"chat_id": chat_id,
                               "text": "发 /lottery 开启抽奖；管理员打开抽奖页可改奖品和指定必加频道。"})


def deadline_loop():
    """到截止时间自动在群里发结束公告 + 中奖名单（每群只发一次）。"""
    while True:
        try:
            now = int(time.time())
            with db() as c:
                rows = [dict(r) for r in c.execute(
                    "SELECT * FROM groups WHERE deadline>0 AND deadline<=? AND ended_notified=0",
                    (now,)).fetchall()]
            for g in rows:
                winners = recent_winners(g["chat_id"], limit=50)
                lines = "\n".join(f"• @{w['username']} — {w['prize_name']}" for w in winners)
                text = f"🏁 {g.get('campaign_title') or '转盘抽奖'} 已截止，感谢大家参与！"
                text += f"\n\n🏆 中奖名单：\n{lines}" if lines else "\n\n本期无人中奖。"
                text += "\n\n请中奖人联系管理员发奖。"
                tg("sendMessage", {"chat_id": g["chat_id"], "text": text})
                with _db_lock, db() as c:
                    c.execute("UPDATE groups SET ended_notified=1 WHERE chat_id=?", (g["chat_id"],))
        except Exception as e:  # noqa: BLE001
            print(f"[deadline] failed: {e}", flush=True)
        time.sleep(30)


def poll_loop():
    if not BOT_TOKEN:
        print("[bot] 未配置 BOT_TOKEN，只启动网页服务", flush=True)
        return
    tg("deleteWebhook", {"drop_pending_updates": False}, timeout=10)
    tg("setMyCommands", {"commands": [
        {"command": "lottery", "description": "开启本群转盘抽奖"},
        {"command": "announce", "description": "管理员发开奖通知并置顶"},
        {"command": "help", "description": "使用说明"},
    ]}, timeout=10)
    print(f"[bot] @{bot_username()} 开始轮询", flush=True)
    offset = 0
    while True:
        try:
            updates = tg("getUpdates", {
                "offset": offset, "timeout": 30,
                "allowed_updates": ["message", "my_chat_member"],
            }, timeout=40) or []
            for upd in updates:
                offset = max(offset, upd.get("update_id", 0) + 1)
                try:
                    handle_update(upd)
                except Exception as e:  # noqa: BLE001
                    print(f"[bot] handle update failed: {e}", flush=True)
        except Exception as e:  # noqa: BLE001
            print(f"[bot] poll failed: {e}", flush=True)
            time.sleep(3)


def main():
    init_db()
    threading.Thread(target=poll_loop, daemon=True).start()
    threading.Thread(target=deadline_loop, daemon=True).start()
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print(f"[web] http://0.0.0.0:{PORT}  PUBLIC_URL={PUBLIC_URL or '(未配置)'}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
