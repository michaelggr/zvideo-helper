"""APScheduler 定时器：按 config.cron（5 段 crontab，Asia/Shanghai）触发。"""
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

from . import config, runner
from .logutil import setup as _log_setup

logger = _log_setup()

JOB_ID = "zvideo"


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
        try:
            self.sched.remove_job(JOB_ID)
        except Exception:
            pass
        if not cfg.get("enabled"):
            logger.info("插件未启用（enabled=false），不注册定时任务")
            return
        cron = (cfg.get("cron") or "").strip()
        if not cron:
            logger.info("未配置执行周期（cron），不注册定时任务")
            return
        try:
            trig = CronTrigger.from_crontab(cron, timezone="Asia/Shanghai")
            self.sched.add_job(
                runner.scheduled_tick,
                trigger=trig,
                id=JOB_ID,
                name="极影视助手",
                max_instances=1,
                coalesce=True,
                misfire_grace_time=600,
            )
            logger.info(f"定时任务已注册：cron='{cron}'（Asia/Shanghai）")
        except Exception as e:  # noqa
            self.last_error = f"cron 表达式不合法：{e}"
            logger.error(self.last_error)

    def info(self):
        out = {"enabled": bool(config.get().get("enabled")), "cron": config.get().get("cron"),
               "next_run": None, "error": self.last_error}
        try:
            job = self.sched.get_job(JOB_ID)
            if job and job.next_run_time:
                out["next_run"] = job.next_run_time.strftime("%Y-%m-%d %H:%M:%S")
        except Exception:
            pass
        return out
