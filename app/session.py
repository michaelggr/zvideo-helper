"""服务端豆瓣会话（Cookie Jar）持久化。

目的：不再依赖浏览器持续开着 / CookieCloud 持续上传。
  - 首次（或换号）从 CookieCloud / 手动 Cookie 取种子，之后 cookie 保存在 /data/session.json；
  - 每次与豆瓣交互都会把响应里的 Set-Cookie（ck / bid / ll / dbcl2 ...）合并回会话；
  - 记录登录态检测结果、dbcl2 到期时间（仅作提醒，豆瓣没有公开的续期接口，见 README）。
"""
import copy
import json
import threading
import time

from . import config

_lock = threading.RLock()
_session = None

DEFAULT_SESSION = {
    "cookies": {},              # {name: value}
    "source": "",               # 种子来源：cookiecloud / manual / ""
    "seeded_at": 0,             # 种子写入时间
    "dbcl2_expires_at": 0,      # dbcl2 的 expires（来自 CookieCloud 元数据或 Set-Cookie，仅供提醒）
    "login_ok": None,           # True / False / None（尚未检测）
    "login_uid": "",
    "login_checked_at": 0,
    "last_request_at": 0,       # 最近一次任何豆瓣请求（任务或保活）
    "last_keepalive_at": 0,
    "last_keepalive_result": "",   # valid / invalid / blocked / unknown / error
    "last_keepalive_note": "",
    "keepalive_count": 0,
    "updated_at": 0,
}


def _fmt(ts):
    try:
        ts = float(ts or 0)
        if ts <= 0:
            return ""
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))
    except Exception:
        return ""


def _load():
    global _session
    if _session is not None:
        return _session
    s = copy.deepcopy(DEFAULT_SESSION)
    p = config.PATHS["session"]
    try:
        if p.exists():
            d = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(d, dict):
                for k, v in d.items():
                    if k in s:
                        s[k] = v
        if not isinstance(s.get("cookies"), dict):
            s["cookies"] = {}
    except Exception:
        pass
    _session = s
    return _session


def _save():
    s = _load()
    config.ensure_dirs()
    s["updated_at"] = time.time()
    p = config.PATHS["session"]
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(s, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(p)


def snapshot():
    with _lock:
        return copy.deepcopy(_load())


def cookies():
    with _lock:
        return dict(_load().get("cookies") or {})


def seed(cookie_dict: dict, source: str = "cookiecloud", dbcl2_expires_at: float = 0):
    """用一份完整的新 Cookie 重置会话（首次迁移或用户重新登录后）。"""
    with _lock:
        s = _load()
        s["cookies"] = {str(k): str(v) for k, v in (cookie_dict or {}).items() if k and v}
        s["source"] = source
        s["seeded_at"] = time.time()
        if dbcl2_expires_at:
            s["dbcl2_expires_at"] = float(dbcl2_expires_at)
        s["login_ok"] = None
        s["login_uid"] = ""
        s["login_checked_at"] = 0
        _save()
        return copy.deepcopy(s)


def merge(new_cookies: dict = None, dbcl2_expires_at: float = 0):
    """把豆瓣响应里新下发的 Cookie 合并回会话。"""
    with _lock:
        s = _load()
        c = s.setdefault("cookies", {})
        changed = []
        for k, v in (new_cookies or {}).items():
            if k and v is not None and str(v) != "" and c.get(k) != v:
                c[str(k)] = str(v)
                changed.append(str(k))
        if dbcl2_expires_at:
            s["dbcl2_expires_at"] = float(dbcl2_expires_at)
        if changed or dbcl2_expires_at:
            _save()
        return changed


def touch_request(ts: float = None):
    with _lock:
        s = _load()
        s["last_request_at"] = float(ts or time.time())
        _save()


def set_login(ok: bool, uid: str = "", checked_at: float = None, note: str = ""):
    with _lock:
        s = _load()
        s["login_ok"] = bool(ok)
        if uid is not None:
            s["login_uid"] = uid or ""
        s["login_checked_at"] = float(checked_at or time.time())
        if note:
            s["last_keepalive_note"] = note
        _save()


def record_keepalive(result: str, ts: float = None, note: str = "", uid: str = None, login_ok=None):
    """记录一次保活结果；只要真的发出了请求，就更新 last_request_at 与计数。"""
    ts = float(ts or time.time())
    with _lock:
        s = _load()
        s["last_keepalive_at"] = ts
        s["last_request_at"] = ts
        s["keepalive_count"] = int(s.get("keepalive_count") or 0) + 1
        s["last_keepalive_result"] = result
        s["last_keepalive_note"] = note or ""
        if login_ok is not None:
            s["login_ok"] = bool(login_ok)
            s["login_checked_at"] = ts
            if uid is not None:
                s["login_uid"] = uid or ""
        _save()


def record_keepalive_error(note: str):
    """保活请求没能发出去（网络/配置错误），不更新 last_request_at。"""
    with _lock:
        s = _load()
        s["last_keepalive_at"] = time.time()
        s["last_keepalive_result"] = "error"
        s["last_keepalive_note"] = note or ""
        _save()


def info(cfg: dict = None):
    """给前端/状态接口的会话摘要（不含 cookie 值）。"""
    s = snapshot()
    now = time.time()
    c = s.get("cookies") or {}
    exp = s.get("dbcl2_expires_at") or 0
    days_left = None
    if exp:
        days_left = round((float(exp) - now) / 86400.0, 1)
    return {
        "ready": bool(c),
        "cookie_count": len(c),
        "cookie_names": sorted(c.keys()),
        "has_dbcl2": "dbcl2" in c,
        "has_ck": "ck" in c,
        "seed_source": s.get("source") or "",
        "seeded_at": _fmt(s.get("seeded_at")),
        "dbcl2_expires_at": _fmt(exp),
        "dbcl2_days_left": days_left,
        "login_ok": s.get("login_ok"),
        "login_uid": s.get("login_uid") or "",
        "login_checked_at": _fmt(s.get("login_checked_at")),
        "last_request_at": _fmt(s.get("last_request_at")),
        "last_keepalive_at": _fmt(s.get("last_keepalive_at")),
        "last_keepalive_result": s.get("last_keepalive_result") or "",
        "last_keepalive_note": s.get("last_keepalive_note") or "",
        "keepalive_count": int(s.get("keepalive_count") or 0),
        "updated_at": _fmt(s.get("updated_at")),
    }
