"""CookieCloud 兼容服务端 + 客户端。

兼容 MoviePilot v2.2.4 自带的 CookieCloud 服务端（app/api/servcookie.py）：
  POST /cookiecloud/update        {"uuid","encrypted",...}   保存加密数据到 /data/cookies/<uuid>.json
  GET  /cookiecloud/get/<uuid>                               返回 {"encrypted": ...}
  POST /cookiecloud/get/<uuid>   {"password"}                返回解密后的结构
同时兼容标准 CookieCloud 接口路径（去掉 /cookiecloud 前缀）。

客户端部分等价于 MoviePilot 的 app/helper/cookiecloud.py + app/plugins/zvideohelper/DoubanHelper.py，
但直接从 cookie_data 结构化构建 Cookie，避免 SimpleCookie 解析截断特殊字符。
"""
import base64
import hashlib
import json
import os
import re
import time

import requests
from Crypto.Cipher import AES

from . import config, session as session_store
from .logutil import setup as _log_setup

logger = _log_setup()

IGNORE_COOKIES = {
    "CookieAutoDeleteBrowsingDataCleanup",
    "CookieAutoDeleteCleaningDiscarded",
    "SL_GWPT_Show_Hide_tmp",
}


class CookieCloudError(Exception):
    pass


# ---------------- 加解密（CryptoJS 兼容） ----------------

def cc_key(uuid: str, password: str) -> str:
    """CookieCloud 密钥：md5(uuid-password) 前 16 位。"""
    return hashlib.md5(f"{uuid}-{password}".encode("utf-8")).hexdigest()[:16]


def _evp_bytes_to_key(password: bytes, salt: bytes, key_len=32, iv_len=16):
    d = b""
    prev = b""
    while len(d) < key_len + iv_len:
        prev = hashlib.md5(prev + password + salt).digest()
        d += prev
    return d[:key_len], d[key_len:key_len + iv_len]


def _unpad(data: bytes) -> bytes:
    if not data:
        return data
    pad = data[-1]
    if 1 <= pad <= 16 and data[-pad:] == bytes([pad]) * pad:
        return data[:-pad]
    return data


def decrypt_legacy(encrypted_b64: str, passphrase: str) -> str:
    """CryptoJS AES.encrypt(text, passphrase).toString() → OpenSSL Salted__ 格式。"""
    raw = base64.b64decode(encrypted_b64)
    if raw[:8] != b"Salted__":
        raise ValueError("not an OpenSSL salted payload")
    salt, ct = raw[8:16], raw[16:]
    key, iv = _evp_bytes_to_key(passphrase.encode("utf-8"), salt)
    pt = AES.new(key, AES.MODE_CBC, iv).decrypt(ct)
    return _unpad(pt).decode("utf-8")


def decrypt_fixed(encrypted_b64: str, key_ascii: str) -> str:
    """crypto_type=aes-128-cbc-fixed：key 为 16 位 ASCII，IV 全 0，密文 base64。"""
    ct = base64.b64decode(encrypted_b64)
    pt = AES.new(key_ascii.encode("utf-8"), AES.MODE_CBC, b"\x00" * 16).decrypt(ct)
    return _unpad(pt).decode("utf-8")


def decrypt_payload(encrypted: str, uuid: str, password: str, crypto_type: str = None):
    key = cc_key(uuid, password)
    types = [crypto_type] if crypto_type else ["legacy", "aes-128-cbc-fixed"]
    last_err = None
    for t in types:
        try:
            if t == "aes-128-cbc-fixed":
                text = decrypt_fixed(encrypted, key)
            else:
                text = decrypt_legacy(encrypted, key)
            return json.loads(text)
        except Exception as e:  # noqa
            last_err = e
    raise CookieCloudError(f"解密失败: {last_err}")


# ---------------- CookieCloud 数据解析 ----------------

def base_domain(domain: str) -> str:
    d = (domain or "").strip().lstrip(".").lower()
    parts = [p for p in d.split(".") if p]
    if len(parts) >= 2:
        return ".".join(parts[-2:])
    return d


def extract_payload(payload):
    """返回 (cookie_data, local_storage_data, update_time)。"""
    if isinstance(payload, dict) and isinstance(payload.get("cookie_data"), dict):
        return payload.get("cookie_data"), payload.get("local_storage_data"), payload.get("update_time")
    if isinstance(payload, dict):
        return payload, None, None
    return {}, None, None


def build_cookie_dict(cookie_data: dict, base: str = "douban.com") -> dict:
    """把 CookieCloud 的 cookie_data 里属于 base 域名的 cookie 汇总为 {name: value}。"""
    merged = {}
    for site, cookies in (cookie_data or {}).items():
        if not isinstance(cookies, list):
            continue
        for c in cookies:
            if not isinstance(c, dict):
                continue
            name = c.get("name")
            value = c.get("value")
            if not name or value is None or value == "":
                continue
            dom = c.get("domain") or site or ""
            if base_domain(dom) != base:
                continue
            if name in IGNORE_COOKIES:
                continue
            if name not in merged:  # 先出现的优先（.douban.com 这组在最前）
                merged[name] = str(value)
    return merged


def douban_cookie_expiry(cookie_data: dict, name: str = "dbcl2", base: str = "douban.com") -> float:
    """取 CookieCloud 数据中某个豆瓣 Cookie 的 expirationDate（秒级时间戳），没有则 0。"""
    latest = 0.0
    for site, cookies in (cookie_data or {}).items():
        if not isinstance(cookies, list):
            continue
        for c in cookies:
            if not isinstance(c, dict) or c.get("name") != name:
                continue
            dom = c.get("domain") or site or ""
            if base_domain(dom) != base:
                continue
            try:
                exp = float(c.get("expirationDate") or 0)
            except (TypeError, ValueError):
                exp = 0.0
            if exp > latest:
                latest = exp
    return latest


def parse_cookie_string(cookie_str: str) -> dict:
    """把 "k=v; k2=v2" 解析成 dict（用于手动 cookie 配置）。"""
    out = {}
    for part in (cookie_str or "").split(";"):
        part = part.strip()
        if not part or "=" not in part:
            continue
        k, v = part.split("=", 1)
        k = k.strip()
        v = v.strip()
        if len(v) >= 2 and v[0] == '"' and v[-1] == '"':
            v = v[1:-1]
        if k:
            out[k] = v
    return out


# ---------------- 服务端存储 ----------------

def cookie_file(uuid: str):
    return config.PATHS["cookies"] / f"{uuid}.json"


def save_upload(uuid: str, encrypted: str, extra: dict = None):
    if not re.fullmatch(r"[A-Za-z0-9]{5,128}", uuid or ""):
        raise CookieCloudError("uuid 格式不合法")
    if not isinstance(encrypted, str) or not encrypted:
        raise CookieCloudError("缺少 encrypted 字段")
    config.ensure_dirs()
    data = {"encrypted": encrypted}
    if extra:
        for k in ("crypto_type",):
            if extra.get(k):
                data[k] = extra[k]
    p = cookie_file(uuid)
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, p)
    return p


def load_upload(uuid: str):
    if not re.fullmatch(r"[A-Za-z0-9]{5,128}", uuid or ""):
        raise CookieCloudError("uuid 格式不合法")
    p = cookie_file(uuid)
    if not p.exists():
        raise FileNotFoundError(str(p))
    return json.loads(p.read_text(encoding="utf-8"))


def cookiecloud_info(uuid: str):
    """给前端展示的状态。"""
    if not uuid:
        return {"exists": False}
    try:
        p = cookie_file(uuid)
        if not p.exists():
            return {"exists": False, "file": str(p)}
        st = p.stat()
        info = {"exists": True, "file": str(p), "size": st.st_size, "mtime": st.st_mtime,
                "mtime_str": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(st.st_mtime))}
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if data.get("crypto_type"):
                info["crypto_type"] = data["crypto_type"]
        except Exception:
            pass
        return info
    except Exception as e:  # noqa
        return {"exists": False, "error": str(e)}


# ---------------- 客户端 ----------------

class CookieCloudClient:
    def __init__(self, cc_cfg: dict):
        self.key = (cc_cfg.get("key") or "").strip()
        self.password = (cc_cfg.get("password") or "").strip()
        self.enable_local = bool(cc_cfg.get("enable_local", True))
        self.host = (cc_cfg.get("host") or "").strip().rstrip("/")

    def _load_encrypted(self):
        if self.enable_local:
            p = cookie_file(self.key)
            if not p.exists():
                raise CookieCloudError(f"本地 CookieCloud 数据不存在：{p}")
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
            except Exception as e:
                raise CookieCloudError(f"读取本地 CookieCloud 数据失败：{e}")
            mtime = p.stat().st_mtime
            return data, mtime, "local"
        if not self.host:
            raise CookieCloudError("未配置 CookieCloud 服务器地址")
        url = f"{self.host}/get/{self.key}"
        try:
            r = requests.get(url, timeout=20)
        except requests.RequestException as e:
            raise CookieCloudError(f"请求 CookieCloud 服务器失败：{e}")
        if r.status_code != 200:
            raise CookieCloudError(f"CookieCloud 服务器返回 HTTP {r.status_code}")
        try:
            return r.json(), time.time(), "remote"
        except Exception:
            raise CookieCloudError("CookieCloud 返回的不是合法 JSON")

    def fetch(self):
        """返回 (cookies_dict, meta)。"""
        if not self.key or not self.password:
            raise CookieCloudError("CookieCloud KEY / PASSWORD 未配置")
        data, mtime, source = self._load_encrypted()
        encrypted = (data or {}).get("encrypted")
        if not encrypted:
            raise CookieCloudError("CookieCloud 数据中没有 encrypted 字段")
        payload = decrypt_payload(encrypted, self.key, self.password, data.get("crypto_type"))
        cookie_data, _, update_time = extract_payload(payload)
        cookies = build_cookie_dict(cookie_data, "douban.com")
        if not cookies:
            raise CookieCloudError("CookieCloud 数据里没有豆瓣（douban.com）Cookie")
        meta = {
            "source": source,
            "file_mtime": mtime,
            "file_mtime_str": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(mtime)),
            "update_time": update_time,
            "cookie_names": sorted(cookies.keys()),
            "has_dbcl2": "dbcl2" in cookies,
            "has_ck": "ck" in cookies,
            "dbcl2_expires_at": douban_cookie_expiry(cookie_data, "dbcl2"),
        }
        return cookies, meta


def get_douban_cookies(cfg: dict = None, persist: bool = False):
    """按优先级取豆瓣 Cookie：

      1. 插件配置了手动 cookie —— 始终优先（与原插件一致）；
      2. 服务端会话 /data/session.json（平时运行用这一份，自动吸收豆瓣新下发的 Cookie）；
      3. CookieCloud 上传的数据 —— 只作为「首次导入」或「浏览器重新登录后 dbcl2 变了」的种子。

    CookieCloud 不可用（浏览器没开、文件被删、解密失败）时，只要会话里已有 Cookie 就照常工作。

    返回 (cookies_dict, meta)
    """
    cfg = cfg or config.get()
    manual = cfg.get("cookie")
    if manual and str(manual).strip():
        cookies = parse_cookie_string(str(manual))
        if not cookies:
            raise CookieCloudError("手动配置的豆瓣 cookie 无法解析")
        return cookies, {"source": "manual", "cookie_names": sorted(cookies.keys()),
                         "has_dbcl2": "dbcl2" in cookies, "has_ck": "ck" in cookies}

    # 1) 会话里已有的 Cookie
    sess = session_store.snapshot()
    base = dict(sess.get("cookies") or {})
    source = "session" if base else ""
    seeded = False

    # 2) 尝试读取 CookieCloud（有就用它做种子或换号来源）
    cc_cookies, cc_meta, cc_err = None, {}, ""
    try:
        client = CookieCloudClient(cfg.get("cookiecloud") or {})
        cc_cookies, cm = client.fetch()
        cc_meta = {
            "cc_source": cm.get("source"),
            "cc_file_mtime_str": cm.get("file_mtime_str"),
            "cc_update_time": cm.get("update_time"),
        }
        if cm.get("dbcl2_expires_at"):
            cc_meta["dbcl2_expires_at"] = cm["dbcl2_expires_at"]
    except Exception as e:  # noqa
        cc_err = str(e)

    if cc_cookies:
        cc_dbcl2 = cc_cookies.get("dbcl2") or ""
        sess_dbcl2 = base.get("dbcl2") or ""
        need_seed = False
        if not base:
            need_seed = True
        elif cc_dbcl2 and cc_dbcl2 != sess_dbcl2:
            # 浏览器重新登录过 / 换了账号：CookieCloud 里的 dbcl2 更新
            need_seed = True
        if need_seed:
            merged = dict(cc_cookies)
            for k, v in base.items():          # 保留会话里 CookieCloud 没有的字段
                merged.setdefault(k, v)
            base = merged
            source = "cookiecloud"
            seeded = True
            if persist:
                session_store.seed(base, "cookiecloud", cc_meta.get("dbcl2_expires_at") or 0)
        elif "ck" not in base and cc_cookies.get("ck"):
            base["ck"] = cc_cookies["ck"]
            seeded = True
            if persist:
                session_store.merge({"ck": cc_cookies["ck"]})
    elif not base:
        raise CookieCloudError(f"没有可用的豆瓣 Cookie（CookieCloud：{cc_err or '无数据'}）")

    if not base:
        raise CookieCloudError(f"没有可用的豆瓣 Cookie（CookieCloud：{cc_err or '无数据'}）")

    meta = {
        "source": source or "session",
        "cookie_names": sorted(base.keys()),
        "has_dbcl2": "dbcl2" in base,
        "has_ck": "ck" in base,
        "seeded_from_cookiecloud": seeded,
        "cookiecloud_error": cc_err,
    }
    meta.update(cc_meta)
    return base, meta
