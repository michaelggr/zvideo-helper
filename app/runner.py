"""任务调度执行器：串行执行同步任务、维护运行状态、组装前端所需状态。"""
import threading
import time
import traceback

import requests

from . import __version__, config, cookiecloud, store
from .douban import DoubanBlocked, DoubanClient, DoubanError, test_search
from .logutil import setup as _log_setup, tail as log_tail
from .zvideo import ZvideoService

logger = _log_setup()

TASK_LABELS = {
    "all": "完整任务（同步观影状态 + 更新评分）",
    "sync_status": "同步在看/已看至豆瓣",
    "use_douban_score": "更新并使用豆瓣评分",
    "fill_score": "仅更新豆瓣评分（不改极影视排序分）",
    "use_tmdb_score": "恢复使用 TMDB 评分",
}

_lock = threading.Lock()
_scheduler = None  # 由 scheduler.py 注入


def set_scheduler(sched):
    global _scheduler
    _scheduler = sched


def is_running():
    return _lock.locked()


def run_task(task: str = "all"):
    """异步启动任务。返回 (started: bool, msg: str)。"""
    if task not in TASK_LABELS:
        return False, f"未知任务：{task}"
    if not _lock.acquire(blocking=False):
        return False, "已有任务正在运行，请稍候"
    store.set_state(running=True, running_task=task, running_since=store.now_str())
    t = threading.Thread(target=_run_wrapper, args=(task,), daemon=True, name=f"zvideo-{task}")
    t.start()
    return True, f"已开始执行：{TASK_LABELS[task]}"


def _run_wrapper(task: str):
    started_at = store.now_str()
    ok = True
    error = ""
    summary = []
    warnings = []
    messages = []
    try:
        cfg = config.get()
        logger.info(f"========== 任务开始：{TASK_LABELS.get(task, task)} ==========")

        # 清理缓存（等价于插件「清理缓存数据」开关，执行一次后自动关闭）
        if cfg.get("clean_cache"):
            store.cache_clear()
            config.update({"clean_cache": False})
            logger.info("已清理已处理条目缓存")

        cfg = config.get()
        svc = ZvideoService(cfg, logger)

        need_douban = task in ("all", "sync_status", "use_douban_score", "fill_score")
        if task == "all":
            want_sync = bool(cfg.get("sync_douban_status"))
            want_score = bool(cfg.get("use_douban_score"))
            need_douban = want_sync or want_score

        if need_douban:
            try:
                cookies, meta = cookiecloud.get_douban_cookies(cfg)
            except cookiecloud.CookieCloudError as e:
                raise DoubanError(f"获取豆瓣 Cookie 失败：{e}")
            logger.info(
                "已获取豆瓣 Cookie：来源=%s，字段=%s，含 dbcl2=%s"
                % (meta.get("source"), ",".join(meta.get("cookie_names") or []), meta.get("has_dbcl2"))
            )
            if meta.get("source") == "local":
                logger.info(f"CookieCloud 本地数据文件更新时间：{meta.get('file_mtime_str')}，"
                            f"扩展上报时间：{meta.get('update_time')}")
            if not meta.get("has_dbcl2"):
                warnings.append("CookieCloud 中的豆瓣 Cookie 缺少 dbcl2（可能未登录或已失效）")
                logger.warning(warnings[-1])
            client = DoubanClient(cookies)
            try:
                client.refresh_ck()
            except DoubanError as e:
                warnings.append(f"刷新 ck 失败：{e}")
                logger.warning(warnings[-1])
            svc.client = client

        if task == "all":
            if cfg.get("sync_douban_status"):
                r = svc.sync_douban_status()
                w = r.get("watching") or {}
                d = r.get("done") or {}
                summary.append(
                    f"观影状态：在看 +{w.get('synced', 0)}（失败 {w.get('failed', 0)}），已看 +{d.get('synced', 0)}（失败 {d.get('failed', 0)}）"
                )
                messages += r.get("message") or []
            if cfg.get("use_douban_score"):
                r = svc.use_douban_score()
                f = r.get("fill") or {}
                summary.append(
                    f"豆瓣评分：更新 {f.get('updated', 0)}（未找到 {f.get('not_found', 0)}，未变 {f.get('unchanged', 0)}），写回极影视 {r.get('applied', 0)} 条"
                )
                messages += r.get("message") or []
                if r.get("aborted"):
                    raise DoubanBlocked(svc._abort_reason or "豆瓣风控")
            else:
                r = svc.use_tmdb_score()
                summary.append(f"已恢复 TMDB 评分：写回 {r.get('applied', 0)} 条")
        elif task == "sync_status":
            r = svc.sync_douban_status()
            w = r.get("watching") or {}
            d = r.get("done") or {}
            summary.append(
                f"观影状态：在看 +{w.get('synced', 0)}（失败 {w.get('failed', 0)}），已看 +{d.get('synced', 0)}（失败 {d.get('failed', 0)}）"
            )
            messages += r.get("message") or []
            if r.get("aborted"):
                raise DoubanBlocked(svc._abort_reason or "豆瓣风控")
        elif task == "fill_score":
            r = svc.fill_douban_score()
            summary.append(
                f"豆瓣评分：更新 {r.get('updated', 0)}（未找到 {r.get('not_found', 0)}，未变 {r.get('unchanged', 0)}）"
            )
            messages += r.get("message") or []
            if r.get("aborted"):
                raise DoubanBlocked(svc._abort_reason or f"豆瓣风控，剩余 {r.get('remaining', 0)} 条")
        elif task == "use_douban_score":
            r = svc.use_douban_score()
            f = r.get("fill") or {}
            summary.append(
                f"豆瓣评分：更新 {f.get('updated', 0)}，写回极影视 {r.get('applied', 0)} 条"
            )
            messages += r.get("message") or []
            if r.get("aborted"):
                raise DoubanBlocked(svc._abort_reason or "豆瓣风控")
        elif task == "use_tmdb_score":
            r = svc.use_tmdb_score()
            summary.append(f"已恢复 TMDB 评分：写回 {r.get('applied', 0)} 条")

        store.set_state(blocked_until=0, blocked_reason="")
        logger.info("任务完成：" + "；".join(summary))
    except DoubanBlocked as e:
        ok = False
        error = f"豆瓣风控，任务中止：{e}"
        store.set_state(blocked_until=time.time() + 1800, blocked_reason=str(e))
        logger.error(error)
    except DoubanError as e:
        ok = False
        error = str(e)
        logger.error(f"任务失败：{error}")
    except Exception as e:  # noqa
        ok = False
        error = f"{type(e).__name__}: {e}"
        logger.error("任务异常：" + error)
        logger.error(traceback.format_exc())
    finally:
        finished_at = store.now_str()
        store.set_state(
            running=False,
            running_task=None,
            running_since=None,
            last_run={
                "task": task,
                "task_label": TASK_LABELS.get(task, task),
                "started": started_at,
                "finished": finished_at,
                "ok": ok,
                "summary": summary,
                "error": error,
                "warnings": warnings,
            },
        )
        # 通知（原插件只在 notify=true 时发站点消息；单功能版改为可选 Webhook）
        try:
            cfg2 = config.get()
            if cfg2.get("notify") and messages:
                _notify(cfg2, messages)
        except Exception as e:  # noqa
            logger.warning(f"发送通知失败：{e}")
        logger.info(f"========== 任务结束：{'成功' if ok else '失败'} ==========")
        if _lock.locked():
            try:
                _lock.release()
            except RuntimeError:
                pass


def _notify(cfg, messages):
    url = (cfg.get("webhook_url") or "").strip()
    if not url:
        logger.info("已开启通知但未配置 Webhook 地址，跳过发送")
        return
    text = "\n".join(messages)
    try:
        requests.post(url, json={"title": "【极影视助手】", "text": text}, timeout=15)
        logger.info(f"通知已发送，共 {len(messages)} 条")
    except Exception as e:  # noqa
        logger.warning(f"通知发送失败：{e}")


def scheduled_tick():
    started, msg = run_task("all")
    if not started:
        logger.info(f"定时任务跳过：{msg}")


# ---------------- 给 UI 的状态 ----------------

def cookie_status(cfg=None):
    cfg = cfg or config.get()
    out = {"ok": False, "source": None, "error": "", "meta": {}}
    try:
        cookies, meta = cookiecloud.get_douban_cookies(cfg)
        out["ok"] = bool(cookies)
        out["source"] = meta.get("source")
        out["meta"] = meta
        out["cookie_count"] = len(cookies)
    except Exception as e:  # noqa
        out["error"] = str(e)
    out["cookiecloud"] = cookiecloud.cookiecloud_info((cfg.get("cookiecloud") or {}).get("key") or "")
    return out


def test_douban_cookie(keyword: str = "活着"):
    cfg = config.get()
    try:
        cookies, meta = cookiecloud.get_douban_cookies(cfg)
    except Exception as e:  # noqa
        return {"ok": False, "error": f"获取 Cookie 失败：{e}"}
    try:
        res = test_search(cookies, keyword=keyword or "活着")
        res["cookie_source"] = meta.get("source")
        return res
    except DoubanBlocked as e:
        return {"ok": False, "error": f"触发豆瓣风控：{e}"}
    except Exception as e:  # noqa
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}


def build_status():
    cfg = config.get()
    state = store.get_state()
    svc = ZvideoService(cfg, logger)
    sched_info = {}
    if _scheduler is not None:
        sched_info = _scheduler.info()
    next_run = sched_info.get("next_run")
    blocked_until = state.get("blocked_until") or 0
    return {
        "version": __version__,
        "server_time": store.now_str(),
        "running": is_running(),
        "state": state,
        "scheduler": sched_info,
        "next_run": next_run,
        "blocked": blocked_until > time.time(),
        "blocked_reason": state.get("blocked_reason") if blocked_until > time.time() else "",
        "cache_size": store.cache_size(),
        "db": svc.db_stats(),
        "cookie": cookie_status(cfg),
        "config": config.masked_config(cfg),
        "task_labels": TASK_LABELS,
    }


def logs(lines: int = 200):
    return log_tail(lines)
