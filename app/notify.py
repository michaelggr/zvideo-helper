"""通知模块：企业微信群机器人 Webhook + 邮件（沿用 sw-auto-redeem 的 163 SMTP 方案）。

设计原则（与 sw-auto-redeem 一致）：
- 企微群机器人只推「事件」（失败、登录态失效、任务被风控中断），成功但无变化的日常任务不打扰；
- 邮件用于每日汇总；
- 通知失败只记录日志，绝不影响主流程。
"""
import smtplib
from email.header import Header
from email.mime.text import MIMEText
from email.utils import formataddr

import requests

from .logutil import setup as _log_setup

logger = _log_setup()

# 与 sw-auto-redeem 相同的企微群机器人（群机器人只校验 key，不校验可信 IP，家庭宽带换 IP 也不影响）
DEFAULT_WECOM_WEBHOOK = "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=343e0f86-63ec-448b-8b75-67a867fcb7a6"


def _is_wecom(url: str) -> bool:
    return "qyapi.weixin.qq.com" in (url or "")


def send_wecom(url: str, content: str, msg_type: str = "text"):
    """发送企业微信群机器人消息。

    群机器人接口要求 msgtype=text 时用 {"msgtype":"text","text":{"content":...}}，
    markdown 时用 {"msgtype":"markdown","markdown":{"content":...}}。
    """
    content = str(content or "").strip()
    if not content:
        logger.warning("企业微信通知内容为空，跳过发送")
        return False
    if msg_type == "markdown":
        payload = {"msgtype": "markdown", "markdown": {"content": content[:4096]}}
    else:
        payload = {"msgtype": "text", "text": {"content": content[:2048]}}
    try:
        resp = requests.post(url, json=payload, timeout=(5, 15))
        try:
            data = resp.json()
        except ValueError:
            logger.warning("企业微信通知返回非 JSON：%s", resp.text[:200])
            return False
        if data.get("errcode") != 0:
            logger.warning("企业微信通知失败：%s", data)
            return False
        logger.info("企业微信通知发送成功")
        return True
    except requests.RequestException as e:
        logger.warning("企业微信通知异常：%s", e)
        return False


def send_generic_webhook(url: str, title: str, text: str):
    """通用 Webhook（自建服务等）：POST JSON {title, text}。"""
    try:
        requests.post(url, json={"title": title, "text": text}, timeout=15)
        logger.info("Webhook 通知已发送")
        return True
    except requests.RequestException as e:
        logger.warning("Webhook 通知发送失败：%s", e)
        return False


def send_email(cfg: dict, subject: str, message: str):
    """163 邮箱 SMTP（参考 sw-auto-redeem 的 send_email.py）。失败只记录日志。"""
    sender = (cfg.get("email_sender") or "").strip()
    password = (cfg.get("email_password") or "").strip()
    raw_receiver = cfg.get("email_receiver") or ""
    receivers = [a.strip() for a in str(raw_receiver).replace("，", ",").split(",") if a.strip() and "@" in a.strip()]
    if not sender or not password or not receivers:
        logger.warning("邮件通知未配置完整（发件/授权码/收件），跳过发送")
        return False
    msg = MIMEText(str(message), "plain", "utf-8")
    msg["From"] = formataddr(("极影视助手", sender))
    msg["To"] = ", ".join(receivers)
    msg["Subject"] = Header(str(subject), "utf-8")
    try:
        with smtplib.SMTP_SSL("smtp.163.com", 465, timeout=15) as server:
            server.login(sender, password)
            server.sendmail(sender, receivers, msg.as_string())
        logger.info("邮件通知发送成功 -> %s", ", ".join(receivers))
        return True
    except Exception as e:  # noqa
        logger.warning("邮件通知发送失败：%s", e)
        return False


def notify(cfg: dict, subject: str, content: str, level: str = "important"):
    """统一出口。

    level:
      all        —— 任何情况都发
      important  —— 仅失败/异常/登录态变化（默认）
      failure    —— 仅失败
    """
    url = (cfg.get("webhook_url") or "").strip() or DEFAULT_WECOM_WEBHOOK
    try:
        if _is_wecom(url):
            send_wecom(url, content, msg_type="text")
        else:
            send_generic_webhook(url, subject, content)
    except Exception as e:  # noqa
        logger.warning("通知发送异常：%s", e)

    if cfg.get("email_notify"):
        try:
            send_email(cfg, subject, content)
        except Exception as e:  # noqa
            logger.warning("邮件通知异常：%s", e)


def should_notify(cfg: dict, level: str = "important") -> bool:
    """按 notify_level 与 notify 开关判断本次是否需要推送。

    level:
      success   —— 任务正常完成
      failure   —— 任务失败
      important —— 登录态失效、风控中断等需要人关注的事件
    """
    if not cfg.get("notify"):
        return False
    want = (cfg.get("notify_level") or "important").strip().lower()
    if want == "all":
        return True
    if want == "failure":
        return level == "failure"
    # important（默认）：只推失败与需要关注的事件，正常完成不打扰
    return level in ("important", "failure")
