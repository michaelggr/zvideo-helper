"""豆瓣客户端：等价于插件里的 DoubanHelper，并增加了风控识别、ck 刷新与标题匹配。"""
import difflib
import re
import time
import unicodedata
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

    # ---------- cookie ----------
    def cookie_header(self) -> str:
        return "; ".join(f"{k}={v}" for k, v in self.cookies.items())

    def refresh_ck(self) -> str:
        """访问一次豆瓣首页拿到最新的 ck（等价于原插件 set_ck）。"""
        headers = {"Cookie": self.cookie_header(), "Referer": "https://www.douban.com/"}
        try:
            r = self.session.get("https://www.douban.com/", headers=headers, timeout=self.timeout)
        except requests.RequestException as e:
            raise DoubanError(f"访问豆瓣首页失败：{e}")
        raw = ""
        try:
            raw = "\n".join(r.raw.headers.getlist("Set-Cookie") or [])
        except Exception:
            raw = ""
        if not raw:
            raw = r.headers.get("Set-Cookie", "") or ""
        m = re.search(r"(?:^|\n|,\s*)ck=([^;\s,]+)", raw)
        if m:
            self.ck = m.group(1).strip()
            self.cookies["ck"] = self.ck
        elif self.ck:
            # 已有有效 ck 时豆瓣首页不再下发 Set-Cookie，沿用 CookieCloud 里的 ck 即可
            logger.info("豆瓣首页未返回新的 Set-Cookie ck，沿用 CookieCloud 中已有的 ck")
        else:
            logger.error("获取 ck 失败：豆瓣首页未返回 Set-Cookie，且 CookieCloud 中也没有 ck")
        if not self.ck:
            logger.error("当前豆瓣 cookie 中没有可用的 ck，写观影状态可能会失败")
        return self.ck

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
    }
