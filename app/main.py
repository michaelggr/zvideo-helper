"""Web 入口：管理界面 + JSON API + CookieCloud 兼容服务端。"""
import gzip
import json
import os
import time
from pathlib import Path

from flask import Flask, abort, jsonify, render_template, request

from . import __version__, config, cookiecloud, logutil, notify as notify_mod, runner
from .logutil import setup as _log_setup
from .scheduler import Scheduler

logger = _log_setup()
scheduler = Scheduler()


def _read_json_body():
    """支持 gzip 的 JSON 请求体（CookieCloud 浏览器扩展会用 gzip）。"""
    raw = request.get_data() or b""
    enc = (request.headers.get("Content-Encoding") or "").lower()
    if "gzip" in enc and raw:
        try:
            raw = gzip.decompress(raw)
        except OSError:
            pass
    if not raw:
        return {}
    try:
        return json.loads(raw.decode("utf-8"))
    except Exception:
        return None


def create_app():
    config.load()
    logutil.setup()

    app = Flask(
        __name__,
        template_folder=str(Path(__file__).resolve().parent / "templates"),
    )
    app.json.ensure_ascii = False

    # ---------------- 页面 ----------------
    @app.get("/")
    def index():
        return render_template("index.html", version=__version__)

    @app.get("/healthz")
    def healthz():
        return jsonify({"ok": True, "version": __version__})

    # ---------------- 管理 API ----------------
    @app.get("/api/status")
    def api_status():
        return jsonify(runner.build_status())

    @app.get("/api/config")
    def api_get_config():
        return jsonify(config.masked_config())

    @app.post("/api/config")
    def api_set_config():
        body = request.get_json(silent=True) or {}
        patch = {}
        bool_fields = ("enabled", "notify", "sync_douban_status", "clean_cache",
                       "use_douban_score", "onlyonce", "keepalive_enabled", "email_notify")
        for k in bool_fields:
            if k in body:
                patch[k] = bool(body[k])
        if "cron" in body:
            patch["cron"] = str(body["cron"] or "").strip()
        if "db_path" in body:
            patch["db_path"] = str(body["db_path"] or "").strip() or "/zvideo/zvideo.db"
        if "douban_score_update_days" in body:
            try:
                patch["douban_score_update_days"] = max(0, int(body["douban_score_update_days"] or 0))
            except (TypeError, ValueError):
                return jsonify({"ok": False, "error": "豆瓣评分更新周期必须是整数"}), 400
        if "query_interval" in body:
            try:
                patch["query_interval"] = max(0.0, float(body["query_interval"] if body["query_interval"] not in (None, "") else 10))
            except (TypeError, ValueError):
                return jsonify({"ok": False, "error": "请求间隔必须是数字"}), 400
        if "max_queries_per_run" in body:
            try:
                v = body["max_queries_per_run"]
                patch["max_queries_per_run"] = max(0, int(v if v not in (None, "") else 0))
            except (TypeError, ValueError):
                return jsonify({"ok": False, "error": "单次请求上限必须是整数"}), 400
        if "keepalive_interval_hours" in body:
            try:
                v = body["keepalive_interval_hours"]
                patch["keepalive_interval_hours"] = max(6.0, float(v if v not in (None, "") else 24))
            except (TypeError, ValueError):
                return jsonify({"ok": False, "error": "保活间隔必须是数字（小时）"}), 400
        if "webhook_url" in body:
            patch["webhook_url"] = str(body["webhook_url"] or "").strip()
        if "random_delay_minutes" in body:
            try:
                patch["random_delay_minutes"] = max(0, int(body["random_delay_minutes"] or 0))
            except (TypeError, ValueError):
                return jsonify({"ok": False, "error": "随机延后分钟数必须是整数"}), 400
        if "notify_level" in body:
            v = str(body["notify_level"] or "").strip().lower()
            if v not in ("all", "important", "failure"):
                return jsonify({"ok": False, "error": "通知级别只能是 all / important / failure"}), 400
            patch["notify_level"] = v
        for k in ("email_sender", "email_receiver"):
            if k in body:
                patch[k] = str(body[k] or "").strip()
        if "email_password" in body:
            v = str(body["email_password"] or "").strip()
            if v:  # 空密码表示不修改
                patch["email_password"] = v
        if "cookie" in body:
            v = body["cookie"]
            patch["cookie"] = str(v).strip() if v and str(v).strip() else None
        if isinstance(body.get("cookiecloud"), dict):
            cc = {}
            for k in ("key", "password", "host"):
                if k in body["cookiecloud"]:
                    v = str(body["cookiecloud"][k] or "").strip()
                    if k == "password" and v == "":
                        continue  # 空密码表示不修改
                    cc[k] = v
            if "enable_local" in body["cookiecloud"]:
                cc["enable_local"] = bool(body["cookiecloud"]["enable_local"])
            patch["cookiecloud"] = cc

        cfg = config.update(patch)

        # 兼容原插件「立即运行一次」：保存时若勾选 onlyonce 就马上跑一轮并自动关掉
        if cfg.get("onlyonce"):
            config.update({"onlyonce": False})
            runner.run_task("all")
        # cron / enabled 变了就重载定时器
        try:
            scheduler.reload()
        except Exception as e:  # noqa
            logger.error(f"重载定时任务失败：{e}")
        return jsonify({"ok": True, "config": config.masked_config(config.get())})

    @app.post("/api/run")
    def api_run():
        body = request.get_json(silent=True) or {}
        task = body.get("task") or "all"
        started, msg = runner.run_task(task)
        return jsonify({"ok": started, "message": msg}), (200 if started else 409)

    @app.get("/api/logs")
    def api_logs():
        try:
            n = min(2000, max(10, int(request.args.get("lines", 200))))
        except ValueError:
            n = 200
        return jsonify({"lines": n, "text": runner.logs(n)})

    @app.post("/api/test_cookie")
    def api_test_cookie():
        body = request.get_json(silent=True) or {}
        keyword = (body.get("keyword") or "活着").strip() or "活着"
        res = runner.test_douban_cookie(keyword)
        return jsonify(res)

    @app.post("/api/keepalive")
    def api_keepalive():
        """立即检测一次豆瓣登录态（只发 1 个请求到 /mine/）。"""
        res = runner.keepalive_once(manual=True)
        return jsonify(res)

    @app.post("/api/test_notify")
    def api_test_notify():
        """测试通知通道（企微群机器人 / 邮件）。"""
        cfg = config.get()
        body = request.get_json(silent=True) or {}
        level = (body.get("level") or "important").strip().lower()
        content = (body.get("content") or "这是一条来自极影视助手·单功能版的测试通知 ✅").strip()
        subject = "【极影视助手】测试通知"
        try:
            url = (cfg.get("webhook_url") or "").strip() or notify_mod.DEFAULT_WECOM_WEBHOOK
            if notify_mod._is_wecom(url):
                ok = notify_mod.send_wecom(url, content, msg_type="text")
            else:
                ok = notify_mod.send_generic_webhook(url, subject, content)
            mail_ok = None
            if cfg.get("email_notify"):
                mail_ok = notify_mod.send_email(cfg, subject, content)
            return jsonify({"ok": bool(ok), "webhook": bool(ok), "email": mail_ok,
                            "webhook_url": url, "message": content})
        except Exception as e:  # noqa
            return jsonify({"ok": False, "error": f"{type(e).__name__}: {e}"}), 500

    # ---------------- CookieCloud 兼容服务端 ----------------
    # MoviePilot v2.2.4 的路径是 /cookiecloud/update、/cookiecloud/get/<uuid>
    # 标准 CookieCloud 是 /update、/get/<uuid>，这里两套都支持。
    def cc_hello():
        return app.response_class("Hello ZVideoHelper! COOKIECLOUD API = /cookiecloud\n", mimetype="text/plain")

    def cc_update():
        data = _read_json_body()
        if not isinstance(data, dict):
            return jsonify({"action": "error", "message": "invalid json"}), 400
        uuid = data.get("uuid") or ""
        encrypted = data.get("encrypted") or ""
        try:
            cookiecloud.save_upload(uuid, encrypted, extra={"crypto_type": data.get("crypto_type") or data.get("cryptoType")})
        except cookiecloud.CookieCloudError as e:
            return jsonify({"action": "error", "message": str(e)}), 400
        logger.info(f"CookieCloud 上传成功：uuid={uuid}，密文长度={len(encrypted)}")
        return jsonify({"action": "done"})

    def cc_get(uuid):
        try:
            data = cookiecloud.load_upload(uuid)
        except FileNotFoundError:
            return jsonify({"error": "not found"}), 404
        except cookiecloud.CookieCloudError as e:
            return jsonify({"error": str(e)}), 400
        if request.method == "POST":
            body = _read_json_body() or {}
            password = body.get("password") or ""
            try:
                payload = cookiecloud.decrypt_payload(
                    data.get("encrypted") or "", uuid, password, data.get("crypto_type")
                )
                return jsonify(payload)
            except Exception as e:  # noqa
                return jsonify({"error": f"decrypt failed: {e}"}), 400
        return jsonify(data)

    for i, prefix in enumerate(("/cookiecloud", "")):
        if prefix:
            app.add_url_rule(prefix + "/", f"cc_hello_{i}", cc_hello, methods=["GET", "POST"])
        app.add_url_rule(prefix + "/update", f"cc_update_{i}", cc_update, methods=["POST"])
        app.add_url_rule(prefix + "/get/<uuid>", f"cc_get_{i}", cc_get, methods=["GET", "POST"])

    return app


def main():
    cfg = config.load()
    logutil.setup()
    logger.info(f"极影视助手·单功能版 v{__version__} 启动，数据目录：{config.DATA_DIR}")
    # 启动时确保服务端会话已初始化（首次部署会从 CookieCloud 导入一次种子，之后不再依赖它）
    try:
        _, _meta = cookiecloud.get_douban_cookies(cfg, persist=True)
        if _meta.get("seeded_from_cookiecloud"):
            logger.info("启动时已从 CookieCloud 导入豆瓣 Cookie 到服务端会话")
        elif _meta.get("source") == "session":
            logger.info("启动时已加载服务端豆瓣会话（/data/session.json）")
    except Exception as e:  # noqa
        logger.warning(f"启动时初始化豆瓣会话失败（稍后运行任务时会重试）：{e}")
    app = create_app()
    scheduler.start()
    runner.set_scheduler(scheduler)

    # 首次启动若带着 onlyonce=true（原插件语义），立刻跑一次并复位
    if cfg.get("onlyonce"):
        config.update({"onlyonce": False})
        runner.run_task("all")

    host = os.environ.get("HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", "8000"))

    try:
        from waitress import serve
        logger.info(f"Web 服务监听 {host}:{port}（waitress）")
        serve(app, host=host, port=port, threads=8)
    except ImportError:
        logger.info(f"Web 服务监听 {host}:{port}（flask 开发服务器）")
        app.run(host=host, port=port, threaded=True)


if __name__ == "__main__":
    main()
