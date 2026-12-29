"""日志：写入 /data/logs/app.log 并保留内存环形缓冲供 Web 查看。"""
import logging
import threading
from collections import deque
from logging.handlers import RotatingFileHandler

from . import config

_RING = deque(maxlen=3000)
_RING_LOCK = threading.Lock()


class RingHandler(logging.Handler):
    def emit(self, record):
        try:
            msg = self.format(record)
            with _RING_LOCK:
                _RING.append(msg)
        except Exception:
            pass


def setup():
    config.ensure_dirs()
    logger = logging.getLogger("zvideo")
    if logger.handlers:
        return logger
    logger.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", "%Y-%m-%d %H:%M:%S")

    fh = RotatingFileHandler(
        config.PATHS["logs"] / "app.log", maxBytes=5 * 1024 * 1024, backupCount=5, encoding="utf-8"
    )
    fh.setFormatter(fmt)
    logger.addHandler(fh)

    sh = logging.StreamHandler()
    sh.setFormatter(fmt)
    logger.addHandler(sh)

    rh = RingHandler()
    rh.setFormatter(fmt)
    logger.addHandler(rh)

    # 压掉第三方库的噪音
    for noisy in ("apscheduler", "urllib3", "requests"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    return logger


def tail(lines=200):
    with _RING_LOCK:
        items = list(_RING)[-lines:]
    return "\n".join(items)
