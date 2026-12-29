"""配置与路径管理。"""
import copy
import json
import os
import threading
from pathlib import Path

DATA_DIR = Path(os.environ.get("DATA_DIR", "/data")).resolve()

DEFAULT_CONFIG = {
    # —— 与 MoviePilot 插件 ZvideoHelper 完全一致的字段 ——
    "enabled": True,
    "cron": "0 0 * * *",
    "notify": False,
    "onlyonce": False,
    "db_path": "/zvideo/zvideo.db",
    "cookie": None,
    "sync_douban_status": True,
    "clean_cache": False,
    "use_douban_score": True,
    "douban_score_update_days": 3,
    # —— 单功能版新增字段 ——
    "query_interval": 10,          # 每条豆瓣请求的基础间隔秒数（实际会加 0~30% 随机抖动）
    "max_queries_per_run": 120,    # 单次任务最多发出的豆瓣请求数（0 = 不限制），超出则顺延到下次
    "keepalive_enabled": True,     # 低频保活：检测豆瓣登录态是否仍有效
    "keepalive_interval_hours": 24,  # 保活最小间隔（小时，最小 6）；当天任务已访问过豆瓣则自动跳过
    "webhook_url": "",             # 开启通知时的通用 Webhook（POST JSON: {title, text}）
    "cookiecloud": {
        "key": "",
        "password": "",
        "enable_local": True,
        "host": "https://movie-pilot.org/cookiecloud",
    },
}

_lock = threading.RLock()
_config = None

PATHS = {
    "data": DATA_DIR,
    "config": DATA_DIR / "config.json",
    "cache": DATA_DIR / "cache.json",
    "state": DATA_DIR / "state.json",
    "cookies": DATA_DIR / "cookies",
    "session": DATA_DIR / "session.json",
    "logs": DATA_DIR / "logs",
    "backups": DATA_DIR / "backups",
}


def ensure_dirs():
    for k in ("data", "cookies", "logs", "backups"):
        PATHS[k].mkdir(parents=True, exist_ok=True)


def _env_bool(name, default):
    v = os.environ.get(name)
    if v is None:
        return default
    return str(v).strip().lower() in ("1", "true", "yes", "on")


def _from_env(defaults):
    """像 MoviePilot 一样支持用 app.env 风格的环境变量提供 CookieCloud 配置。"""
    cc = defaults["cookiecloud"]
    if os.environ.get("COOKIECLOUD_KEY"):
        cc["key"] = os.environ["COOKIECLOUD_KEY"].strip()
    if os.environ.get("COOKIECLOUD_PASSWORD"):
        cc["password"] = os.environ["COOKIECLOUD_PASSWORD"].strip()
    cc["enable_local"] = _env_bool("COOKIECLOUD_ENABLE_LOCAL", cc["enable_local"])
    if os.environ.get("COOKIECLOUD_HOST"):
        cc["host"] = os.environ["COOKIECLOUD_HOST"].strip()
    return defaults


def _atomic_write(path: Path, text: str):
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def load():
    global _config
    with _lock:
        ensure_dirs()
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        _from_env(cfg)
        p = PATHS["config"]
        if p.exists():
            try:
                disk = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(disk, dict):
                    for k, v in disk.items():
                        if k == "cookiecloud" and isinstance(v, dict):
                            merged = dict(cfg["cookiecloud"])
                            merged.update({kk: vv for kk, vv in v.items() if vv is not None})
                            cfg["cookiecloud"] = merged
                        elif k in cfg or k in DEFAULT_CONFIG:
                            cfg[k] = v
            except Exception:
                pass
        else:
            # 首次启动：把环境变量里的 CookieCloud 配置落盘
            save(cfg)
        _config = cfg
        return cfg


def get():
    global _config
    with _lock:
        if _config is None:
            return load()
        return _config


def save(cfg):
    global _config
    with _lock:
        ensure_dirs()
        _atomic_write(PATHS["config"], json.dumps(cfg, ensure_ascii=False, indent=2))
        _config = cfg


def update(patch: dict):
    """部分更新配置，返回最新配置。cookiecloud 子对象做合并。"""
    with _lock:
        cfg = copy.deepcopy(get())
        for k, v in (patch or {}).items():
            if k == "cookiecloud" and isinstance(v, dict):
                merged = dict(cfg.get("cookiecloud") or {})
                for kk, vv in v.items():
                    if vv is None:
                        continue
                    merged[kk] = vv
                cfg["cookiecloud"] = merged
            elif k in DEFAULT_CONFIG:
                cfg[k] = v
        save(cfg)
        return cfg


def masked_config(cfg=None):
    """用于前端展示的脱敏配置。"""
    cfg = copy.deepcopy(cfg or get())
    cc = cfg.get("cookiecloud") or {}
    password = cc.get("password") or ""
    cc["password_set"] = bool(password)
    cc["password"] = ""
    key = cc.get("key") or ""
    cc["key_masked"] = (key[:4] + "…" + key[-4:]) if len(key) > 8 else key
    cfg["cookiecloud"] = cc
    cookie = cfg.get("cookie") or ""
    cfg["cookie_set"] = bool(cookie)
    cfg["cookie"] = ""
    return cfg
