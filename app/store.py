"""持久化：已处理的条目缓存（对应 MoviePilot plugindata.zvideohelper）与运行状态。"""
import copy
import json
import threading
import time

from . import config

_cache_lock = threading.RLock()
_cache = None

_state_lock = threading.RLock()
_state = None

DEFAULT_STATE = {
    "running": False,
    "running_task": None,
    "running_since": None,
    "last_run": None,       # {task, started, finished, ok, summary, error}
    "blocked_until": 0,     # 豆瓣风控冷却时间戳
    "blocked_reason": "",
}


# ---------------- cache（title -> "do" | "collect"） ----------------

def load_cache():
    global _cache
    with _cache_lock:
        if _cache is not None:
            return _cache
        p = config.PATHS["cache"]
        if p.exists():
            try:
                d = json.loads(p.read_text(encoding="utf-8"))
                _cache = d if isinstance(d, dict) else {}
            except Exception:
                _cache = {}
        else:
            _cache = {}
        return _cache


def save_cache():
    with _cache_lock:
        config.ensure_dirs()
        tmp = config.PATHS["cache"].with_suffix(".json.tmp")
        tmp.write_text(json.dumps(_cache or {}, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(config.PATHS["cache"])


def cache_get(title):
    with _cache_lock:
        return load_cache().get(title)


def cache_set(title, status):
    with _cache_lock:
        load_cache()[title] = status
        save_cache()


def cache_clear():
    global _cache
    with _cache_lock:
        _cache = {}
        save_cache()


def cache_size():
    with _cache_lock:
        return len(load_cache())


# ---------------- state ----------------

def _load_state():
    global _state
    if _state is not None:
        return _state
    st = copy.deepcopy(DEFAULT_STATE)
    p = config.PATHS["state"]
    if p.exists():
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(d, dict):
                st.update(d)
        except Exception:
            pass
    st["running"] = False  # 进程刚启动时不可能有任务在跑
    _state = st
    return _state


def get_state():
    with _state_lock:
        return copy.deepcopy(_load_state())


def set_state(**kw):
    with _state_lock:
        st = _load_state()
        st.update(kw)
        try:
            config.ensure_dirs()
            tmp = config.PATHS["state"].with_suffix(".json.tmp")
            tmp.write_text(json.dumps(st, ensure_ascii=False, indent=1), encoding="utf-8")
            tmp.replace(config.PATHS["state"])
        except Exception:
            pass
        return copy.deepcopy(st)


def now_str():
    return time.strftime("%Y-%m-%d %H:%M:%S")
