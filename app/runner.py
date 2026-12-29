"""任务调度执行器：串行执行同步任务、维护运行状态、组装前端所需状态。"""
import threading
import time
import traceback

import requests

from . import __version__, config, cookiecloud, notify as notify_mod, session as session_store, store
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
_ka_lock = threading.Lock()
_scheduler = None  # 由 scheduler.py 注入

# 豆瓣风控冷却时间逐次升级：30 分钟 → 2 小时 → 6 小时 → 12 小时
_COOLDOWNS = (1800, 7200, 21600, 43200)


def _cooldown_seconds(blocks: int) -> int:
    blocks = max(1, int(blocks or 1))
    return _COOLDOWNS[min(blocks - 1, len(_COOLDOWNS) - 1)]


def _persist_client(client):
    """把本次与豆瓣交互得到的 Cookie / 请求时间写回服务端会话。"""
    if client is None:
        return
    try:
        changed = dict(getattr(client, "new_cookies", None) or {})
        exp = float(getattr(client, "dbcl2_expires_at", 0) or 0)
        if changed or exp:
            session_store.merge(changed, dbcl2_expires_at=exp)
        if getattr(client, "request_count", 0) > 0:
            session_store.touch_request()
        if getattr(client, "login_invalidated", False):
            session_store.set_login(False, note="豆瓣响应中出现 dbcl2=deleted")
    except Exception as e:  # noqa
        logger.warning(f"保存豆瓣会话失败：{e}")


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
    client = None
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
                cookies, meta = cookiecloud.get_douban_cookies(cfg, persist=True)
            except cookiecloud.CookieCloudError as e:
                raise DoubanError(f"获取豆瓣 Cookie 失败：{e}")
            sess = session_store.snapshot()
            # 上次保活/检测已确认登录失效时，不再徒劳刷豆瓣（避免触发风控）；重新登录或更新 Cookie 后自动解除
            if (meta.get("source") != "manual" and sess.get("login_ok") is False
                    and not meta.get("seeded_from_cookiecloud")):
                msg = ("豆瓣登录态已失效（上次检测未通过）：请在浏览器重新登录一次后更新 Cookie，"
                       "或把新的豆瓣 Cookie 粘贴到面板『豆瓣 Cookie』，保存后点『检测登录态』")
                warnings.append(msg)
                raise DoubanError(msg)
            logger.info(
                "已获取豆瓣 Cookie：来源=%s，字段=%s，含 dbcl2=%s"
                % (meta.get("source"), ",".join(meta.get("cookie_names") or []), meta.get("has_dbcl2"))
            )
            if meta.get("seeded_from_cookiecloud"):
                logger.info("已从 CookieCloud 导入新的豆瓣 Cookie 到服务端会话（/data/session.json）")
            elif meta.get("source") == "session":
                if meta.get("cookiecloud_error"):
                    logger.info(f"CookieCloud 暂不可用（{meta.get('cookiecloud_error')}），继续使用服务端会话")
                else:
                    logger.info("使用服务端会话 Cookie（无需浏览器在线）")
            if not meta.get("has_dbcl2"):
                warnings.append("当前豆瓣 Cookie 缺少 dbcl2（可能未登录或已失效）")
                logger.warning(warnings[-1])
            client = DoubanClient(cookies)
            try:
                client.refresh_ck()
            except DoubanError as e:
                warnings.append(f"准备 ck 失败：{e}")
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
                if r.get("budget_exhausted"):
                    summary.append(f"本轮已达单次请求上限（{svc.max_queries} 条），剩余条目下次继续")
                messages += r.get("message") or []
            if cfg.get("use_douban_score"):
                r = svc.use_douban_score()
                f = r.get("fill") or {}
                summary.append(
                    f"豆瓣评分：更新 {f.get('updated', 0)}（未找到 {f.get('not_found', 0)}，未变 {f.get('unchanged', 0)}），写回极影视 {r.get('applied', 0)} 条"
                )
                if f.get("budget_exhausted"):
                    summary.append(f"评分更新已达单次请求上限（{svc.max_queries} 条），剩余 {f.get('remaining', 0)} 条下次继续")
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
            if r.get("budget_exhausted"):
                summary.append(f"本轮已达单次请求上限（{svc.max_queries} 条），剩余条目下次继续")
            messages += r.get("message") or []
            if r.get("aborted"):
                raise DoubanBlocked(svc._abort_reason or "豆瓣风控")
        elif task == "fill_score":
            r = svc.fill_douban_score()
            summary.append(
                f"豆瓣评分：更新 {r.get('updated', 0)}（未找到 {r.get('not_found', 0)}，未变 {r.get('unchanged', 0)}）"
            )
            if r.get("budget_exhausted"):
                summary.append(f"已达单次请求上限（{svc.max_queries} 条），剩余 {r.get('remaining', 0)} 条下次继续")
            messages += r.get("message") or []
            if r.get("aborted"):
                raise DoubanBlocked(svc._abort_reason or f"豆瓣风控，剩余 {r.get('remaining', 0)} 条")
        elif task == "use_douban_score":
            r = svc.use_douban_score()
            f = r.get("fill") or {}
            summary.append(
                f"豆瓣评分：更新 {f.get('updated', 0)}，写回极影视 {r.get('applied', 0)} 条"
            )
            if f.get("budget_exhausted"):
                summary.append(f"评分更新已达单次请求上限（{svc.max_queries} 条），剩余 {f.get('remaining', 0)} 条下次继续")
            messages += r.get("message") or []
            if r.get("aborted"):
                raise DoubanBlocked(svc._abort_reason or "豆瓣风控")
        elif task == "use_tmdb_score":
            r = svc.use_tmdb_score()
            summary.append(f"已恢复 TMDB 评分：写回 {r.get('applied', 0)} 条")

        store.set_state(blocked_until=0, blocked_reason="", consecutive_blocks=0)
        logger.info("任务完成：" + "；".join(summary))
    except DoubanBlocked as e:
        ok = False
        st = store.get_state()
        n = int(st.get("consecutive_blocks") or 0) + 1
        cooldown = _cooldown_seconds(n)
        store.set_state(blocked_until=time.time() + cooldown, blocked_reason=str(e), consecutive_blocks=n)
        error = f"豆瓣风控，任务中止（已冷却 {int(cooldown // 60)} 分钟）：{e}"
        logger.error(error)
        try:
            _push(config.get(), "【极影视助手】豆瓣风控，任务已暂停",
                   error + "\n已自动冷却，剩余条目下次继续。", level="important")
        except Exception:  # noqa
            pass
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
        _persist_client(client)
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
        # 通知（原插件只在 notify=true 时发站点消息；单功能版改为企微群机器人 / 邮件）
        try:
            cfg2 = config.get()
            if ok:
                # 成功：默认不打扰（notify_level=all 时才每次都推）
                detail = "；".join(summary)
                if messages:
                    detail += "\n" + "\n".join(messages[:20])
                    if len(messages) > 20:
                        detail += f"\n…… 其余 {len(messages) - 20} 条见面板日志"
                _push(cfg2, "【极影视助手】任务完成", detail, level="success")
            else:
                detail = error or "未知错误"
                if summary:
                    detail += "\n" + "；".join(summary)
                _push(cfg2, "【极影视助手】任务失败", detail, level="failure")
        except Exception as e:  # noqa
            logger.warning(f"发送通知失败：{e}")
        logger.info(f"========== 任务结束：{'成功' if ok else '失败'} ==========")
        if _lock.locked():
            try:
                _lock.release()
            except RuntimeError:
                pass


def keepalive_once(manual: bool = False):
    """低频登录态探活（默认一天最多发一次请求；若最近已有豆瓣访问则跳过）。

    仅访问 https://www.douban.com/mine/ 一次：302 → /people/<uid>/ 表示登录有效。
    """
    cfg = config.get()
    sess = session_store.snapshot()
    now = time.time()
    try:
        hours = max(6.0, float(cfg.get("keepalive_interval_hours") or 24))
    except (TypeError, ValueError):
        hours = 24.0

    if not manual:
        if not cfg.get("keepalive_enabled", True):
            return {"ok": True, "state": "skipped", "message": "未开启登录态保活"}
        if not cfg.get("enabled", True):
            return {"ok": True, "state": "skipped", "message": "插件未启用"}
        st = store.get_state()
        if (st.get("blocked_until") or 0) > now:
            return {"ok": True, "state": "skipped", "message": "风控冷却中，跳过本次保活"}
        last = max(float(sess.get("last_request_at") or 0), float(sess.get("last_keepalive_at") or 0))
        if last and (now - last) < hours * 3600:
            return {"ok": True, "state": "skipped",
                    "message": f"最近 {hours:g} 小时内已有豆瓣访问，无需额外保活"}

    if is_running():
        return {"ok": False, "state": "skipped", "message": "有任务正在运行，稍后再试"}
    if not _ka_lock.acquire(blocking=False):
        return {"ok": False, "state": "skipped", "message": "已有保活检测在进行中"}

    client = None
    try:
        try:
            cookies, meta = cookiecloud.get_douban_cookies(cfg, persist=True)
        except Exception as e:  # noqa
            session_store.record_keepalive_error(f"获取 Cookie 失败：{e}")
            logger.warning(f"登录态保活失败：获取 Cookie 失败：{e}")
            return {"ok": False, "state": "error", "message": f"获取 Cookie 失败：{e}"}
        client = DoubanClient(cookies)
        try:
            res = client.check_login()
        except Exception as e:  # noqa
            _persist_client(client)
            session_store.record_keepalive_error(str(e))
            logger.warning(f"登录态保活请求失败：{e}")
            return {"ok": False, "state": "error", "message": str(e)}
        _persist_client(client)

        state = res.get("state")
        uid = res.get("uid") or ""
        if state == "valid":
            was_ok = sess.get("login_ok")
            session_store.record_keepalive("valid", now, "", uid=uid, login_ok=True)
            store.set_state(blocked_until=0, blocked_reason="", consecutive_blocks=0)
            if was_ok is False:
                logger.info(f"豆瓣登录态已恢复（UID {uid or '未知'}）")
                _push(cfg, "【极影视助手】豆瓣登录态已恢复", f"豆瓣登录态已恢复（UID {uid or '未知'}）", level="important")
            else:
                logger.info(f"登录态保活：豆瓣登录有效（UID {uid or '未知'}）")
            return {"ok": True, "state": "valid", "uid": uid, "message": f"豆瓣登录有效（UID {uid or '未知'}）"}
        if state == "invalid":
            session_store.record_keepalive("invalid", now, res.get("detail") or "", uid="", login_ok=False)
            msg = ("豆瓣登录态已失效：请在浏览器重新登录一次（CookieCloud 会自动上传新的 dbcl2），"
                   "或在面板粘贴新的豆瓣 Cookie 后点『检测登录态』")
            logger.warning(msg)
            if sess.get("login_ok") is not False:
                _push(cfg, "【极影视助手】豆瓣登录态失效", msg, level="important")
            return {"ok": False, "state": "invalid", "message": "豆瓣登录已失效，请更新 Cookie"}
        if state == "blocked":
            store.set_state(blocked_until=now + 6 * 3600, blocked_reason=f"保活检测触发豆瓣风控：{res.get('detail') or ''}")
            session_store.record_keepalive("blocked", now, res.get("detail") or "")
            logger.warning("登录态保活触发豆瓣风控，已暂停 6 小时，不再重试")
            return {"ok": False, "state": "blocked", "message": "触发豆瓣风控，已暂停 6 小时"}
        session_store.record_keepalive("unknown", now, res.get("detail") or "")
        logger.warning(f"登录态保活：无法判断登录状态（{res.get('detail') or '未知响应'}）")
        return {"ok": False, "state": "unknown", "message": f"无法判断登录状态：{res.get('detail') or ''}"}
    finally:
        try:
            _ka_lock.release()
        except RuntimeError:
            pass


def _safe_notify(cfg, messages):
    try:
        if cfg.get("notify") and messages:
            _notify(cfg, messages)
    except Exception as e:  # noqa
        logger.warning(f"发送通知失败：{e}")


def _push(cfg, subject, content, level="important"):
    """按 notify_level 判断后推送通知，失败不影响主流程。"""
    try:
        if not notify_mod.should_notify(cfg, level):
            return
        notify_mod.notify(cfg, subject, content, level=level)
    except Exception as e:  # noqa
        logger.warning(f"发送通知失败：{e}")


def scheduled_keepalive_tick():
    try:
        r = keepalive_once(manual=False)
        if r.get("state") != "skipped":
            logger.info(f"定时保活结果：{r.get('message') or r.get('state')}")
    except Exception as e:  # noqa
        logger.warning(f"定时保活异常：{e}")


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
    info = session_store.info(cfg)
    out = {"ok": False, "source": None, "error": "", "meta": {}}
    if info.get("ready"):
        out["ok"] = True
        out["source"] = "session"
        out["cookie_count"] = info.get("cookie_count")
        out["meta"] = {
            "source": "session",
            "seed_source": info.get("seed_source") or "",
            "cookie_names": info.get("cookie_names") or [],
            "has_dbcl2": info.get("has_dbcl2"),
            "has_ck": info.get("has_ck"),
        }
    else:
        try:
            cookies, meta = cookiecloud.get_douban_cookies(cfg, persist=False)
            out["ok"] = bool(cookies)
            out["source"] = meta.get("source")
            out["meta"] = {k: meta.get(k) for k in ("source", "cookie_names", "has_dbcl2", "has_ck",
                                                     "dbcl2_expires_at", "cc_update_time", "cc_file_mtime_str")}
            out["cookie_count"] = len(cookies)
        except Exception as e:  # noqa
            out["error"] = str(e)
    out["keepalive"] = info
    out["cookiecloud"] = cookiecloud.cookiecloud_info((cfg.get("cookiecloud") or {}).get("key") or "")
    return out


def test_douban_cookie(keyword: str = "活着"):
    cfg = config.get()
    try:
        cookies, meta = cookiecloud.get_douban_cookies(cfg, persist=False)
    except Exception as e:  # noqa
        return {"ok": False, "error": f"获取 Cookie 失败：{e}"}
    try:
        res = test_search(cookies, keyword=keyword or "活着")
        new_cookies = res.pop("new_cookies", None) or {}
        exp = res.pop("dbcl2_expires_at", 0) or 0
        req_count = res.pop("request_count", 0) or 0
        invalidated = res.pop("login_invalidated", False)
        if new_cookies or exp:
            session_store.merge(new_cookies, dbcl2_expires_at=exp)
        if req_count:
            session_store.touch_request()
        if invalidated:
            session_store.set_login(False, note="测试时豆瓣返回 dbcl2=deleted")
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
        "blocked_until": store_fmt_ts(blocked_until) if blocked_until > time.time() else "",
        "blocked_reason": state.get("blocked_reason") if blocked_until > time.time() else "",
        "cache_size": store.cache_size(),
        "db": svc.db_stats(),
        "cookie": cookie_status(cfg),
        "session": session_store.info(cfg),
        "config": config.masked_config(cfg),
        "task_labels": TASK_LABELS,
    }


def store_fmt_ts(ts):
    try:
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(ts)))
    except Exception:
        return ""


def logs(lines: int = 200):
    return log_tail(lines)
