"""核心业务：极影视 ↔ 豆瓣 数据同步（移植自 MoviePilot 插件 ZvideoHelper v1.6）。

保持与原插件一致的数据读写方式（直接操作极影视 SQLite：zvideo.db），并修复/增强了：
  - 单条 meta_info 非法 JSON 不再导致整个任务崩溃（原插件报 malformed JSON 直接失败）
  - 写 score 列的 JSON_EXTRACT 增加 json_valid 保护
  - 豆瓣风控（403/验证码/异常请求）可识别并中止任务，避免把 Cookie 打进小黑屋
"""
import json
import os
import random
import sqlite3
import time
from datetime import datetime, timedelta, timezone

from . import store
from .douban import DoubanBlocked, DoubanError

TZ8 = timezone(timedelta(hours=8))

# 豆瓣状态
STATUS_WATCHING = "do"
STATUS_DONE = "collect"


def _now_tz8() -> datetime:
    return datetime.now(TZ8)


def _parse_updated_at(updated_at: str) -> datetime:
    """解析极影视 updated_at（形如 2026-09-12 00:57:03.123456+08:00）。"""
    s = (updated_at or "").split("+")[0].strip()
    if "." in s:
        head, frac = s.split(".", 1)
        s = f"{head}.{frac[:6]}"
    else:
        s = s
    if "." in s:
        return datetime.strptime(s, "%Y-%m-%d %H:%M:%S.%f")
    return datetime.strptime(s, "%Y-%m-%d %H:%M:%S")


class ZvideoService:
    def __init__(self, cfg: dict, logger):
        self.cfg = cfg or {}
        self.log = logger
        self.db_path = self.cfg.get("db_path") or "/zvideo/zvideo.db"
        try:
            self.interval = max(0.0, float(self.cfg.get("query_interval", 10) or 0))
        except (TypeError, ValueError):
            self.interval = 10.0
        try:
            self.max_queries = max(0, int(self.cfg.get("max_queries_per_run", 120) or 0))
        except (TypeError, ValueError):
            self.max_queries = 120
        self.client = None            # DoubanClient，由 runner 注入
        self._last_query_at = 0.0
        self.query_count = 0
        self._aborted = False
        self._abort_reason = ""
        self._budget_hit = False

    # ---------------- 基础 ----------------
    def _connect(self):
        if not os.path.exists(self.db_path):
            raise FileNotFoundError(f"极影视数据库路径不存在: {self.db_path}")
        conn = sqlite3.connect(self.db_path, timeout=30)
        conn.text_factory = str
        return conn

    def _pace(self):
        """控制豆瓣请求频率：两次请求之间至少间隔 query_interval 秒，并叠加 0~30% 随机抖动。"""
        if self.interval <= 0 or not self._last_query_at:
            return
        target = self.interval + random.uniform(0, self.interval * 0.3)
        wait = target - (time.time() - self._last_query_at)
        if wait > 0:
            time.sleep(wait)

    def _mark_request(self):
        self._last_query_at = time.time()
        self.query_count += 1

    def _budget_exhausted(self) -> bool:
        return self.max_queries > 0 and self.query_count >= self.max_queries

    def get_douban_info_by_name(self, title):
        if self.client is None:
            raise DoubanError("豆瓣客户端未初始化")
        self.log.info(f"正在查询：{title}")
        self._pace()
        try:
            subject_name, subject_id, score = self.client.search_subject(title=title)
        finally:
            self._mark_request()
        self.log.info(f"查询到：subject_name: {subject_name}, subject_id: {subject_id}, score: {score}")
        return subject_name, subject_id, score

    def _handle_abort(self, err: Exception):
        self._aborted = True
        self._abort_reason = str(err)
        self.log.error(f"豆瓣请求中止：{err}")

    # ---------------- 同步在看 ----------------
    def set_douban_watching(self):
        message = []
        items = []
        self._budget_hit = False
        conn = self._connect()
        try:
            cur = conn.cursor()
            cur.execute("SELECT collection_id FROM zvideo_playlist")
            collection_ids = {row[0] for row in cur.fetchall()}
            meta_info_list = []
            for cid in collection_ids:
                cur.execute(
                    "SELECT meta_info FROM zvideo_collection WHERE collection_id = ? AND type = 200",
                    (cid,),
                )
                for row in cur.fetchall():
                    try:
                        meta_info_list.append(json.loads(row[0]))
                    except Exception as e:
                        self.log.error(f"解析 collection_id {cid} 的 meta_info JSON 失败: {e}")
            for meta_info in meta_info_list:
                try:
                    douban_id = meta_info["relation"]["douban"]["douban_id"]
                    title = meta_info["title"]
                except Exception as e:
                    self.log.error(f"meta_info: {meta_info}，解析失败: {e}")
                    continue
                if store.cache_get(title) is not None:
                    self.log.info(f"已处理过: {title}，跳过...")
                    continue
                if douban_id == 0:
                    if self._budget_exhausted():
                        self._budget_hit = True
                        self.log.info(f"已达单次请求上限 {self.max_queries}，剩余条目的豆瓣搜索留到下次任务")
                        break
                    try:
                        _, douban_id, _ = self.get_douban_info_by_name(title)
                    except DoubanError as e:
                        self._handle_abort(e)
                        break
                if douban_id is not None:
                    items.append((title, douban_id))
                else:
                    self.log.error(f"未找到豆瓣ID: {title}")
        finally:
            conn.close()

        synced = failed = 0
        if not self._aborted:
            for i, (title, douban_id) in enumerate(items):
                if self._budget_exhausted():
                    self._budget_hit = True
                    self.log.info(f"已达单次请求上限 {self.max_queries}，剩余 {len(items) - i} 条状态同步留到下次任务")
                    break
                self._pace()
                try:
                    ret = self.client.set_watching_status(
                        subject_id=douban_id, status=STATUS_WATCHING, private=True
                    )
                except DoubanError as e:
                    self._handle_abort(e)
                    break
                finally:
                    self._mark_request()
                if ret:
                    store.cache_set(title, STATUS_WATCHING)
                    synced += 1
                    self.log.info(f"title: {title}, douban_id: {douban_id}，已标记为在看")
                    message.append(f"{title}，已标记为在看")
                else:
                    failed += 1
                    self.log.error(f"title: {title}, douban_id: {douban_id}，标记在看失败")
                    message.append(f"{title}，***标记在看失败***")
        return {"type": "watching", "synced": synced, "failed": failed, "pending": len(items),
                "aborted": self._aborted, "budget_exhausted": self._budget_hit, "message": message}

    # ---------------- 同步已看 ----------------
    def set_douban_done(self):
        message = []
        items = []
        self._budget_hit = False
        conn = self._connect()
        try:
            cur = conn.cursor()
            cur.execute("SELECT collection_id FROM zvideo_collection_tags WHERE tag_name='是否看过'")
            collection_ids = {row[0] for row in cur.fetchall()}
            meta_info_list = []
            for cid in collection_ids:
                cur.execute(
                    "SELECT meta_info FROM zvideo_collection WHERE collection_id = ?", (cid,)
                )
                for row in cur.fetchall():
                    try:
                        meta_info_list.append(json.loads(row[0]))
                    except Exception as e:
                        self.log.error(f"解析 collection_id {cid} 的 meta_info JSON 失败: {e}")
            for meta_info in meta_info_list:
                try:
                    douban_id = meta_info["relation"]["douban"]["douban_id"]
                    title = meta_info["title"]
                except Exception as e:
                    self.log.error(f"meta_info: {meta_info}，解析失败: {e}")
                    continue
                if store.cache_get(title) == STATUS_DONE:
                    self.log.info(f"已处理过: {title}，跳过...")
                    continue
                if douban_id == 0:
                    if self._budget_exhausted():
                        self._budget_hit = True
                        self.log.info(f"已达单次请求上限 {self.max_queries}，剩余条目的豆瓣搜索留到下次任务")
                        break
                    try:
                        _, douban_id, _ = self.get_douban_info_by_name(title)
                    except DoubanError as e:
                        self._handle_abort(e)
                        break
                if douban_id is not None:
                    items.append((title, douban_id))
                else:
                    self.log.error(f"未找到豆瓣ID: {title}")
        finally:
            conn.close()

        synced = failed = 0
        if not self._aborted:
            for i, (title, douban_id) in enumerate(items):
                if self._budget_exhausted():
                    self._budget_hit = True
                    self.log.info(f"已达单次请求上限 {self.max_queries}，剩余 {len(items) - i} 条状态同步留到下次任务")
                    break
                self._pace()
                try:
                    ret = self.client.set_watching_status(
                        subject_id=douban_id, status=STATUS_DONE, private=True
                    )
                except DoubanError as e:
                    self._handle_abort(e)
                    break
                finally:
                    self._mark_request()
                if ret:
                    store.cache_set(title, STATUS_DONE)
                    synced += 1
                    self.log.info(f"title: {title}, douban_id: {douban_id}，已标记为已看")
                    message.append(f"{title}，已标记为已看")
                else:
                    failed += 1
                    self.log.error(f"title: {title}, douban_id: {douban_id}，标记已看失败")
                    message.append(f"{title}，***标记已看失败***")
        return {"type": "done", "synced": synced, "failed": failed, "pending": len(items),
                "aborted": self._aborted, "budget_exhausted": self._budget_hit, "message": message}

    def sync_douban_status(self):
        r1 = self.set_douban_watching()
        if self._aborted:
            return {"watching": r1, "done": None, "aborted": True, "budget_exhausted": self._budget_hit,
                    "message": r1["message"]}
        if r1.get("budget_exhausted"):
            self.log.info("本轮已达单次请求上限，已看同步留到下次任务")
            return {"watching": r1, "done": None, "aborted": False, "budget_exhausted": True,
                    "message": r1["message"]}
        r2 = self.set_douban_done()
        msgs = r1["message"] + r2["message"]
        self.log.info(
            f"观影状态同步完成：在看 {r1['synced']} 条（失败 {r1['failed']}），已看 {r2['synced']} 条（失败 {r2['failed']}）"
        )
        return {"watching": r1, "done": r2, "aborted": self._aborted,
                "budget_exhausted": bool(r1.get("budget_exhausted") or r2.get("budget_exhausted")), "message": msgs}

    # ---------------- 豆瓣评分 ----------------
    def fill_douban_score(self):
        self.log.info("获取豆瓣评分...")
        try:
            update_days = int(self.cfg.get("douban_score_update_days") or 0)
        except (TypeError, ValueError):
            update_days = 0

        updated = 0
        unchanged = 0
        not_found = 0
        skipped = 0
        message = []
        remaining = 0
        conn = self._connect()
        try:
            cur = conn.cursor()
            cur.execute("SELECT rowid, extend_type, meta_info, updated_at FROM zvideo_collection")
            rows = cur.fetchall()
            total = len(rows)
            for idx, row in enumerate(rows):
                rowid, extend_type, meta_info_json, updated_at = row
                if extend_type == 7:  # 合集不处理
                    skipped += 1
                    continue
                try:
                    meta = json.loads(meta_info_json)
                    if not isinstance(meta, dict):
                        raise ValueError("meta_info 不是 JSON 对象")
                except Exception as e:
                    self.log.error(f"rowid={rowid} 的 meta_info 不是合法 JSON，已跳过: {e}")
                    skipped += 1
                    continue
                if meta.get("douban_score") is None:
                    skipped += 1
                    continue
                title = meta.get("title") or ""
                if not title:
                    skipped += 1
                    continue
                now = _now_tz8().replace(tzinfo=None)
                need_update = False
                try:
                    douban_score = float(meta.get("douban_score") or 0)
                except (TypeError, ValueError):
                    douban_score = 0

                if douban_score == 0:
                    need_update = True
                    self.log.info(f"未找到豆瓣评分，需要更新：{title}")
                elif updated_at and update_days > 0:
                    try:
                        update_time = _parse_updated_at(updated_at)
                        if (now - update_time).days >= update_days:
                            need_update = True
                            self.log.info(f"豆瓣评分已过期，需要更新：{title}，上次更新时间：{updated_at.split('+')[0]}")
                    except Exception as e:
                        self.log.error(f"解析updated_at时间失败: {e}, 原始值: {updated_at}")
                        need_update = True
                elif not updated_at and update_days > 0:
                    need_update = True
                    self.log.info(f"未找到更新时间，需要更新豆瓣评分：{title}")

                if not need_update:
                    self.log.info(f"无需更新豆瓣评分：{title} {meta.get('douban_score')}")
                    unchanged += 1
                    continue

                old_score = douban_score
                if self._budget_exhausted():
                    self._budget_hit = True
                    remaining = total - idx
                    self.log.info(f"已达单次请求上限 {self.max_queries}，剩余 {remaining} 条评分更新留到下次任务")
                    break
                try:
                    _, _, score = self.get_douban_info_by_name(title)
                except DoubanError as e:
                    self._handle_abort(e)
                    remaining = total - idx
                    break
                if score:
                    try:
                        score = float(score)
                    except (TypeError, ValueError):
                        score = 0
                    if not score:
                        not_found += 1
                        self.log.error(f"未找到豆瓣评分：{title}")
                        continue
                    score_changed = old_score > 0 and old_score != score
                    meta["douban_score"] = score
                    updated_meta = json.dumps(meta, ensure_ascii=False)
                    tz_now = _now_tz8()
                    now_str = tz_now.strftime("%Y-%m-%d %H:%M:%S.%f") + "+08:00"
                    cur.execute(
                        "UPDATE zvideo_collection SET meta_info = ?, updated_at = ? WHERE rowid = ?",
                        (updated_meta, now_str, rowid),
                    )
                    conn.commit()
                    updated += 1
                    if score_changed:
                        direction = "上升" if score > old_score else "下降"
                        amount = abs(score - old_score)
                        self.log.info(f"更新豆瓣评分：{title} {old_score} → {score} ({direction}{amount:.1f})")
                        message.append(f"{title} 评分{direction}：{old_score} → {score}")
                    elif old_score == 0 and score > 0:
                        self.log.info(f"首次获取豆瓣评分：{title} {score}")
                        message.append(f"{title} 获取豆瓣评分：{score}")
                    else:
                        self.log.info(f"豆瓣评分未变化：{title} {score}")
                else:
                    not_found += 1
                    self.log.error(f"未找到豆瓣评分：{title}")
        finally:
            conn.close()

        if self._aborted:
            self.log.error(f"豆瓣评分更新中止（{self._abort_reason}），剩余 {remaining} 条下次继续")
        elif self._budget_hit:
            self.log.info(f"豆瓣评分更新到单次请求上限：更新 {updated} 条，剩余 {remaining} 条留到下次任务")
        else:
            self.log.info(f"豆瓣评分更新结束：更新 {updated} 条，无变化 {unchanged} 条，未找到 {not_found} 条，跳过 {skipped} 条")
        return {"type": "fill_score", "updated": updated, "unchanged": unchanged, "not_found": not_found,
                "skipped": skipped, "remaining": remaining, "aborted": self._aborted,
                "budget_exhausted": self._budget_hit, "message": message}

    def _apply_score(self, expression: str, skip_zero: bool = True):
        """把 meta_info 里的分数写回 score 列。expression 为 SQL 取值表达式。"""
        conn = self._connect()
        try:
            cur = conn.cursor()
            zero_filter = f"AND CAST({expression} AS DECIMAL(3,1)) <> 0.0" if skip_zero else ""
            sql = f"""
                UPDATE zvideo_collection
                SET score = CAST({expression} AS DECIMAL(3,1))
                WHERE json_valid(meta_info)
                  AND {expression} IS NOT NULL
                  {zero_filter}
            """
            cur.execute(sql)
            conn.commit()
            return cur.rowcount
        finally:
            conn.close()

    def use_douban_score(self):
        self.log.info("使用豆瓣评分...")
        fill = self.fill_douban_score()
        if self._aborted:
            return {"fill": fill, "applied": 0, "aborted": True, "message": fill["message"]}
        applied = self._apply_score("json_extract(meta_info, '$.douban_score')")
        self.log.info(f"更新极影视为豆瓣评分... 已写回 {applied} 条")
        return {"fill": fill, "applied": applied, "aborted": False, "message": fill["message"]}

    def use_tmdb_score(self):
        self.log.info("使用tmdb评分...")
        applied = self._apply_score("json_extract(meta_info, '$.score')", skip_zero=False)
        self.log.info(f"更新极影视为tmdb评分... 已写回 {applied} 条")
        return {"type": "use_tmdb_score", "applied": applied, "aborted": False, "message": []}

    # ---------------- 统计（给 UI） ----------------
    def db_stats(self):
        stats = {"db_path": self.db_path, "exists": os.path.exists(self.db_path)}
        if not stats["exists"]:
            return stats
        lock_file = self.db_path + "-wal"
        try:
            stats["size"] = os.path.getsize(self.db_path)
            stats["wal_size"] = os.path.getsize(lock_file) if os.path.exists(lock_file) else 0
            stats["mtime_str"] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(os.path.getmtime(self.db_path)))
        except OSError:
            pass
        try:
            conn = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True, timeout=10)
            cur = conn.cursor()
            cur.execute("SELECT COUNT(*) FROM zvideo_collection")
            stats["collection_rows"] = cur.fetchone()[0]
            cur.execute("SELECT COUNT(*) FROM zvideo_collection WHERE extend_type <> 7")
            stats["title_rows"] = cur.fetchone()[0]
            try:
                cur.execute("""
                    SELECT COUNT(*) FROM zvideo_collection
                    WHERE json_valid(meta_info)
                      AND CAST(COALESCE(json_extract(meta_info,'$.douban_score'), 0) AS DECIMAL(3,1)) <> 0
                """)
                stats["douban_score_filled"] = cur.fetchone()[0]
            except sqlite3.Error:
                stats["douban_score_filled"] = None
            cur.execute("SELECT COUNT(*) FROM zvideo_collection WHERE score > 0")
            stats["score_positive"] = cur.fetchone()[0]
            conn.close()
        except sqlite3.Error as e:
            stats["error"] = str(e)
        return stats
