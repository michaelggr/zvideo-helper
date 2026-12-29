"""豆瓣客户端：等价于插件里的 DoubanHelper，并增加了风控识别、ck 刷新与标题匹配。"""
import difflib
import re
import time
import unicodedata
from email.utils import parsedate_to_datetime
from urllib.parse import unquote

import requests
from bs4 import BeautifulSoup

from .logutil import setup as _log_setup

logger = _log_setup()

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/113.0.0.0 Safari/537.36 Edg/113.0.1774.57"
)

_CN_NUM = {"一": "1", "二": "2", "三": "3", "四": "4", "五": "5",
           "六": "6", "七": "7", "八": "8", "九": "9", "十": "10"}
_CN_NUM_CHARS = "一二三四五六七八九十"
_PUNCT_RE = re.compile(r"[\s·•・\.\-_—–:：,，、!！?？'\"“”‘’()（）\[\]【】《》/\\|~～]+")
_SEASON_RE = re.compile(r"第([" + _CN_NUM_CHARS + r"]+)([季部集期])")


def _cn_to_number(s: str) -> str:
    if s == "十":
        return "10"
    if "十" in s:
        left, _, right = s.partition("十")
        tens = _CN_NUM.get(left, "1") if left else "1"
        ones = _CN_NUM.get(right, "0") if right else "0"
        try:
            return str(int(tens) * 10 + int(ones))
        except ValueError:
            return s
    return "".join(_CN_NUM.get(ch, ch) for ch in s)


def normalize_title(title: str) -> str:
    """标题归一化：去空白/标点、中文数字转阿拉伯数字、统一小写。"""
    s = unicodedata.normalize("NFKC", str(title or "")).lower()
    s = _SEASON_RE.sub(lambda m: "第" + _cn_to_number(m.group(1)) + m.group(2), s)
    s = _PUNCT_RE.sub("", s)
    return s


def pick_best_candidate(query: str, candidates):
    """从豆瓣搜索结果里挑出与 query 名称匹配的条目，避免原插件「无脑取第一条」造成的错标。

    规则：归一化后完全相同 > 互为包含（取最长） > 相似度 >= 0.75；都不满足返回 None。
    """
    if not candidates:
        return None
    qn = normalize_title(query)
    if not qn:
        return None
    for c in candidates:
        if normalize_title(c["title"]) == qn:
            return c
    contains = []
    for c in candidates:
        cn = normalize_title(c["title"])
        if len(cn) < 2:
            continue
        if cn in qn or qn in cn:
            contains.append((len(cn), c))
    if contains:
        contains.sort(key=lambda x: -x[0])
        return contains[0][1]
    best, best_ratio = None, 0.0
    for c in candidates:
        ratio = difflib.SequenceMatcher(None, qn, normalize_title(c["title"])).ratio()
        if ratio > best_ratio:
            best, best_ratio = c, ratio
    if best is not None and best_ratio >= 0.75:
        return best
    return None


class DoubanError(Exception):
    pass


class DoubanBlocked(DoubanError):
    """豆瓣返回 403 / 验证码 / 异常请求，需要停止并冷却。"""


_IGNORE_COOKIES = {
    "CookieAutoDeleteBrowsingDataCleanup",
    "CookieAutoDeleteCleaningDiscarded",
    "SL_GWPT_Show_Hide_tmp",
}


class DoubanClient:
    def __init__(self, cookies: dict, timeout: int = 20):
        self.cookies = {k: v for k, v in (cookies or {}).items() if k and v is not None}
        self.timeout = timeout
        self.ck = self.cookies.get("ck") or ""
        self.session = requests.Session()
        self.session.headers.update(
            {
                "User-Agent": USER_AGENT,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8",
                "Accept-Language": "zh-CN,zh;q=0.8,en-US;q=0.6,en;q=0.4,en-GB;q=0.2,zh-TW;q=0.2",
                "Connection": "keep-alive",
                "DNT": "1",
            }
        )
        # 供 runner 回写 /data/session.json
        self.new_cookies = {}          # 豆瓣本次响应新下发/变更的 cookie
        self.request_count = 0
        self.dbcl2_expires_at = 0      # 若响应重新下发了带 Expires 的 dbcl2，记录新到期时间
        self.login_invalidated = False  # 见到 dbcl2=deleted 等明确失效信号

    # ---------- cookie ----------
    def cookie_header(self) -> str:
        return "; ".join(f"{k}={v}" for k, v in self.cookies.items())

    def _absorb(self, r) -> None:
        """把响应里的 Set-Cookie 合并进 self.cookies（请求头是手动拼的，不会自动更新）。"""
        lines = []
        try:
            lines = r.raw.headers.getlist("Set-Cookie") or []
        except Exception:
            lines = []
        for line in lines:
            m = re.match(r"\s*([^=;\s]+)=([^;]*)", line)
            if not m:
                continue
            name = m.group(1).strip()
            raw_val = m.group(2).strip()
            val = raw_val.strip('"')
            if name in _IGNORE_COOKIES:
                continue
            if val == "" or val.lower() == "deleted":
                if name == "dbcl2":
                    self.login_invalidated = True
                    self.cookies.pop("dbcl2", None)
                continue
            # dbcl2 的原始值带双引号（形如 "123456:abc="），浏览器/豆瓣都按带引号发送，这里原样保留
            if name == "dbcl2" and not (raw_val.startswith('"') and raw_val.endswith('"')):
                raw_val = f'"{val}"'
            if name == "dbcl2":
                me = re.search(r"(?i)max-age=(\d+)", line)
                if me:
                    self.dbcl2_expires_at = time.time() + int(me.group(1))
                else:
                    md = re.search(r"(?i)expires=([^;]+)", line)
                    if md:
                        try:
                            self.dbcl2_expires_at = parsedate_to_datetime(md.group(1).strip()).timestamp()
                        except Exception:
                            pass
            if self.cookies.get(name) != raw_val:
                self.cookies[name] = raw_val
                self.new_cookies[name] = raw_val
        # requests 的 jar 里也会有本次响应下发的 Cookie（含重定向链），一并吸收
        try:
            for c in list(self.session.cookies):
                dom = (c.domain or "").lstrip(".").lower()
                if not dom.endswith("douban.com"):
                    continue
                name, val = c.name, c.value
                if not name or val is None or val == "" or name in _IGNORE_COOKIES:
                    continue
                if name == "dbcl2":
                    continue  # dbcl2 只信任上面原始 Set-Cookie 的带引号值，避免被 jar 去掉引号
                if str(val).strip('"').lower() == "deleted":
                    continue
                if self.cookies.get(name) != val:
                    self.cookies[name] = val
                    self.new_cookies[name] = val
        except Exception:
            pass
        self.ck = self.cookies.get("ck") or ""
        if self.login_invalidated:
            self.ck = self.cookies.get("ck") or ""

    def refresh_ck(self, force: bool = False) -> str:
        """确保有可用的 ck：已有 ck 时不再额外请求首页（少一次请求就少一分风控风险）。"""
        if self.ck and not force:
            return self.ck
        headers = {"Cookie": self.cookie_header(), "Referer": "https://www.douban.com/"}
        self.request_count += 1
        try:
            r = self.session.get("https://www.douban.com/", headers=headers, timeout=self.timeout)
        except requests.RequestException as e:
            raise DoubanError(f"访问豆瓣首页失败：{e}")
        self._absorb(r)
        if not self.ck:
            logger.error("获取 ck 失败：豆瓣首页未返回 Set-Cookie，且当前 Cookie 中也没有 ck")
        return self.ck

    # ---------- 登录态 ----------
    def check_login(self):
        """访问一次 /mine/ 判断登录态（极低频，一天最多一次）。

        返回 {"state": "valid"|"invalid"|"blocked"|"unknown", "uid": "...", "detail": "..."}
        """
        headers = {"Cookie": self.cookie_header(), "Referer": "https://www.douban.com/"}
        self.request_count += 1
        try:
            r = self.session.get(
                "https://www.douban.com/mine/", headers=headers, timeout=self.timeout, allow_redirects=False
            )
        except requests.RequestException as e:
            raise DoubanError(f"登录态检测请求异常：{e}")
        loc = r.headers.get("Location") or ""
        text = (r.text or "")[:20000]
        if r.status_code in (301, 302, 303, 307, 308):
            if "sec.douban.com" in loc:
                return {"state": "blocked", "uid": "", "detail": f"跳转 {loc[:80]}"}
            m = re.search(r"/people/(\d+)", loc)
            if m:
                self._absorb(r)
                return {"state": "valid", "uid": m.group(1), "detail": ""}
            if "accounts.douban.com" in loc or "login" in loc.lower():
                return {"state": "invalid", "uid": "", "detail": "跳转到登录页"}
            return {"state": "unknown", "uid": "", "detail": f"HTTP {r.status_code} → {loc[:100]}"}
        if r.status_code == 403:
            is_login_page = ("登录跳转页" in text or "accounts.douban.com/passport/login" in text
                             or "登录豆瓣" in text) and "检测到有异常请求" not in text
            if is_login_page:
                return {"state": "invalid", "uid": "", "detail": "登录跳转页"}
            if self._looks_blocked(r):
                return {"state": "blocked", "uid": "", "detail": f"HTTP {r.status_code}"}
            return {"state": "invalid", "uid": "", "detail": f"HTTP {r.status_code}"}
        if self._looks_blocked(r):
            return {"state": "blocked", "uid": "", "detail": f"HTTP {r.status_code}"}
        if r.status_code == 200:
            if "/people/" in text or "我的豆瓣" in text:
                self._absorb(r)
                m2 = re.search(r"douban\.com/people/(\d+)", text)
                return {"state": "valid", "uid": m2.group(1) if m2 else "", "detail": ""}
            return {"state": "invalid", "uid": "", "detail": "页面不是已登录状态"}
        if r.status_code >= 500:
            raise DoubanError(f"豆瓣返回 HTTP {r.status_code}")
        return {"state": "invalid", "uid": "", "detail": f"HTTP {r.status_code}"}

    # ---------- 风控识别 ----------
    @staticmethod
    def _looks_blocked(r: requests.Response) -> bool:
        if r.status_code in (403, 418, 429):
            return True
        if "sec.douban.com" in (r.url or ""):
            return True
        head = (r.text or "")[:30000]
        for kw in ("检测到有异常请求", "sec.douban.com/block", "禁止访问", "captcha", "验证码"):
            if kw in head:
                return True
        return False

    # ---------- 搜索 ----------
    @staticmethod
    def parse_search_candidates(html: str):
        """解析搜索结果页里的全部分类候选：[{title, subject_id, score, year}, ...]"""
        soup = BeautifulSoup(html.encode("utf-8"), "lxml")
        out = []
        seen = set()
        for div in soup.find_all("div", class_="title"):
            a_tag = div.find("a")
            if not a_tag:
                continue
            link = unquote(a_tag.get("href") or "")
            m = re.search(r"subject/(\d+)", link)
            if not m:
                continue
            title = a_tag.get_text(strip=True)
            if not title:
                continue
            subject_id = m.group(1)
            if subject_id in seen:
                continue
            seen.add(subject_id)
            cast = div.find(class_="subject-cast")
            year = ""
            if cast:
                txt = cast.get_text(strip=True)
                if len(txt) >= 4 and txt[-4:].isdigit():
                    year = txt[-4:]
            rating = div.find(class_="rating_nums")
            score = rating.get_text(strip=True) if rating else 0
            out.append({"title": title, "subject_id": subject_id, "score": score, "year": year})
        return out

    def search_subject(self, title: str):
        """按名称搜索并挑选匹配的条目，返回 (subject_name, subject_id, score)；找不到返回 (None, None, None)。"""
        headers = {"Cookie": self.cookie_header(), "Referer": "https://www.douban.com/"}
        self.request_count += 1
        try:
            r = self.session.get(
                "https://www.douban.com/search",
                params={"cat": "1002", "q": title},
                headers=headers,
                timeout=self.timeout,
            )
        except requests.RequestException as e:
            raise DoubanError(f"搜索请求异常：{e}")
        if self._looks_blocked(r):
            raise DoubanBlocked(f"豆瓣返回 HTTP {r.status_code}（触发风控/需要验证）")
        self._absorb(r)
        if r.status_code != 200:
            raise DoubanError(f"搜索 {title} 失败，状态码：{r.status_code}")
        candidates = self.parse_search_candidates(r.text)
        if not candidates:
            logger.error(f"找不到 {title} 相关条目")
            return None, None, None
        best = pick_best_candidate(title, candidates)
        if not best:
            names = "、".join(f"{c['title']}({c['subject_id']})" for c in candidates[:5])
            logger.error(f"搜索「{title}」没有名称匹配的条目，已跳过（豆瓣候选：{names}）")
            return None, None, None
        return best["title"], best["subject_id"], best["score"]

    # ---------- 写观影状态 ----------
    def set_watching_status(self, subject_id: str, status: str = "do", private: bool = True) -> bool:
        headers = {
            "Cookie": self.cookie_header(),
            "Referer": f"https://movie.douban.com/subject/{subject_id}/",
            "Origin": "https://movie.douban.com",
            "Host": "movie.douban.com",
        }
        data = {
            "ck": self.ck or self.cookies.get("ck") or "",
            "interest": status,
            "rating": "",
            "foldcollect": "U",
            "tags": "",
            "comment": "",
        }
        if private:
            data["private"] = "on"
        self.request_count += 1
        try:
            r = self.session.post(
                f"https://movie.douban.com/j/subject/{subject_id}/interest",
                headers=headers,
                data=data,
                timeout=self.timeout,
            )
        except requests.RequestException as e:
            raise DoubanError(f"写入观影状态请求异常：{e}")
        if self._looks_blocked(r):
            raise DoubanBlocked(f"豆瓣返回 HTTP {r.status_code}（触发风控/需要验证）")
        self._absorb(r)
        if r.status_code != 200:
            logger.error(f"写入观影状态失败 HTTP {r.status_code}: {(r.text or '')[:200]}")
            return False
        try:
            ret = r.json().get("r")
        except Exception:
            logger.error(f"写入观影状态返回非 JSON：{(r.text or '')[:200]}")
            return False
        ok = not (isinstance(ret, bool) and ret is False)
        if not ok:
            logger.error(f"douban_id: {subject_id} 未开播或不可标记")
        return ok


def test_search(cookies: dict, keyword: str = "活着", timeout: int = 20):
    """供 UI 的「测试豆瓣 Cookie」调用。"""
    t0 = time.time()
    client = DoubanClient(cookies, timeout=timeout)
    ck = client.refresh_ck()
    name, sid, score = client.search_subject(keyword)
    return {
        "ok": bool(sid),
        "keyword": keyword,
        "subject_name": name,
        "subject_id": sid,
        "score": score,
        "ck": ck,
        "elapsed_ms": int((time.time() - t0) * 1000),
        # 以下字段供 runner 回写服务端会话，不直接返回前端
        "new_cookies": dict(client.new_cookies),
        "dbcl2_expires_at": client.dbcl2_expires_at,
        "request_count": client.request_count,
        "login_invalidated": client.login_invalidated,
    }
