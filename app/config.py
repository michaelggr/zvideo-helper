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
    # 原插件是 "0 0 * * *"（每天零点整）。整点是全网请求最扎堆的时刻，风控概率最高；
    # 这里改成凌晨 03:23 触发，再叠加 scheduler 的 jitter（random_delay_minutes）随机延后，
    # 实际执行落在 03:23~04:23 之间，每天时间点都不一样，避开整点高峰也避免固定指纹。
    "cron": "23 3 * * *",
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
    "random_delay_minutes": 60,    # 定时任务随机延后上限（分钟），0=不随机；错开整点高峰
    "webhook_url": "",             # 企微群机器人 Webhook（POST JSON: {msgtype, text|markdown}）
    "notify_level": "important",   # all=每次任务都通知 / important=仅失败与登录态异常 / failure=仅失败
    "email_notify": False,         # 是否额外发邮件（沿用 sw-auto-redeem 的 163 SMTP）
    "email_sender": "",            # 发件邮箱
    "email_password": "",          # 发件邮箱授权码（163 需用客户端授权码）
    "email_receiver": "",          # 收件邮箱，逗号分隔多个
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
    # 邮件通知凭据走环境变量，避免明文落在 config.json 里
    if os.environ.get("EMAIL_SENDER"):
        defaults["email_sender"] = os.environ["EMAIL_SENDER"].strip()
    if os.environ.get("EMAIL_PASSWORD"):
        defaults["email_password"] = os.environ["EMAIL_PASSWORD"].strip()
    if os.environ.get("EMAIL_RECEIVER"):
        defaults["email_receiver"] = os.environ["EMAIL_RECEIVER"].strip()
    if os.environ.get("EMAIL_NOTIFY"):
        defaults["email_notify"] = _env_bool("EMAIL_NOTIFY", defaults["email_notify"])
    # 企微群机器人 Webhook 也可由环境变量提供
    if os.environ.get("WECOM_WEBHOOK"):
        defaults["webhook_url"] = os.environ["WECOM_WEBHOOK"].strip()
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
        env_cfg = copy.deepcopy(cfg)
        _from_env(env_cfg)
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
            # 首次启动：把环境变量里的配置落盘
            save(cfg)
        # 环境变量优先级高于磁盘配置（与 MoviePilot app.env 语义一致），
        # 这样凭据类配置可以只放在 compose 的 environment 里，不必写进 config.json。
        for k, v in env_cfg.items():
            if k == "cookiecloud":
                for kk, vv in v.items():
                    if kk in ("key", "password", "host") and vv:
                        cfg["cookiecloud"][kk] = vv
                    elif kk == "enable_local" and os.environ.get("COOKIECLOUD_ENABLE_LOCAL"):
                        cfg["cookiecloud"][kk] = vv
            elif k in ("email_sender", "email_password", "email_receiver", "webhook_url") and v:
                cfg[k] = v
            elif k == "email_notify" and os.environ.get("EMAIL_NOTIFY"):
                cfg[k] = v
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
    email_pwd = cfg.get("email_password") or ""
    cfg["email_password_set"] = bool(email_pwd)
    cfg["email_password"] = ""
    return cfg
