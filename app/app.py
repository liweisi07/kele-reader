#!/usr/bin/env python3
"""可乐阅读 kele-reader：飞牛 FnOS 原生电子书/漫画阅读应用。

书架 + 阅读器，跑在 NAS 上，手机/电脑用浏览器在局域网内打开。
支持 PDF（漫画主力）、EPUB、TXT、AZW3 四种格式，**不设文件大小
上限**：大文件靠 HTTP Range 流式读取，浏览器只拉需要的部分，
不会把整个文件读进内存。

  * PDF：浏览器端 PDF.js 渲染，竖向连续滚动、按需渲染页面。
  * EPUB：服务端解包成一页可滚动的 HTML（与 AZW3 同一套路），
    浏览器只拉当前看的部分；99 MB 的大 EPUB 也不用先下载整本，
    打开即看。图片懒加载。
  * TXT：按 Range 分块拉取，客户端分页。
  * AZW3：服务端用 vendored 的 `mobi` 包（KindleUnpack 的 fork，
    GPL-3.0，见 app/vendor/mobi-LICENSE）解包成 EPUB/HTML，再拼
    成一页可滚动的 HTML 给阅读器里的 iframe；带 DRM 的打不开，
    会明确报错。
  * 阅读进度存在本机 data/progress.json，换设备打开同一本书
    也能接着看；封面：EPUB 用内嵌封面，PDF 由浏览器渲染第 1 页
    后回传缓存，其余用标题色块。
  * 账号密码：默认 admin/admin，首次运行即写入加盐哈希；
    设置页可改账号密码，登录后用 HttpOnly 会话 cookie 保持
    30 天，未登录打不开任何页面与接口。
  * 两步验证：设置页可开 TOTP（验证器 App + 6 位验证码，另有 10 个
    一次性恢复码）；开了之后登录要账号密码加验证码。
  * PWA：manifest + service worker，手机浏览器“添加到主屏幕”
    后可全屏打开，像原生应用一样。

只用 Python 标准库（AZW3 解包用的 mobi 包已随应用一起打包）。
设置页与阅读页只应在局域网内访问，不要把端口映射到公网。
"""

import base64
import hashlib
import hmac
import html
import io
import json
import os
import posixpath
import re
import secrets
import shutil
import ssl
import struct
import sys
import threading
import time
import urllib.parse
import warnings
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

warnings.filterwarnings("ignore", category=DeprecationWarning)

APP_DIR = os.path.dirname(os.path.abspath(__file__))
VENDOR_DIR = os.path.join(APP_DIR, "vendor")
STATIC_DIR = os.path.join(APP_DIR, "static")
sys.path.insert(0, VENDOR_DIR)
sys.path.insert(0, APP_DIR)

VERSION = "1.0.15"
APPNAME = "kele-reader"
DEFAULT_PORT = 18090
DEFAULT_HTTPS_PORT = 18093
SESSION_COOKIE = "kele_session"
SESSION_TTL = 30 * 24 * 3600  # 会话有效期 30 天
DEFAULT_USERNAME = "admin"
DEFAULT_PASSWORD = "admin"
BOOK_EXTS = {".pdf": "pdf", ".epub": "epub", ".txt": "txt",
              ".azw3": "azw3", ".mobi": "mobi", ".azw": "mobi"}
# 图片文件夹当一本漫画：一整个文件夹的散图（JPG/PNG/GIF/WebP），
# 文件夹名就是书名，第一张图是封面，按文件名自然排序翻页。
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".gif", ".webp"}
CONTENT_TYPES = {
    "pdf": "application/pdf",
    "epub": "application/epub+zip",
    "txt": "text/plain; charset=utf-8",
    "azw3": "application/vnd.amazon.mobi8-ebook",
    "mobi": "application/x-mobipocket-ebook",
}
MAX_JSON_BODY = 64 * 1024
MAX_COVER_BODY = 2 * 1024 * 1024
SCAN_TTL = 300  # 书库扫描缓存 5 分钟，改动用“重新扫描”


# --------------------------------------------------------------------------
# Paths / environment
# --------------------------------------------------------------------------

def resolve_data_dir():
    for key in ("KELE_DATA_DIR", "TRIM_PKGVAR"):
        value = os.environ.get(key)
        if value:
            return value
    return os.path.join(APP_DIR, "data")


DATA_DIR = resolve_data_dir()
CONFIG_PATH = os.path.join(DATA_DIR, "config.json")
PROGRESS_PATH = os.path.join(DATA_DIR, "progress.json")
SESSIONS_PATH = os.path.join(DATA_DIR, "sessions.json")
# HTTPS 默认证书位置：应用数据目录下的 tls/cert.pem 与 tls/key.pem。
DEFAULT_TLS_CERT = os.path.join(DATA_DIR, "tls", "cert.pem")
DEFAULT_TLS_KEY = os.path.join(DATA_DIR, "tls", "key.pem")
COVERS_DIR = os.path.join(DATA_DIR, "covers")
AZW3_DIR = os.path.join(DATA_DIR, "azw3")
EPUB_DIR = os.path.join(DATA_DIR, "epub")
EPUB_DIR = os.path.join(DATA_DIR, "epub")


def resolve_port():
    for key in ("KELE_PORT", "wizard_port", "TRIM_SERVICE_PORT"):
        value = os.environ.get(key)
        if value:
            try:
                port = int(value)
            except (TypeError, ValueError):
                continue
            if 1 <= port <= 65535:
                return port
    return DEFAULT_PORT


# --------------------------------------------------------------------------
# Config / progress (atomic JSON files in the data dir)
# --------------------------------------------------------------------------

_config_lock = threading.Lock()
_config = {"book_folder": "",
           "https_port": DEFAULT_HTTPS_PORT,
           "tls_cert": DEFAULT_TLS_CERT,
           "tls_key": DEFAULT_TLS_KEY}

_progress_lock = threading.Lock()
_progress = {"books": {}}


def _atomic_write(path, data_bytes):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "wb") as fh:
        fh.write(data_bytes)
    os.replace(tmp, path)


def load_config():
    global _config
    existed = os.path.isfile(CONFIG_PATH)
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            if isinstance(data.get("book_folder"), str):
                with _config_lock:
                    _config["book_folder"] = data["book_folder"].strip()
            port = data.get("https_port")
            if isinstance(port, str):
                try:
                    port = int(port.strip())
                except ValueError:
                    port = None
            if isinstance(port, int) and 1 <= port <= 65535:
                with _config_lock:
                    _config["https_port"] = port
            for key in ("tls_cert", "tls_key"):
                if isinstance(data.get(key), str) and data[key].strip():
                    with _config_lock:
                        _config[key] = data[key].strip()
            if _valid_auth(data.get("auth")):
                with _config_lock:
                    _config["auth"] = data["auth"]
                    # 旧版 auth 没有 2FA 字段：补默认（未启用、无恢复码）。
                    _config["auth"].setdefault("totp_secret", "")
                    _config["auth"].setdefault("recovery_codes", [])
    except (OSError, ValueError):
        pass
    if not existed and not _config.get("book_folder"):
        # First run: seed the book folder from the install wizard.
        folder = (os.environ.get("wizard_book_folder") or "").strip()
        if folder:
            canonical, verr = validate_book_folder(folder)
            if verr:
                print("wizard book folder ignored (%s): %s"
                      % (folder, verr))
            else:
                with _config_lock:
                    _config["book_folder"] = canonical
                save_config()
    # 首启或从旧版（无 auth 段）升级：建默认 admin/admin 并存盘。
    _ensure_auth()


def save_config():
    with _config_lock:
        payload = json.dumps(_config, ensure_ascii=False, indent=2)
    _atomic_write(CONFIG_PATH, payload.encode("utf-8"))


def get_config_copy():
    with _config_lock:
        return dict(_config)


# --------------------------------------------------------------------------
# HTTPS 监听口（1.0.11）：局域网继续走 HTTP，远程走新增的 HTTPS 口。
# 证书默认放数据目录 tls/cert.pem + tls/key.pem；启动时两个文件都
# 存在且能正常加载才起 HTTPS，否则只起 HTTP，绝不因此崩掉。
# --------------------------------------------------------------------------

def _https_port(cfg):
    port = cfg.get("https_port")
    if isinstance(port, str):
        try:
            port = int(port.strip())
        except ValueError:
            port = None
    if isinstance(port, int) and 1 <= port <= 65535:
        return port
    return DEFAULT_HTTPS_PORT


def _tls_paths(cfg):
    def _one(value, default):
        if isinstance(value, str) and value.strip():
            return value.strip()
        return default
    return (_one(cfg.get("tls_cert"), DEFAULT_TLS_CERT),
            _one(cfg.get("tls_key"), DEFAULT_TLS_KEY))


def validate_tls_path(path):
    """证书/密钥路径宽松校验：须是绝对路径，在 /vol* 卷下或应用数据
    目录下、且文件存在。空表示用默认。返回 (canonical, error)。"""
    path = path.strip() if isinstance(path, str) else ""
    if not path:
        return "", ""
    if not os.path.isabs(path):
        return "", "证书路径须是绝对路径"
    real = os.path.realpath(path)
    data_real = os.path.realpath(DATA_DIR)
    under_vol = re.match(r"^/vol\d+(/|$)", real) is not None
    under_data = real == data_real or real.startswith(data_real + os.sep)
    if not (under_vol or under_data):
        return "", "证书须放在 NAS 存储卷（/vol*）或应用数据目录下"
    if not os.path.isfile(real):
        return "", "证书文件不存在：%s" % path
    return real, ""


def load_tls_context(cfg=None, http_port=None):
    """加载 TLS 证书；成功返回 (context, "")，失败返回 (None, 中文原因)。"""
    cfg = cfg if cfg is not None else get_config_copy()
    if http_port is None:
        http_port = resolve_port()
    if _https_port(cfg) == http_port:
        return None, "HTTPS 端口不能与 HTTP 端口相同"
    cert, key = _tls_paths(cfg)
    if not os.path.isfile(cert):
        return None, "证书文件不存在：%s" % cert
    if not os.path.isfile(key):
        return None, "密钥文件不存在：%s" % key
    try:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(cert, key)
    except (ssl.SSLError, OSError, ValueError) as exc:
        return None, "证书加载失败：%s" % exc
    return ctx, ""


def https_status(cfg=None):
    """GET /api/settings 里的 https 状态。"""
    cfg = cfg if cfg is not None else get_config_copy()
    ctx, error = load_tls_context(cfg)
    return {"enabled": ctx is not None,
            "port": _https_port(cfg),
            "error": error}


def start_https_server(http_port):
    """尝试在 HTTPS 口上再起一个监听服务（与 HTTP 共用 Handler）；
    成功返回 server，失败只记日志、返回 None，绝不影响 HTTP 服务。"""
    cfg = get_config_copy()
    port = _https_port(cfg)
    ctx, error = load_tls_context(cfg, http_port)
    if ctx is None:
        print("kele-reader %s: HTTPS 未启用：%s" % (VERSION, error),
              flush=True)
        return None
    try:
        server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    except OSError as exc:
        print("kele-reader %s: HTTPS 监听失败：%s" % (VERSION, exc),
              flush=True)
        return None
    server.daemon_threads = True
    server.socket = ctx.wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print("kele-reader %s https listening on 0.0.0.0:%d"
          % (VERSION, port), flush=True)
    return server


def load_progress():
    global _progress
    try:
        with open(PROGRESS_PATH, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict) and isinstance(data.get("books"), dict):
            with _progress_lock:
                _progress = data
    except (OSError, ValueError):
        pass


def save_progress():
    with _progress_lock:
        payload = json.dumps(_progress, ensure_ascii=False, indent=2)
    _atomic_write(PROGRESS_PATH, payload.encode("utf-8"))


def get_progress_copy():
    with _progress_lock:
        return json.loads(json.dumps(_progress, ensure_ascii=False))


def set_progress(book_id, loc, total):
    with _progress_lock:
        _progress.setdefault("books", {})[book_id] = {
            "loc": loc,
            "total": total,
            "updated": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
    save_progress()


# --------------------------------------------------------------------------
# 账号密码（加盐哈希存 config.json；会话 token 存 sessions.json）
# --------------------------------------------------------------------------

_sessions_lock = threading.Lock()
_sessions = {}  # token -> {"username": str, "expires": int}


def _hash_password(password, salt):
    return hashlib.sha256((salt + password).encode("utf-8")).hexdigest()


def _new_auth(username, password, totp_secret="", recovery_codes=None):
    salt = secrets.token_hex(16)
    return {"username": username, "salt": salt,
            "password_hash": _hash_password(password, salt),
            "totp_secret": totp_secret or "",
            "recovery_codes": list(recovery_codes or [])}


def _valid_auth(auth):
    return (isinstance(auth, dict)
            and isinstance(auth.get("username"), str)
            and bool(auth["username"])
            and isinstance(auth.get("salt"), str)
            and bool(auth["salt"])
            and isinstance(auth.get("password_hash"), str)
            and bool(auth["password_hash"]))


def get_auth():
    """当前账号配置；未配置时返回默认 admin/admin（内存态）。"""
    with _config_lock:
        auth = _config.get("auth")
    if _valid_auth(auth):
        return auth
    return _new_auth(DEFAULT_USERNAME, DEFAULT_PASSWORD)


def _ensure_auth():
    """保证 _config 里有一份有效的账号配置，不足则建默认并存盘。"""
    with _config_lock:
        dirty = not _valid_auth(_config.get("auth"))
        if dirty:
            _config["auth"] = _new_auth(DEFAULT_USERNAME, DEFAULT_PASSWORD)
    if dirty:
        save_config()


def verify_login(username, password):
    """比对账号与密码（哈希比对，防时序攻击）。"""
    if not isinstance(username, str) or not isinstance(password, str):
        return False
    auth = get_auth()
    if username != auth["username"]:
        return False
    expect = _hash_password(password, auth["salt"])
    return hmac.compare_digest(expect, auth["password_hash"])


def set_auth(username, password):
    """改账号密码：只动 config 的 auth 段，书库、进度与 2FA 不受影响。"""
    with _config_lock:
        old = _config.get("auth")
        totp_secret = (old.get("totp_secret") if isinstance(old, dict)
                       else "")
        recovery_codes = (old.get("recovery_codes")
                          if isinstance(old, dict) else [])
        _config["auth"] = _new_auth(
            username, password,
            totp_secret=totp_secret or "",
            recovery_codes=recovery_codes or [])
    save_config()


# --------------------------------------------------------------------------
# 两步验证 TOTP（RFC 6238，纯标准库）
# --------------------------------------------------------------------------

TOTP_STEP = 30
TOTP_DIGITS = 6
TOTP_WINDOW = 1  # 校验容差 ±1 步（防手机与 NAS 时钟差）
TOTP_ISSUER = "可乐阅读"
RECOVERY_CODE_COUNT = 10
# 启用流程的待确认密钥只放内存，不进 config，10 分钟过期。
_PENDING_TOTP = {"secret": "", "created": 0}
_PENDING_TOTP_TTL = 10 * 60


def _b32_decode(secret):
    """base32 解码（容忍小写与缺失的 = 填充）。"""
    if not isinstance(secret, str):
        raise ValueError("密钥无效")
    text = "".join(secret.split()).upper()
    text += "=" * (-len(text) % 8)
    return base64.b32decode(text)


def _totp_code(secret, when=None, digits=TOTP_DIGITS, step=TOTP_STEP):
    """RFC 6238：secret 是 base32 密钥，when 是秒级时间戳。"""
    if when is None:
        when = time.time()
    key = _b32_decode(secret)
    counter = int(when // step)
    msg = struct.pack(">Q", counter)
    digest = hmac.new(key, msg, hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    value = (struct.unpack(">I", digest[offset:offset + 4])[0]
             & 0x7FFFFFFF) % (10 ** digits)
    return "%0*d" % (digits, value)


def _totp_verify(secret, code, when=None, window=TOTP_WINDOW):
    """验证码 6 位数字，允许 ±window 步容差。"""
    if not isinstance(code, str):
        return False
    code = "".join(code.split())
    if len(code) != TOTP_DIGITS or not code.isdigit():
        return False
    if when is None:
        when = time.time()
    try:
        for delta in range(-window, window + 1):
            expect = _totp_code(secret, when + delta * TOTP_STEP)
            if hmac.compare_digest(expect, code):
                return True
    except (ValueError, TypeError):
        return False
    return False


def _new_totp_secret():
    """160 位随机密钥，base32（不带 = 填充，验证器 App 通用）。"""
    return base64.b32encode(secrets.token_bytes(20)).decode("ascii").rstrip("=")


def _totp_uri(username, secret):
    label = urllib.parse.quote("%s:%s" % (TOTP_ISSUER, username), safe="")
    issuer = urllib.parse.quote(TOTP_ISSUER, safe="")
    return ("otpauth://totp/%s?secret=%s&issuer=%s"
            % (label, secret, issuer))


def _new_recovery_codes():
    """10 个一次性恢复码：每码 8 位数字，显示成 1234-5678，存 sha256。"""
    codes = []
    stored = []
    for _ in range(RECOVERY_CODE_COUNT):
        raw = "%08d" % secrets.randbelow(10 ** 8)
        codes.append(raw[:4] + "-" + raw[4:])
        stored.append(hashlib.sha256(raw.encode("ascii")).hexdigest())
    return codes, stored


def _normalize_recovery_code(code):
    if not isinstance(code, str):
        return ""
    text = "".join(code.split()).replace("-", "")
    return text if len(text) == 8 and text.isdigit() else ""


def _recovery_code_valid(code):
    """恢复码是否在未用列表里（只查，不消耗）。"""
    raw = _normalize_recovery_code(code)
    if not raw:
        return False
    digest = hashlib.sha256(raw.encode("ascii")).hexdigest()
    with _config_lock:
        auth = _config.get("auth")
        if not isinstance(auth, dict):
            return False
        return digest in (auth.get("recovery_codes") or [])


def _consume_recovery_code(code):
    """恢复码有效则消耗（用完即删）并返回 True，否则 False。"""
    raw = _normalize_recovery_code(code)
    if not raw:
        return False
    digest = hashlib.sha256(raw.encode("ascii")).hexdigest()
    with _config_lock:
        auth = _config.get("auth")
        if not isinstance(auth, dict):
            return False
        stored = auth.get("recovery_codes") or []
        if digest not in stored:
            return False
        auth["recovery_codes"] = [c for c in stored if c != digest]
    save_config()
    return True


def _totp_enabled(auth=None):
    if auth is None:
        auth = get_auth()
    return bool(isinstance(auth, dict) and auth.get("totp_secret"))


def _totp_status(auth=None):
    if auth is None:
        auth = get_auth()
    enabled = _totp_enabled(auth)
    left = 0
    if enabled and isinstance(auth, dict):
        left = len(auth.get("recovery_codes") or [])
    return {"enabled": enabled, "recovery_codes_left": left}


def load_sessions():
    global _sessions
    try:
        with open(SESSIONS_PATH, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            now = int(time.time())
            with _sessions_lock:
                _sessions = {t: v for t, v in data.items()
                             if isinstance(v, dict)
                             and isinstance(v.get("expires"), int)
                             and v["expires"] > now
                             and isinstance(v.get("username"), str)}
    except (OSError, ValueError):
        pass


def save_sessions():
    with _sessions_lock:
        payload = json.dumps(_sessions, ensure_ascii=False, indent=2)
    _atomic_write(SESSIONS_PATH, payload.encode("utf-8"))


def create_session(username):
    token = secrets.token_hex(32)
    with _sessions_lock:
        _sessions[token] = {"username": username,
                            "expires": int(time.time()) + SESSION_TTL}
    save_sessions()
    return token


def validate_session(token):
    """有效返回账号名；无效或过期返回 None（过期顺手清掉）。"""
    if not token:
        return None
    expired = False
    with _sessions_lock:
        sess = _sessions.get(token)
        if not sess:
            return None
        if sess.get("expires", 0) <= int(time.time()):
            del _sessions[token]
            expired = True
        else:
            return sess.get("username")
    if expired:
        save_sessions()
    return None


def destroy_session(token):
    if not token:
        return
    with _sessions_lock:
        gone = _sessions.pop(token, None) is not None
    if gone:
        save_sessions()


def rename_session_user(token, username):
    """改账号后同步当前会话里记的账号名，否则下次再改密码时
    会话里的旧账号名与配置里的新账号名对不上。"""
    if not token:
        return
    changed = False
    with _sessions_lock:
        sess = _sessions.get(token)
        if sess and sess.get("username") != username:
            sess["username"] = username
            changed = True
    if changed:
        save_sessions()


def destroy_other_sessions(keep_token):
    """改密码后只保留当前会话，其它设备/浏览器要重新登录。"""
    with _sessions_lock:
        others = [t for t in _sessions if t != keep_token]
        for t in others:
            del _sessions[t]
    if others:
        save_sessions()


# --------------------------------------------------------------------------
# Library scan
# --------------------------------------------------------------------------

def book_id_for(rel_path):
    """Stable id from the path relative to the book folder."""
    return hashlib.sha1(rel_path.encode("utf-8")).hexdigest()[:16]


def _fmt_size(size):
    if size >= 1024 * 1024:
        return "%.1f MB" % (size / 1024.0 / 1024.0)
    if size >= 1024:
        return "%.0f KB" % (size / 1024.0)
    return "%d B" % size


def _natural_key(name):
    """Natural sort key: 001/002/010 按数字排，不按字典排
    （字典排会把 010 排到 002 前面）。"""
    parts = re.split(r"(\d+)", name)
    return [int(p) if p.isdigit() else p.lower() for p in parts]


def _epub_meta(path):
    """(title, author) from an EPUB's OPF; ('', '') on any failure."""
    try:
        with zipfile.ZipFile(path) as zf:
            names = zf.namelist()
            container = None
            for name in names:
                if name.lower().endswith("meta-inf/container.xml"):
                    container = name
                    break
            if not container:
                return "", ""
            import xml.etree.ElementTree as ET
            root = ET.fromstring(zf.read(container))
            ns = {"c": "urn:oasis:names:tc:opendocument:xmlns:container"}
            rootfile = root.find(".//c:rootfile", ns)
            if rootfile is None:
                return "", ""
            opf_path = rootfile.get("full-path")
            opf = ET.fromstring(zf.read(opf_path))
            dc = "{http://purl.org/dc/elements/1.1/}"
            title = ""
            author = ""
            title_el = opf.find(".//%stitle" % dc)
            if title_el is not None and title_el.text:
                title = title_el.text.strip()
            creator_el = opf.find(".//%screator" % dc)
            if creator_el is not None and creator_el.text:
                author = creator_el.text.strip()
            return title, author
    except Exception:  # noqa: BLE001 - metadata is best-effort
        return "", ""


def _cover_exists(book_id):
    for ext in (".jpg", ".png"):
        if os.path.isfile(os.path.join(COVERS_DIR, book_id + ext)):
            return True
    return False


_scan_lock = threading.Lock()
_scan_cache = {"folder": None, "at": 0.0, "books": [], "error": ""}
_epub_meta_cache = {}
_no_cover = set()

_VOL_RE = re.compile(r"^/vol[0-9]+$")


def validate_book_folder(folder):
    """Validate a library folder path (飞牛上架审核：路径校验）.

    Returns (canonical, error): canonical is the realpath to store
    ("" when unset), error is "" on success.

    Rules (developer.fnnas.com/docs/faq「有文件读写接口时要注意什么？」）:
    - 空表示未设置，允许；
    - 须是绝对路径，不含空字符；
    - 规范化后的真实路径（realpath 解析 .. 与符号链接）须位于
      实际存在的 /vol<N> 存储卷下，按完整目录边界判断
      （/volume-fake、/vol1/share-other、/vol1/share/../../etc
      均不通过；符号链接指到卷外也不通过）；
    - 须是已存在的文件夹。
    """
    folder = (folder or "").strip()
    if not folder:
        return "", ""
    if "\x00" in folder:
        return None, "路径不能包含空字符"
    if not folder.startswith("/"):
        return None, "请填写绝对路径，如 /vol1/1000/漫画"
    real = os.path.realpath(folder)
    parts = real.split("/")
    if len(parts) < 2 or not _VOL_RE.match("/" + parts[1]):
        return None, "书库文件夹须在 NAS 存储卷下，如 /vol1/1000/漫画"
    vol_root = "/" + parts[1]
    if not os.path.isdir(vol_root):
        return None, "存储卷不存在：%s" % vol_root
    if real != vol_root and not real.startswith(vol_root + "/"):
        return None, "书库文件夹须在 NAS 存储卷下，如 /vol1/1000/漫画"
    if not os.path.isdir(real):
        return None, "文件夹不存在：%s" % folder
    return real, ""


def _vol_root_of(real):
    """Return the /vol<N> root of a realpath, or None if not on a volume."""
    parts = real.split("/")
    if len(parts) < 2 or not _VOL_RE.match("/" + parts[1]):
        return None
    return "/" + parts[1]


def browse_dirs(path):
    """List subfolders for the settings folder picker (1.0.9).

    Returns {"ok": True, "path": canonical, "parent": parent or "",
             "entries": [{"name": str, "path": str}], "can_select": bool}
    or {"ok": False, "error": str}. Error "permission" means the app
    account cannot read that folder (the user must grant it read
    access in 飞牛文件管理 first).

    Rules: path "" lists the existing /vol<N> volumes; otherwise the
    realpath must be a directory under a /vol<N> volume (same
    boundary rule as validate_book_folder). Only subdirectories are
    listed, natural sort; symlinks pointing outside the volumes are
    skipped. can_select says whether the current folder passes
    validate_book_folder (i.e. can be saved as the library folder).
    """
    path = (path or "").strip()
    if not path:
        vols = sorted(
            ("/" + name for name in os.listdir("/")
             if _VOL_RE.match("/" + name)
             and os.path.isdir("/" + name)),
            key=_natural_key)
        return {"ok": True, "path": "", "parent": "",
                "entries": [{"name": os.path.basename(v), "path": v}
                            for v in vols],
                "can_select": False}
    if "\x00" in path:
        return {"ok": False, "error": "路径不能包含空字符"}
    if not path.startswith("/"):
        return {"ok": False, "error": "只能浏览 NAS 存储卷下的文件夹，如 /vol1/1000/漫画"}
    real = os.path.realpath(path)
    vol_root = _vol_root_of(real)
    if vol_root is None or not os.path.isdir(vol_root):
        return {"ok": False, "error": "只能浏览 NAS 存储卷下的文件夹，如 /vol1/1000/漫画"}
    if real != vol_root and not real.startswith(vol_root + "/"):
        return {"ok": False, "error": "只能浏览 NAS 存储卷下的文件夹，如 /vol1/1000/漫画"}
    if not os.path.isdir(real):
        return {"ok": False, "error": "文件夹不存在：%s" % path}
    try:
        items = list(os.scandir(real))
    except PermissionError:
        return {"ok": False, "error": "permission", "path": real}
    except OSError:
        return {"ok": False, "error": "打不开该文件夹：%s" % path}
    entries = []
    for item in items:
        try:
            if not item.is_dir(follow_symlinks=True):
                continue
        except OSError:
            continue
        if _vol_root_of(os.path.realpath(item.path)) is None:
            continue
        entries.append({"name": item.name, "path": item.path})
    entries.sort(key=lambda e: _natural_key(e["name"]))
    parent = os.path.dirname(real) if real != vol_root else ""
    _canonical, verr = validate_book_folder(real)
    return {"ok": True, "path": real, "parent": parent,
            "entries": entries, "can_select": verr == ""}


def scan_books(force=False):
    """Scan the book folder. Returns (books, error). Cached SCAN_TTL."""
    cfg = get_config_copy()
    folder = (cfg.get("book_folder") or "").strip()
    now = time.time()
    with _scan_lock:
        if (not force and _scan_cache["folder"] == folder
                and now - _scan_cache["at"] < SCAN_TTL):
            return list(_scan_cache["books"]), _scan_cache["error"]
    books = []
    error = ""
    if not folder:
        error = "未设置书库文件夹"
    else:
        canonical, verr = validate_book_folder(folder)
        if verr:
            error = verr
        else:
            folder = canonical
    if not error:
        try:
            os.listdir(folder)
        except OSError as exc:
            error = "书库文件夹打不开（%s）。请在飞牛文件管理里给 kele-reader 账号该文件夹的读取权限。" % exc
    if not error:
        for root, dirs, files in os.walk(folder):
            dirs[:] = sorted(d for d in dirs if not d.startswith("."))
            for name in sorted(files):
                if name.startswith("."):
                    continue
                ext = os.path.splitext(name)[1].lower()
                fmt = BOOK_EXTS.get(ext)
                if not fmt:
                    continue
                full = os.path.join(root, name)
                try:
                    st = os.stat(full)
                except OSError:
                    continue
                rel = os.path.relpath(full, folder)
                book_id = book_id_for(rel)
                title = os.path.splitext(name)[0]
                author = ""
                if fmt == "epub":
                    key = (full, st.st_mtime, st.st_size)
                    cached = _epub_meta_cache.get(key)
                    if cached is None:
                        cached = _epub_meta(full)
                        _epub_meta_cache[key] = cached
                    if cached[0]:
                        title = cached[0]
                    author = cached[1]
                books.append({
                    "id": book_id,
                    "title": title,
                    "author": author,
                    "format": fmt,
                    "size": st.st_size,
                    "size_text": _fmt_size(st.st_size),
                    "rel_path": rel.replace(os.sep, "/"),
                    "folder": os.path.dirname(rel).replace(os.sep, "/"),
                    "mtime": time.strftime(
                        "%Y-%m-%d %H:%M:%S",
                        time.localtime(st.st_mtime)),
                    "_path": full,
                })
            # 图片文件夹当一本漫画：文件夹里直接放的图片（不含子文件夹
            # 里的）按文件名自然排序成页；文件夹名就是书名。没有图片
            # 的文件夹不是书；符号链接指到书库外的图片不收（和 1.0.7
            # 的路径校验同一口径：只认卷内真实目标）。
            images = sorted(
                (n for n in files
                 if not n.startswith(".")
                 and os.path.splitext(n)[1].lower() in IMAGE_EXTS),
                key=_natural_key)
            pages = []
            total_size = 0
            latest_mtime = 0
            for name in images:
                full = os.path.join(root, name)
                real = os.path.realpath(full)
                if real != folder and not real.startswith(folder + os.sep):
                    continue
                try:
                    st = os.stat(full)
                except OSError:
                    continue
                pages.append(name)
                total_size += st.st_size
                latest_mtime = max(latest_mtime, st.st_mtime)
            if pages:
                rel_dir = os.path.relpath(root, folder)
                books.append({
                    "id": book_id_for(rel_dir),
                    "title": (os.path.basename(root.rstrip(os.sep))
                              or os.path.basename(folder)),
                    "author": "",
                    "format": "img",
                    "pages": len(pages),
                    "size": total_size,
                    "size_text": _fmt_size(total_size),
                    "rel_path": ("" if rel_dir == "."
                                 else rel_dir.replace(os.sep, "/")),
                    "folder": ("" if rel_dir == "." else
                               os.path.dirname(rel_dir)
                               .replace(os.sep, "/")),
                    "mtime": time.strftime(
                        "%Y-%m-%d %H:%M:%S",
                        time.localtime(latest_mtime)),
                    "_path": root,
                    "_pages": pages,
                })
        books.sort(key=lambda b: (b["folder"].lower(),
                                  b["title"].lower()))
    with _scan_lock:
        _scan_cache["folder"] = folder
        _scan_cache["at"] = now
        _scan_cache["books"] = books
        _scan_cache["error"] = error
    return list(books), error


def find_book(book_id):
    """Book dict (with _path) for an id, or None."""
    books, _err = scan_books()
    for book in books:
        if book["id"] == book_id:
            return book
    return None


def public_book(book):
    """Book dict safe to send to the client (no local path).

    cover_url is computed here (not at scan time) so a cover uploaded
    after the scan still shows up right away despite the scan cache.
    """
    out = {k: v for k, v in book.items() if not k.startswith("_")}
    # 图片书的封面就是第一页，不用等上传；其它格式只在已有封面文件
    # 时才给链接（EPUB 封面是首次请求 /api/cover/<id> 时才解出来的）。
    out["cover_url"] = ("/api/cover/%s" % book["id"]
                        if (_cover_exists(book["id"])
                            or book["format"] == "img") else None)
    return out


def imgbook_pages(book):
    """Page filenames for an img book, in scan (natural) order."""
    return list(book.get("_pages") or [])


def imgbook_page_path(book, idx):
    """Real path of page idx (0-based) of an img book, or None.

    Out of range, or a page whose real target escaped the book folder
    (e.g. a symlink swapped in after the scan), is refused.
    """
    pages = book.get("_pages") or []
    if not isinstance(idx, int) or isinstance(idx, bool):
        return None
    if idx < 0 or idx >= len(pages):
        return None
    full = os.path.join(book["_path"], pages[idx])
    real = os.path.realpath(full)
    base = os.path.realpath(book["_path"])
    if real != base and not real.startswith(base + os.sep):
        return None
    return full


def folder_status():
    """(readable, error) for the configured book folder."""
    cfg = get_config_copy()
    folder = (cfg.get("book_folder") or "").strip()
    if not folder:
        return False, "未设置书库文件夹"
    canonical, verr = validate_book_folder(folder)
    if verr:
        return False, verr
    try:
        os.listdir(canonical)
    except OSError as exc:
        return False, ("书库文件夹打不开（%s）。请在飞牛文件管理里给 "
                       "kele-reader 账号该文件夹的读取权限。" % exc)
    return True, ""


# --------------------------------------------------------------------------
# Covers (EPUB embedded cover, extracted lazily; PDF covers are uploaded
# by the browser after it renders page 1 with PDF.js)
# --------------------------------------------------------------------------

def _detect_image_ext(data):
    if data[:3] == b"\xff\xd8\xff":
        return ".jpg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    return None


def extract_epub_cover(book):
    """Extract an EPUB's embedded cover to the covers dir. Path or None."""
    key = (book["id"], book["_path"])
    if key in _no_cover:
        return None
    try:
        import xml.etree.ElementTree as ET
        with zipfile.ZipFile(book["_path"]) as zf:
            names = zf.namelist()
            container = None
            for name in names:
                if name.lower().endswith("meta-inf/container.xml"):
                    container = name
                    break
            if not container:
                _no_cover.add(key)
                return None
            root = ET.fromstring(zf.read(container))
            ns = {"c": "urn:oasis:names:tc:opendocument:xmlns:container"}
            rootfile = root.find(".//c:rootfile", ns)
            if rootfile is None:
                _no_cover.add(key)
                return None
            opf_path = rootfile.get("full-path")
            opf = ET.fromstring(zf.read(opf_path))
            opf_ns = "{http://www.idpf.org/2007/opf}"
            opf_dir = posixpath.dirname(opf_path)
            cover_id = None
            for meta in opf.findall(".//%smeta" % opf_ns):
                if meta.get("name") == "cover":
                    cover_id = meta.get("content")
                    break
            cover_href = None
            for item in opf.findall(".//%smanifest/%sitem" % (opf_ns, opf_ns)):
                props = (item.get("properties") or "").split()
                if item.get("id") == cover_id or "cover-image" in props:
                    cover_href = item.get("href")
                    break
            if not cover_href:
                _no_cover.add(key)
                return None
            member = posixpath.normpath(
                posixpath.join(opf_dir, cover_href)) if opf_dir else \
                posixpath.normpath(cover_href)
            if member.startswith(".."):
                _no_cover.add(key)
                return None
            data = zf.read(member)
            ext = _detect_image_ext(data)
            if not ext:
                _no_cover.add(key)
                return None
            os.makedirs(COVERS_DIR, exist_ok=True)
            out = os.path.join(COVERS_DIR, book["id"] + ext)
            _atomic_write(out, data)
            return out
    except Exception:  # noqa: BLE001 - no cover is not an error
        _no_cover.add(key)
        return None


def cover_path_for(book):
    for ext in (".jpg", ".png"):
        path = os.path.join(COVERS_DIR, book["id"] + ext)
        if os.path.isfile(path):
            return path
    if book["format"] == "img":
        # 图片书的封面就是第一页。
        pages = book.get("_pages") or []
        if pages:
            return os.path.join(book["_path"], pages[0])
        return None
    if book["format"] == "epub":
        return extract_epub_cover(book)
    return None


# --------------------------------------------------------------------------
# File serving with HTTP Range (the no-size-limit core: the browser only
# pulls the bytes it needs; a 300 MB PDF is never read whole)
# --------------------------------------------------------------------------

_RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")


def send_file_range(handler, path, content_type):
    """Serve path honoring a single Range request. 200 / 206 / 416."""
    try:
        size = os.path.getsize(path)
    except OSError:
        handler.send_error(404, "File not found")
        return
    range_hdr = (handler.headers.get("Range") or "").strip()
    start, end, status = 0, size - 1, 200
    if range_hdr:
        match = _RANGE_RE.match(range_hdr)
        if match:
            first, last = match.group(1), match.group(2)
            if first == "" and last != "":
                # Suffix range: last N bytes.
                start = max(0, size - int(last))
            elif first != "":
                start = int(first)
                end = int(last) if last != "" else size - 1
                if end >= size:
                    # RFC 7233: over-long end clamps to the last byte;
                    # only a start past EOF (or end < start) is 416.
                    end = size - 1
            if start >= size or end < start:
                handler.send_response(416)
                handler.send_header("Content-Range",
                                    "bytes */%d" % size)
                handler.send_header("Accept-Ranges", "bytes")
                handler.end_headers()
                return
            status = 206
    length = end - start + 1
    handler.send_response(status)
    handler.send_header("Content-Type", content_type)
    handler.send_header("Accept-Ranges", "bytes")
    handler.send_header("Content-Length", str(length))
    if status == 206:
        handler.send_header("Content-Range",
                            "bytes %d-%d/%d" % (start, end, size))
    handler.end_headers()
    if handler.command == "HEAD":
        return
    with open(path, "rb") as fh:
        fh.seek(start)
        remaining = length
        while remaining > 0:
            chunk = fh.read(min(65536, remaining))
            if not chunk:
                break
            try:
                handler.wfile.write(chunk)
            except (BrokenPipeError, ConnectionResetError):
                break
            remaining -= len(chunk)


def send_bytes(handler, data, content_type, status=200,
               extra_headers=None):
    handler.send_response(status)
    handler.send_header("Content-Type", content_type)
    handler.send_header("Content-Length", str(len(data)))
    for key, value in (extra_headers or []):
        handler.send_header(key, value)
    handler.end_headers()
    if handler.command != "HEAD":
        handler.wfile.write(data)


def send_json(handler, obj, status=200, extra_headers=None):
    data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    send_bytes(handler, data, "application/json; charset=utf-8",
               status, extra_headers)


def send_text(handler, text, content_type="text/html; charset=utf-8",
              status=200):
    send_bytes(handler, text.encode("utf-8"), content_type, status)


# --------------------------------------------------------------------------
# AZW3: extract with the vendored `mobi` package, then serve as one
# scrollable HTML page (KF8 -> EPUB -> concatenated chapters; MOBI7 ->
# the unpacked HTML with a <base> tag). Cached under data/azw3/<id>/.
# --------------------------------------------------------------------------

_azw3_lock = threading.Lock()
_epub_lock = threading.Lock()

RES_TYPES = {
    ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
    ".gif": "image/gif", ".svg": "image/svg+xml", ".webp": "image/webp",
    ".css": "text/css", ".html": "text/html; charset=utf-8",
    ".xhtml": "application/xhtml+xml; charset=utf-8",
    ".xml": "application/xml", ".ncx": "application/xml",
    ".ttf": "font/ttf", ".otf": "font/otf",
    ".woff": "font/woff", ".woff2": "font/woff2",
}

EPUB_BASE_CSS = (
    "html{font-size:18px}"
    "body{font-size:1rem;line-height:1.8;color:#262626;"
    "background:#f7f3ea;max-width:720px;margin:0 auto;"
    # 底部留白 180px：阅读器底部是两行固定工具栏（章节行+翻页行），
    # 没有这个留白，书的最后一屏会被工具栏盖住。
    "padding:16px 18px 180px;font-family:system-ui,-apple-system,"
    "\"PingFang SC\",\"Microsoft YaHei\",sans-serif}"
    # 漫画图必须完整显示：强制按宽度适配、保持宽高比，压过 EPUB 自带
    # 的定宽/定高/绝对定位样式（有些漫画 EPUB 会给 img 写死尺寸或
    # height:100%，导致图片被裁、只露出一截）。
    "img,svg{display:block;max-width:100%!important;"
    "height:auto!important;margin:0 auto}"
    "section,div{max-width:100%!important}"
    "h1,h2,h3{line-height:1.4}"
    "p{margin:.6em 0}"
    "a{color:#1677ff}"
    "table{border-collapse:collapse}"
    "td,th{border:1px solid #d9d9d9;padding:4px 8px}"
)

_ATTR_RE = re.compile(
    r"""((?:src|href|xlink:href)\s*=\s*)(["'])([^"']*)\2""")
_URL_RE = re.compile(r"""url\(\s*(["']?)([^"'\)]+)\1\s*\)""")
_LINK_RE = re.compile(r"<link\b[^>]*>", re.IGNORECASE)
_SCRIPT_RE = re.compile(
    r"<script\b[^>]*>.*?</script\s*>", re.IGNORECASE | re.DOTALL)
_HEAD_RE = re.compile(
    r"<head\b[^>]*>.*?</head\s*>", re.IGNORECASE | re.DOTALL)
_BODY_RE = re.compile(
    r"<body[^>]*>(.*)</body\s*>", re.IGNORECASE | re.DOTALL)


def _resolve_ref(base_dir, ref):
    """Resolve a relative ref against base_dir (posix, inside the book).

    Returns the normalized in-book path, or None for external links,
    anchors, absolute paths and escapes above the book root.
    """
    if not ref:
        return None
    low = ref.lower()
    if low.startswith(("#", "http:", "https:", "mailto:", "data:", "/")):
        return None
    joined = posixpath.normpath(posixpath.join(base_dir, ref))
    if joined.startswith("..") or joined == "..":
        return None
    return joined


def _res_url(book_id, in_book_path, url_prefix="/api/azw3"):
    return "%s/%s/res/%s" % (
        url_prefix, book_id, urllib.parse.quote(in_book_path))


def _rewrite_refs(text, base_dir, book_id, chapter_map=None,
                  url_prefix="/api/azw3"):
    """Rewrite src/href/xlink:href/url(...) in a chapter to res/ URLs.

    Internal links to another spine chapter become in-page anchors
    (``#kele-ch-<itemid>`` or the original ``#fragment``), so the
    concatenated page stays in one piece instead of navigating the
    reader away to a raw chapter file.

    ``url_prefix`` is the res/ API root: "/api/azw3" for the AZW3
    path, "/api/epub" for the server-side EPUB path.
    """
    chapter_map = chapter_map or {}

    def _split_ref(ref):
        if "#" in ref:
            base, frag = ref.split("#", 1)
            return base, frag
        return ref, None

    def _attr(match):
        prefix, quote, ref = match.group(1), match.group(2), match.group(3)
        attr = prefix.strip().split("=")[0].strip().lower()
        base, frag = _split_ref(ref)
        if not base:
            return match.group(0)
        target = _resolve_ref(base_dir, base)
        if target is None:
            return match.group(0)
        if attr == "href" and target in chapter_map:
            anchor = ("#" + frag) if frag else (
                "#" + chapter_map[target])
            return "%s%s%s%s" % (prefix, quote, anchor, quote)
        url = _res_url(book_id, target, url_prefix)
        if frag:
            url += "#" + frag
        return "%s%s%s%s" % (prefix, quote, url, quote)

    def _url(match):
        quote, ref = match.group(1), match.group(2)
        target = _resolve_ref(base_dir, ref)
        if target is None:
            return match.group(0)
        return "url(%s%s%s)" % (
            quote, _res_url(book_id, target, url_prefix), quote)

    text = _SCRIPT_RE.sub("", text)
    text = _LINK_RE.sub("", text)
    text = _ATTR_RE.sub(_attr, text)
    text = _URL_RE.sub(_url, text)
    return text


def _opf_info(epub_dir):
    """(opf_dir, manifest, spine, title) for an unzipped EPUB dir."""
    import xml.etree.ElementTree as ET
    with open(os.path.join(epub_dir, "META-INF", "container.xml"),
              "rb") as fh:
        container = ET.fromstring(fh.read())
    ns = {"c": "urn:oasis:names:tc:opendocument:xmlns:container"}
    rootfile = container.find(".//c:rootfile", ns)
    opf_rel = rootfile.get("full-path")
    with open(os.path.join(epub_dir, *opf_rel.split("/")), "rb") as fh:
        opf = ET.fromstring(fh.read())
    opf_ns = "{http://www.idpf.org/2007/opf}"
    manifest = {}
    for item in opf.findall(".//%smanifest/%sitem" % (opf_ns, opf_ns)):
        manifest[item.get("id")] = (item.get("href"),
                                     item.get("media-type"))
    spine = [ref.get("idref") for ref in
             opf.findall(".//%sspine/%sitemref" % (opf_ns, opf_ns))]
    title = ""
    dc = "{http://purl.org/dc/elements/1.1/}"
    title_el = opf.find(".//%stitle" % dc)
    if title_el is not None and title_el.text:
        title = title_el.text.strip()
    return posixpath.dirname(opf_rel), manifest, spine, title


def build_epub_html(epub_dir, out_path, book_id, url_prefix="/api/azw3"):
    """Concatenate an unzipped EPUB's spine into one HTML page.

    ``url_prefix`` is the res/ API root ("/api/azw3" for the AZW3
    path, "/api/epub" for the server-side EPUB path). Images get
    loading="lazy" so a big book does not fetch every picture up
    front — the browser only pulls what is scrolled into view.
    """
    opf_dir, manifest, spine, title = _opf_info(epub_dir)
    css_parts = []
    for _item_id, (href, mtype) in manifest.items():
        if mtype != "text/css":
            continue
        css_rel = posixpath.join(opf_dir, href) if opf_dir else href
        css_full = os.path.join(epub_dir, *css_rel.split("/"))
        try:
            with open(css_full, "r", encoding="utf-8",
                      errors="replace") as fh:
                css_text = fh.read()
        except OSError:
            continue
        css_dir = posixpath.dirname(css_rel)
        css_text = _rewrite_refs(css_text, css_dir, book_id,
                                 url_prefix=url_prefix)
        css_parts.append(css_text)
    sections = []
    chapter_map = {}
    for item_id in spine:
        entry = manifest.get(item_id)
        if not entry:
            continue
        href, mtype = entry
        if mtype not in ("application/xhtml+xml", "text/html"):
            continue
        chap_rel = posixpath.join(opf_dir, href) if opf_dir else href
        chapter_map[chap_rel] = "kele-ch-" + item_id
    for item_id in spine:
        entry = manifest.get(item_id)
        if not entry:
            continue
        href, mtype = entry
        if mtype not in ("application/xhtml+xml", "text/html"):
            continue
        chap_rel = posixpath.join(opf_dir, href) if opf_dir else href
        chap_full = os.path.join(epub_dir, *chap_rel.split("/"))
        try:
            with open(chap_full, "r", encoding="utf-8",
                      errors="replace") as fh:
                text = fh.read()
        except OSError:
            continue
        body_match = _BODY_RE.search(text)
        if body_match:
            inner = body_match.group(1)
        else:
            inner = _HEAD_RE.sub("", text)
        chap_dir = posixpath.dirname(chap_rel)
        inner = _rewrite_refs(inner, chap_dir, book_id,
                              chapter_map=chapter_map,
                              url_prefix=url_prefix)
        sections.append(
            '<section id="%s" data-chapter="%s">%s</section>'
            % (chapter_map[chap_rel], html.escape(item_id), inner))
    if not sections:
        raise RuntimeError("解包后没有找到可读章节，文件可能已损坏")
    # 基础样式放最后：EPUB 自带 CSS 在前，基础样式（含 !important 的
    # 图片适配规则）在后压过它，漫画图才不会被 EPUB 自带的定宽/定高裁掉。
    page = (
        "<!DOCTYPE html>\n<html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width, "
        "initial-scale=1\"><title>%s</title>"
        "<style>%s\n%s</style></head><body>%s</body></html>"
        % (html.escape(title), "\n".join(css_parts), EPUB_BASE_CSS,
           "\n".join(sections))
    )
    # Lazy-load images: a big book must not fetch every picture up front.
    page = re.sub(r"<img(?![^>]*\bloading\s*=)", '<img loading="lazy"',
                  page)
    with open(out_path, "w", encoding="utf-8") as fh:
        fh.write(page)


def _inject_base_meta(text, book_id, res_base):
    """Add viewport + <base> + reading CSS to unpacked MOBI7 HTML."""
    head = (
        "<meta name=\"viewport\" content=\"width=device-width, "
        "initial-scale=1\">"
        "<base href=\"/api/azw3/%s/res/%s\">"
        % (book_id, res_base)
    )
    style = (
        "<style>html{font-size:18px}body{font-size:1rem;line-height:1.8;"
        "max-width:720px;margin:0 auto;padding:16px 18px}"
        "img{max-width:100%%;height:auto}</style>"
    )
    match = re.search(r"<head[^>]*>", text, re.IGNORECASE)
    if match:
        pos = match.end()
        return text[:pos] + head + style + text[pos:]
    return head + style + text


def azw3_error_page(message):
    return (
        "<!DOCTYPE html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width, "
        "initial-scale=1\"><title>打不开</title>"
        "<style>body{font-family:system-ui,-apple-system,"
        "\"PingFang SC\",\"Microsoft YaHei\",sans-serif;max-width:560px;"
        "margin:40px auto;padding:0 20px;color:#262626;line-height:1.7}"
        "h1{font-size:18px}</style></head>"
        "<body data-azw3-error=\"1\"><h1>这本 AZW3 打不开</h1>"
        "<p>%s</p><p>带 DRM 的 Kindle 书需要先解除 DRM 才能读；"
        "也可以换成 EPUB 或 PDF 放进书库。</p></body></html>"
        % html.escape(message)
    )


def epub_error_page(message):
    return (
        "<!DOCTYPE html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width, "
        "initial-scale=1\"><title>打不开</title>"
        "<style>body{font-family:system-ui,-apple-system,"
        "\"PingFang SC\",\"Microsoft YaHei\",sans-serif;max-width:560px;"
        "margin:40px auto;padding:0 20px;color:#262626;line-height:1.7}"
        "h1{font-size:18px}</style></head>"
        "<body data-epub-error=\"1\"><h1>这本 EPUB 打不开</h1>"
        "<p>%s</p><p>文件可能已损坏；也可以换成 PDF 放进书库。</p>"
        "</body></html>"
        % html.escape(message)
    )


def ensure_epub(book):
    """Unzip an EPUB into data/epub/<id>/ (cached). Returns meta.

    This is what makes big EPUBs open fast: the browser only fetches
    the extracted HTML page plus the images it scrolls to, instead of
    downloading and unzipping the whole file up front (the old
    client-side epub.js path). Raises RuntimeError with a user-facing
    Chinese message when the file cannot be read.
    """
    with _epub_lock:
        cdir = os.path.join(EPUB_DIR, book["id"])
        meta_path = os.path.join(cdir, "meta.json")
        st = os.stat(book["_path"])
        meta = None
        try:
            with open(meta_path, "r", encoding="utf-8") as fh:
                meta = json.load(fh)
        except (OSError, ValueError):
            meta = None
        if (meta and meta.get("src_mtime") == st.st_mtime
                and meta.get("src_size") == st.st_size
                and os.path.isfile(os.path.join(cdir, "index.html"))):
            return meta
        shutil.rmtree(cdir, ignore_errors=True)
        os.makedirs(cdir, exist_ok=True)
        epub_dir = os.path.join(cdir, "epub")
        try:
            with zipfile.ZipFile(book["_path"]) as zf:
                zf.extractall(epub_dir)
        except Exception:  # noqa: BLE001 - bad zip
            shutil.rmtree(cdir, ignore_errors=True)
            raise RuntimeError("这本 EPUB 打不开（文件可能已损坏）")
        if not os.path.isfile(
                os.path.join(epub_dir, "META-INF", "container.xml")):
            shutil.rmtree(cdir, ignore_errors=True)
            raise RuntimeError("这不是有效的 EPUB 文件")
        try:
            build_epub_html(epub_dir, os.path.join(cdir, "index.html"),
                            book["id"], url_prefix="/api/epub")
        except Exception as exc:  # noqa: BLE001 - show readable page
            shutil.rmtree(cdir, ignore_errors=True)
            raise RuntimeError("这本 EPUB 解包失败：%s" % exc)
        meta = {"src_mtime": st.st_mtime, "src_size": st.st_size,
                "title": book["title"], "kind": "epub",
                "res_root": "epub"}
        _atomic_write(
            meta_path,
            json.dumps(meta, ensure_ascii=False, indent=2).encode("utf-8"))
        return meta


def ensure_azw3(book):
    """Extract an AZW3 into data/azw3/<id>/ (cached). Returns meta.

    Raises RuntimeError with a user-facing Chinese message when the
    file cannot be read (DRM, corruption, print-replica PDF).
    """
    with _azw3_lock:
        cdir = os.path.join(AZW3_DIR, book["id"])
        meta_path = os.path.join(cdir, "meta.json")
        st = os.stat(book["_path"])
        meta = None
        try:
            with open(meta_path, "r", encoding="utf-8") as fh:
                meta = json.load(fh)
        except (OSError, ValueError):
            meta = None
        if (meta and meta.get("src_mtime") == st.st_mtime
                and meta.get("src_size") == st.st_size
                and os.path.isfile(os.path.join(cdir, "index.html"))):
            return meta
        shutil.rmtree(cdir, ignore_errors=True)
        os.makedirs(cdir, exist_ok=True)
        # Pre-validate: a real MOBI/AZW3 file carries BOOKMOBI at bytes
        # 60-68. mobi.extract() only raises on header corruption; a file
        # with a broken magic would otherwise produce confusing output.
        with open(book["_path"], "rb") as fh:
            header = fh.read(68)
        if len(header) < 68 or header[60:68] != b"BOOKMOBI":
            raise RuntimeError("这不是有效的 AZW3/MOBI 文件")
        import mobi
        tmpdir, main_path = mobi.extract(book["_path"])
        try:
            for item in os.listdir(tmpdir):
                src = os.path.join(tmpdir, item)
                dst = os.path.join(cdir, item)
                if os.path.isdir(src):
                    shutil.copytree(src, dst)
                else:
                    shutil.copy2(src, dst)
            main_rel = os.path.relpath(main_path, tmpdir).replace(
                os.sep, "/")
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)
        meta = {"src_mtime": st.st_mtime, "src_size": st.st_size,
                "title": book["title"]}
        if main_rel.lower().endswith(".epub"):
            epub_src = os.path.join(cdir, *main_rel.split("/"))
            epub_dir = os.path.join(cdir, "epub")
            with zipfile.ZipFile(epub_src) as zf:
                zf.extractall(epub_dir)
            build_epub_html(epub_dir, os.path.join(cdir, "index.html"),
                            book["id"])
            meta["kind"] = "epub"
            meta["res_root"] = "epub"
        elif main_rel.lower().endswith((".html", ".htm", ".xhtml")):
            main_full = os.path.join(cdir, *main_rel.split("/"))
            with open(main_full, "r", encoding="utf-8",
                      errors="replace") as fh:
                text = fh.read()
            base_dir = posixpath.dirname(main_rel)
            res_base = (base_dir + "/") if base_dir else ""
            text = _inject_base_meta(text, book["id"], res_base)
            with open(os.path.join(cdir, "index.html"), "w",
                      encoding="utf-8") as fh:
                fh.write(text)
            meta["kind"] = "html"
            meta["res_root"] = ""
        elif main_rel.lower().endswith(".pdf"):
            shutil.rmtree(cdir, ignore_errors=True)
            raise RuntimeError("这本 AZW3 是扫描版 PDF 格式，暂不支持阅读")
        else:
            shutil.rmtree(cdir, ignore_errors=True)
            raise RuntimeError("无法识别的 AZW3 内容：%s" % main_rel)
        _atomic_write(
            meta_path,
            json.dumps(meta, ensure_ascii=False, indent=2).encode("utf-8"))
        return meta


# --------------------------------------------------------------------------
# HTTP server
# --------------------------------------------------------------------------

import tempfile

STATIC_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "application/javascript",
    ".css": "text/css",
    ".json": "application/json",
    ".webmanifest": "application/manifest+json",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
}
_ICON_RE = re.compile(r"^[A-Za-z0-9._-]+\.png$")
_BOOK_RE = re.compile(r"^[0-9a-f]{16}$")


def _safe_join(root, *parts):
    """Join parts under root; returns None when the result escapes."""
    path = os.path.join(root, *parts)
    path = os.path.normpath(path)
    if os.path.commonpath([root, path]) != root:
        return None
    return path


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):  # noqa: D102 - silence access log
        pass

    # -- helpers ---------------------------------------------------------
    def _read_body(self, limit):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0 or length > limit:
            raise ValueError("请求体过大或为空")
        return self.rfile.read(length)

    def _read_json(self, limit=MAX_JSON_BODY):
        try:
            raw = self._read_body(limit)
            data = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise ValueError("请求不是有效的 JSON：%s" % exc)
        if not isinstance(data, dict):
            raise ValueError("请求 JSON 必须是一个对象")
        return data

    def _serve_static(self, rel_path, content_type=None):
        path = _safe_join(STATIC_DIR, *rel_path.split("/"))
        if not path or not os.path.isfile(path):
            self.send_error(404, "Not found")
            return
        ext = os.path.splitext(path)[1].lower()
        ctype = content_type or STATIC_TYPES.get(ext,
                                                 "application/octet-stream")
        send_file_range(self, path, ctype)

    # -- auth ----------------------------------------------------------
    def _session_token(self):
        cookie = self.headers.get("Cookie") or ""
        for part in cookie.split(";"):
            part = part.strip()
            if part.startswith(SESSION_COOKIE + "="):
                return part[len(SESSION_COOKIE) + 1:]
        return None

    def _current_user(self):
        return validate_session(self._session_token())

    def _set_session_cookie(self, token):
        if token:
            return [("Set-Cookie",
                     "%s=%s; HttpOnly; Path=/; Max-Age=%d; SameSite=Lax"
                     % (SESSION_COOKIE, token, SESSION_TTL))]
        return [("Set-Cookie",
                 "%s=; HttpOnly; Path=/; Max-Age=0; SameSite=Lax"
                 % SESSION_COOKIE)]

    def _redirect(self, location):
        self.send_response(302)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _redirect_login(self):
        nxt = urllib.parse.quote(self.path, safe="")
        self._redirect("/login?next=" + nxt)

    def _do_login(self):
        try:
            data = self._read_json()
        except ValueError as exc:
            send_json(self, {"ok": False, "error": str(exc)}, status=400)
            return
        username = data.get("username")
        password = data.get("password")
        if (not isinstance(username, str) or not username.strip()
                or not isinstance(password, str) or not password):
            send_json(self, {"ok": False, "error": "请输入账号和密码"},
                      status=400)
            return
        username = username.strip()
        if not verify_login(username, password):
            send_json(self, {"ok": False, "error": "账号或密码错误"},
                      status=401)
            return
        auth = get_auth()
        if _totp_enabled(auth):
            # 已启用 2FA：没带验证码只回 need_2fa，不发会话；
            # 验证码错回“验证码不对”；恢复码通过即消耗。
            code = data.get("code")
            if not isinstance(code, str) or not code.strip():
                send_json(self, {"ok": False, "need_2fa": True}, status=200)
                return
            code = code.strip()
            if _totp_verify(auth.get("totp_secret") or "", code):
                pass
            elif _consume_recovery_code(code):
                pass
            else:
                send_json(self, {"ok": False, "error": "验证码不对"},
                          status=401)
                return
        token = create_session(username)
        send_json(self, {"ok": True, "username": username},
                  extra_headers=self._set_session_cookie(token))

    def _do_logout(self):
        destroy_session(self._session_token())
        send_json(self, {"ok": True},
                  extra_headers=self._set_session_cookie(None))

    def _do_change_password(self, user):
        try:
            data = self._read_json()
        except ValueError as exc:
            send_json(self, {"ok": False, "error": str(exc)}, status=400)
            return
        current = data.get("current_password")
        new_username = data.get("new_username")
        new_password = data.get("new_password")
        confirm = data.get("new_password_confirm")
        if (not isinstance(current, str)
                or not isinstance(new_password, str)):
            send_json(self, {"ok": False, "error": "参数无效"}, status=400)
            return
        # 按配置里的当前账号名验密码：改过账号名后，会话里记的仍是旧
        # 账号名，用它去验会永远报“当前密码不对”。
        if not verify_login(get_auth()["username"], current):
            send_json(self, {"ok": False, "error": "当前密码不对"},
                      status=401)
            return
        if not new_password:
            send_json(self, {"ok": False, "error": "新密码不能为空"},
                      status=400)
            return
        # 新密码输两遍确认：字段缺失视为老客户端，不挡；带了就必须一致。
        if confirm is not None and confirm != new_password:
            send_json(self, {"ok": False, "error": "两次输入的新密码不一致"},
                      status=400)
            return
        username = (new_username.strip()
                    if isinstance(new_username, str)
                    and new_username.strip() else get_auth()["username"])
        set_auth(username, new_password)
        # 只保留当前会话，其它设备/浏览器要重新登录；并把当前会话里记
        # 的账号名同步成新账号名。
        rename_session_user(self._session_token(), username)
        destroy_other_sessions(self._session_token())
        send_json(self, {"ok": True, "username": username})

    def _do_totp_begin(self, user):
        """启用 2FA 第一步：生成随机密钥，只放内存待确认，不存盘。"""
        if _totp_enabled():
            send_json(self, {"ok": False, "error": "两步验证已启用"},
                      status=400)
            return
        secret = _new_totp_secret()
        _PENDING_TOTP["secret"] = secret
        _PENDING_TOTP["created"] = time.time()
        send_json(self, {"ok": True, "secret": secret,
                         "otpauth_url": _totp_uri(user, secret)})

    def _do_totp_confirm(self, user):
        """启用 2FA 第二步：验证码通过才保存密钥、正式启用，并发 10 个
        一次性恢复码（只显示一次，服务端只存 sha256）。"""
        try:
            data = self._read_json()
        except ValueError as exc:
            send_json(self, {"ok": False, "error": str(exc)}, status=400)
            return
        secret = _PENDING_TOTP.get("secret") or ""
        if (not secret
                or time.time() - _PENDING_TOTP.get("created", 0)
                > _PENDING_TOTP_TTL):
            send_json(self, {"ok": False,
                             "error": "请先点“启用两步验证”生成密钥"},
                      status=400)
            return
        if not _totp_verify(secret, data.get("code")):
            send_json(self, {"ok": False, "error": "验证码不对"},
                      status=401)
            return
        codes, stored = _new_recovery_codes()
        with _config_lock:
            auth = _config.get("auth")
            if not isinstance(auth, dict) or not _valid_auth(auth):
                send_json(self, {"ok": False, "error": "账号配置异常"},
                          status=500)
                return
            auth["totp_secret"] = secret
            auth["recovery_codes"] = stored
        save_config()
        _PENDING_TOTP["secret"] = ""
        _PENDING_TOTP["created"] = 0
        send_json(self, {"ok": True, "recovery_codes": codes})

    def _do_totp_disable(self, user):
        """关闭 2FA：须当前密码 + 一个有效验证码（或未用的恢复码）。"""
        try:
            data = self._read_json()
        except ValueError as exc:
            send_json(self, {"ok": False, "error": str(exc)}, status=400)
            return
        current = data.get("current_password")
        code = data.get("code")
        if not isinstance(current, str):
            send_json(self, {"ok": False, "error": "参数无效"}, status=400)
            return
        # 和改密码一样，按配置里的当前账号名验（改过账号名后会话里记
        # 的仍是旧账号名，用它去验会永远报“当前密码不对”）。
        if not verify_login(get_auth()["username"], current):
            send_json(self, {"ok": False, "error": "当前密码不对"},
                      status=401)
            return
        auth = get_auth()
        if not _totp_enabled(auth):
            send_json(self, {"ok": False, "error": "两步验证未启用"},
                      status=400)
            return
        if _totp_verify(auth.get("totp_secret") or "", code):
            pass
        elif _recovery_code_valid(code):
            pass
        else:
            send_json(self, {"ok": False, "error": "验证码不对"},
                      status=401)
            return
        with _config_lock:
            auth = _config.get("auth")
            if not isinstance(auth, dict) or not _valid_auth(auth):
                send_json(self, {"ok": False, "error": "账号配置异常"},
                          status=500)
                return
            auth["totp_secret"] = ""
            auth["recovery_codes"] = []
        save_config()
        send_json(self, {"ok": True})

    # -- routing ---------------------------------------------------------
    def do_GET(self):
        self._dispatch()

    def do_HEAD(self):
        self._dispatch()

    def do_POST(self):
        self._dispatch()

    def _dispatch(self):
        try:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            if self.command == "POST":
                self._handle_post(path)
            else:
                self._handle_get(path)
        except BrokenPipeError:
            pass
        except Exception as exc:  # noqa: BLE001 - never crash a request
            sys.stderr.write("kele-reader: request %s %s failed: %r\n"
                             % (self.command, self.path, exc))
            try:
                send_json(self, {"ok": False, "error": str(exc)},
                          status=500)
            except Exception:  # noqa: BLE001 - client already gone
                pass

    def _handle_get(self, path):
        # 公开路径：登录页与静态资源（登录页要加载样式与图标）。
        if path == "/login":
            if self._current_user():
                self._redirect("/")
                return
            self._serve_static("login.html")
            return
        if path.startswith("/static/"):
            self._serve_static(path[len("/static/"):])
            return
        if path.startswith("/icons/"):
            name = path[len("/icons/"):]
            if not _ICON_RE.match(name):
                self.send_error(404, "Not found")
                return
            self._serve_static("icons/" + name, "image/png")
            return
        if path == "/manifest.json":
            self._serve_static("manifest.webmanifest",
                               "application/manifest+json")
            return
        if path == "/sw.js":
            self.send_response(200)
            self.send_header("Content-Type", "application/javascript")
            self.send_header("Service-Worker-Allowed", "/")
            with open(os.path.join(STATIC_DIR, "sw.js"), "rb") as fh:
                data = fh.read()
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)
            return
        # 其余页面与接口一律鉴权：页面跳登录页，接口回 401。
        if self._current_user() is None:
            if path in ("/", "/read"):
                self._redirect_login()
            else:
                send_json(self, {"ok": False, "error": "请先登录"},
                          status=401)
            return
        if path == "/":
            self._serve_static("index.html")
        elif path == "/read":
            self._serve_static("reader.html")
        elif path == "/api/version":
            send_json(self, {"version": VERSION, "app": APPNAME})
        elif path == "/api/books":
            books, error = scan_books()
            send_json(self, {
                "books": [public_book(b) for b in books],
                "folder": get_config_copy().get("book_folder") or "",
                "count": len(books),
                "error": error,
            })
        elif path == "/api/progress":
            send_json(self, {"progress": get_progress_copy()["books"]})
        elif path == "/api/settings":
            readable, error = folder_status()
            cfg = get_config_copy()
            cert, key = _tls_paths(cfg)
            send_json(self, {
                "book_folder": cfg.get("book_folder") or "",
                "readable": readable,
                "error": error,
                "https": https_status(cfg),
                "https_port": _https_port(cfg),
                "tls_cert": cert,
                "tls_key": key,
                "totp": _totp_status(),
            })
        elif path == "/api/browse":
            qs = urllib.parse.parse_qs(
                urllib.parse.urlparse(self.path).query)
            send_json(self, browse_dirs(qs.get("path", [""])[0]))
        elif path.startswith("/api/file/"):
            book_id = path[len("/api/file/"):]
            self._serve_book_file(book_id)
        elif path.startswith("/api/cover/"):
            book_id = path[len("/api/cover/"):]
            self._serve_cover(book_id)
        elif path.startswith("/api/imgbook/"):
            self._serve_imgbook(path)
        elif path.startswith("/api/azw3/"):
            self._serve_azw3(path)
        elif path.startswith("/api/epub/"):
            self._serve_epub(path)
        else:
            self.send_error(404, "Not found")

    def _handle_post(self, path):
        # 登录/退出不需事先登录；其余接口一律鉴权。
        if path == "/api/login":
            self._do_login()
            return
        if path == "/api/logout":
            self._do_logout()
            return
        user = self._current_user()
        if user is None:
            send_json(self, {"ok": False, "error": "请先登录"}, status=401)
            return
        if path == "/api/change-password":
            self._do_change_password(user)
            return
        if path == "/api/totp/begin":
            self._do_totp_begin(user)
            return
        if path == "/api/totp/confirm":
            self._do_totp_confirm(user)
            return
        if path == "/api/totp/disable":
            self._do_totp_disable(user)
            return
        if path == "/api/rescan":
            books, error = scan_books(force=True)
            send_json(self, {"ok": True, "count": len(books),
                             "error": error})
        elif path == "/api/progress":
            data = self._read_json()
            book_id = data.get("book")
            if not isinstance(book_id, str) or not book_id:
                send_json(self, {"ok": False, "error": "缺少 book"},
                          status=400)
                return
            loc = data.get("loc")
            if loc is None or isinstance(loc, (dict, list, bool)):
                send_json(self, {"ok": False, "error": "loc 无效"},
                          status=400)
                return
            total = data.get("total")
            if total is not None and not isinstance(total, (int, float)):
                total = None
            set_progress(book_id, loc, total)
            send_json(self, {"ok": True})
        elif path == "/api/settings":
            data = self._read_json()
            # 1.0.14：book_folder 只在请求里出现时才改。HTTPS 卡片现在
            # 有自己的保存按钮，只发 https 字段；以前这里无条件拿
            # data.get("book_folder") or "" 去覆盖，缺字段会把已设好
            # 的书库路径清空（用户 2026-12-10 实测踩中：只改 HTTPS
            # 路径没点书库保存，重启后路径回到默认）。
            if "book_folder" in data:
                folder = (data.get("book_folder") or "").strip()
                canonical, verr = validate_book_folder(folder)
                if verr:
                    send_json(self, {"ok": False, "error": verr},
                              status=400)
                    return
            else:
                canonical = get_config_copy().get("book_folder") or ""
            # HTTPS 字段：请求里没出现的不动；出现空值用默认。
            # 先全部校验通过再一起保存，任一字段不过整单不保存。
            https_values = {}
            if "https_port" in data:
                raw = data.get("https_port")
                if raw is None or (isinstance(raw, str)
                                   and not raw.strip()):
                    https_values["https_port"] = DEFAULT_HTTPS_PORT
                else:
                    if isinstance(raw, bool):
                        https_port = None
                    else:
                        try:
                            https_port = int(raw)
                        except (TypeError, ValueError):
                            https_port = None
                    if (not isinstance(https_port, int)
                            or not 1 <= https_port <= 65535):
                        send_json(self, {"ok": False,
                                         "error": "HTTPS 端口无效"},
                                  status=400)
                        return
                    https_values["https_port"] = https_port
            for key, default in (("tls_cert", DEFAULT_TLS_CERT),
                                 ("tls_key", DEFAULT_TLS_KEY)):
                if key in data:
                    raw = data.get(key)
                    if raw is None or (isinstance(raw, str)
                                       and not raw.strip()):
                        https_values[key] = default
                    elif not isinstance(raw, str):
                        send_json(self, {"ok": False,
                                         "error": "证书路径无效"},
                                  status=400)
                        return
                    else:
                        canonical_path, verr = validate_tls_path(raw)
                        if verr:
                            send_json(self, {"ok": False, "error": verr},
                                      status=400)
                            return
                        https_values[key] = canonical_path
            effective_port = https_values.get(
                "https_port", _https_port(get_config_copy()))
            if effective_port == resolve_port():
                send_json(self, {"ok": False,
                                 "error": "HTTPS 端口不能与 HTTP 端口相同"},
                          status=400)
                return
            with _config_lock:
                _config["book_folder"] = canonical
                _config.update(https_values)
            save_config()
            books, error = scan_books(force=True)
            readable, status_error = folder_status()
            send_json(self, {"ok": True, "readable": readable,
                             "error": status_error or error,
                             "count": len(books),
                             "https": https_status()})
        elif path.startswith("/api/cover/"):
            book_id = path[len("/api/cover/"):]
            self._upload_cover(book_id)
        else:
            self.send_error(404, "Not found")

    # -- book file / cover / azw3 ---------------------------------------
    def _serve_book_file(self, book_id):
        if not _BOOK_RE.match(book_id or ""):
            self.send_error(404, "Book not found")
            return
        book = find_book(book_id)
        if not book:
            self.send_error(404, "Book not found")
            return
        send_file_range(self, book["_path"],
                        CONTENT_TYPES.get(book["format"],
                                          "application/octet-stream"))

    def _serve_cover(self, book_id):
        if not _BOOK_RE.match(book_id or ""):
            self.send_error(404, "Book not found")
            return
        book = find_book(book_id)
        if not book:
            self.send_error(404, "Book not found")
            return
        path = cover_path_for(book)
        if not path:
            self.send_error(404, "No cover")
            return
        ext = os.path.splitext(path)[1].lower()
        send_file_range(self, path,
                        RES_TYPES.get(ext, "application/octet-stream"))

    def _serve_imgbook(self, path):
        # /api/imgbook/<id>/pages     -> {"pages": [...], "total": n}
        # /api/imgbook/<id>/page/<n>  -> 第 n 页图片（n 从 0 起）
        rest = path[len("/api/imgbook/"):]
        parts = [p for p in rest.split("/") if p != ""]
        if len(parts) < 2 or not _BOOK_RE.match(parts[0]):
            self.send_error(404, "Not found")
            return
        book = find_book(parts[0])
        if not book or book["format"] != "img":
            self.send_error(404, "Not found")
            return
        if parts[1] == "pages" and len(parts) == 2:
            pages = imgbook_pages(book)
            send_json(self, {"pages": pages, "total": len(pages)})
            return
        if parts[1] == "page" and len(parts) == 3 \
                and parts[2].isdigit():
            full = imgbook_page_path(book, int(parts[2]))
            if full and os.path.isfile(full):
                ext = os.path.splitext(full)[1].lower()
                send_file_range(
                    self, full,
                    RES_TYPES.get(ext, "application/octet-stream"))
                return
        self.send_error(404, "Not found")

    def _upload_cover(self, book_id):
        if not _BOOK_RE.match(book_id or ""):
            send_json(self, {"ok": False, "error": "找不到这本书"},
                      status=404)
            return
        book = find_book(book_id)
        if not book:
            send_json(self, {"ok": False, "error": "找不到这本书"},
                      status=404)
            return
        data = self._read_json(limit=MAX_COVER_BODY)
        image = data.get("image") or ""
        match = re.match(
            r"^data:image/(jpeg|png);base64,([A-Za-z0-9+/=]+)$", image)
        if not match:
            send_json(self, {"ok": False, "error": "封面数据无效"},
                      status=400)
            return
        kind = match.group(1)
        try:
            import base64
            raw = base64.b64decode(match.group(2), validate=True)
        except Exception:  # noqa: BLE001 - bad base64
            send_json(self, {"ok": False, "error": "封面数据无效"},
                      status=400)
            return
        ext = _detect_image_ext(raw)
        if ext is None or (kind == "jpeg") != (ext == ".jpg"):
            send_json(self, {"ok": False, "error": "封面不是图片"},
                      status=400)
            return
        os.makedirs(COVERS_DIR, exist_ok=True)
        for old_ext in (".jpg", ".png"):
            if old_ext != ext:
                try:
                    os.remove(os.path.join(COVERS_DIR,
                                           book_id + old_ext))
                except OSError:
                    pass
        _atomic_write(os.path.join(COVERS_DIR, book_id + ext), raw)
        send_json(self, {"ok": True})

    def _serve_azw3(self, path):
        # /api/azw3/<id>/            -> extracted HTML page
        # /api/azw3/<id>/res/<path>  -> extracted resource
        rest = path[len("/api/azw3/"):]
        parts = [p for p in rest.split("/") if p != ""]
        if not parts or not _BOOK_RE.match(parts[0]):
            self.send_error(404, "Book not found")
            return
        book_id = parts[0]
        book = find_book(book_id)
        if not book or book["format"] not in ("azw3", "mobi"):
            self.send_error(404, "AZW3 not found")
            return
        if len(parts) >= 2 and parts[1] == "res":
            self._serve_azw3_res(book, parts[2:])
            return
        try:
            meta = ensure_azw3(book)
        except Exception as exc:  # noqa: BLE001 - show readable page
            send_text(self, azw3_error_page(str(exc)))
            return
        index_path = os.path.join(AZW3_DIR, book_id, "index.html")
        send_file_range(self, index_path, "text/html; charset=utf-8")

    def _serve_azw3_res(self, book, rel_parts):
        if not rel_parts:
            self.send_error(404, "Resource not found")
            return
        try:
            meta = ensure_azw3(book)
        except Exception as exc:  # noqa: BLE001 - show readable page
            send_text(self, azw3_error_page(str(exc)))
            return
        root = os.path.join(AZW3_DIR, book["id"], meta.get("res_root", ""))
        decoded = [urllib.parse.unquote(p) for p in rel_parts]
        path = _safe_join(root, *decoded)
        if not path or not os.path.isfile(path):
            self.send_error(404, "Resource not found")
            return
        ext = os.path.splitext(path)[1].lower()
        ctype = RES_TYPES.get(ext, "application/octet-stream")
        send_file_range(self, path, ctype)

    def _serve_epub(self, path):
        # /api/epub/<id>/            -> extracted HTML page
        # /api/epub/<id>/res/<path>  -> extracted resource
        rest = path[len("/api/epub/"):]
        parts = [p for p in rest.split("/") if p != ""]
        if not parts or not _BOOK_RE.match(parts[0]):
            self.send_error(404, "Book not found")
            return
        book_id = parts[0]
        book = find_book(book_id)
        if not book or book["format"] != "epub":
            self.send_error(404, "EPUB not found")
            return
        if len(parts) >= 2 and parts[1] == "res":
            self._serve_epub_res(book, parts[2:])
            return
        try:
            meta = ensure_epub(book)
        except Exception as exc:  # noqa: BLE001 - show readable page
            send_text(self, epub_error_page(str(exc)))
            return
        index_path = os.path.join(EPUB_DIR, book_id, "index.html")
        send_file_range(self, index_path, "text/html; charset=utf-8")

    def _serve_epub_res(self, book, rel_parts):
        if not rel_parts:
            self.send_error(404, "Resource not found")
            return
        try:
            meta = ensure_epub(book)
        except Exception as exc:  # noqa: BLE001 - show readable page
            send_text(self, epub_error_page(str(exc)))
            return
        root = os.path.join(EPUB_DIR, book["id"], meta.get("res_root", ""))
        decoded = [urllib.parse.unquote(p) for p in rel_parts]
        path = _safe_join(root, *decoded)
        if not path or not os.path.isfile(path):
            self.send_error(404, "Resource not found")
            return
        ext = os.path.splitext(path)[1].lower()
        ctype = RES_TYPES.get(ext, "application/octet-stream")
        send_file_range(self, path, ctype)


def main():
    os.makedirs(DATA_DIR, exist_ok=True)
    os.makedirs(COVERS_DIR, exist_ok=True)
    os.makedirs(EPUB_DIR, exist_ok=True)
    tmpdir = os.path.join(DATA_DIR, "tmp")
    os.makedirs(tmpdir, exist_ok=True)
    # Keep mobi's temp files on the data volume, not on a small /tmp.
    tempfile.tempdir = tmpdir
    load_config()
    load_progress()
    load_sessions()
    port = resolve_port()
    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    server.daemon_threads = True
    cfg = get_config_copy()
    print("kele-reader %s listening on 0.0.0.0:%d data=%s books=%s"
          % (VERSION, port, DATA_DIR,
             cfg.get("book_folder") or "(未设置)"), flush=True)
    start_https_server(port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
