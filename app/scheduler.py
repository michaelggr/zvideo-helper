"""APScheduler 定时器：按 config.cron（5 段 crontab，Asia/Shanghai）触发。"""
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

from . import config, runner
from .logutil import setup as _log_setup

logger = _log_setup()

JOB_ID = "zvideo"
KA_JOB_ID = "zvideo-keepalive"


class Scheduler:
    def __init__(self):
        self.sched = BackgroundScheduler(timezone="Asia/Shanghai")
        self._started = False
        self.last_error = ""

    def start(self):
        if not self._started:
            self.sched.start()
            self._started = True
        self.reload()

    def reload(self):
        cfg = config.get()
        self.last_error = ""
        for jid in (JOB_ID, KA_JOB_ID):
            try:
                self.sched.remove_job(jid)
            except Exception:
                pass
        if not cfg.get("enabled"):
            logger.info("插件未启用（enabled=false），不注册定时任务")
            return
        cron = (cfg.get("cron") or "").strip()
        if cron:
            try:
                try:
                    delay = max(0, int(cfg.get("random_delay_minutes") or 0))
                except (TypeError, ValueError):
                    delay = 0
                # jitter 必须传给 Trigger 本身：add_job 的 trigger_args 只有在 trigger 是
                # 字符串/类时才会被用来构造触发器，传入实例时会被直接忽略。
                trig = CronTrigger.from_crontab(cron, timezone="Asia/Shanghai")
                if delay > 0:
                    trig.jitter = delay * 60
                self.sched.add_job(
                    runner.scheduled_tick,
                    trigger=trig,
                    id=JOB_ID,
                    name="极影视助手",
                    max_instances=1,
                    coalesce=True,
                    misfire_grace_time=600,
                )
                if delay > 0:
                    logger.info(
                        f"定时任务已注册：cron='{cron}'（Asia/Shanghai），触发后随机延后 0~{delay} 分钟"
                        f"（实际落在整点之后，避免整点请求扎堆）"
                    )
                else:
                    logger.info(f"定时任务已注册：cron='{cron}'（Asia/Shanghai）")
            except Exception as e:  # noqa
                self.last_error = f"cron 表达式不合法：{e}"
                logger.error(self.last_error)
        else:
            logger.info("未配置执行周期（cron），不注册定时任务")

        # 低频保活：每天 09:23 起随机延迟 0~60 分钟检查一次登录态；
        # 若最近 keepalive_interval_hours 小时内已有豆瓣访问（任务/保活），此次会自动跳过。
        if cfg.get("keepalive_enabled", True):
            try:
                ka_trig = CronTrigger(hour="9", minute="23", timezone="Asia/Shanghai")
                ka_trig.jitter = 3600  # 同样要设在 Trigger 上，随机延后 0~60 分钟
                self.sched.add_job(
                    runner.scheduled_keepalive_tick,
                    trigger=ka_trig,
                    id=KA_JOB_ID,
                    name="豆瓣登录态保活",
                    max_instances=1,
                    coalesce=True,
                    misfire_grace_time=7200,
                )
                logger.info("登录态保活已注册：每天 09:23 起随机延后最多 1 小时；近期已有豆瓣访问则自动跳过")
            except Exception as e:  # noqa
                logger.error(f"注册保活任务失败：{e}")

    def info(self):
        cfg = config.get()
        out = {"enabled": bool(cfg.get("enabled")), "cron": cfg.get("cron"),
               "next_run": None, "error": self.last_error,
               "keepalive_enabled": bool(cfg.get("keepalive_enabled", True)),
               "keepalive_next_run": None}
        try:
            job = self.sched.get_job(JOB_ID)
            if job and job.next_run_time:
                out["next_run"] = job.next_run_time.strftime("%Y-%m-%d %H:%M:%S")
        except Exception:
            pass
        try:
            job = self.sched.get_job(KA_JOB_ID)
            if job and job.next_run_time:
                out["keepalive_next_run"] = job.next_run_time.strftime("%Y-%m-%d %H:%M:%S")
        except Exception:
            pass
        return out
