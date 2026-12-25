"""图片使用记录的固定窗口与原子占用；不依赖图源、标签或调用入口。"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
import json
from pathlib import Path
import shutil
import sqlite3
import time
from typing import Any, Callable, Iterable
from zoneinfo import ZoneInfo

from astrbot.api import logger

from ..async_utils import run_locked_io
from .query import validate_continuation

NORMAL_WINDOW_SECONDS = 600
CHECKIN_WINDOW_DAYS = 2
PAGE_CURSOR_WINDOW_SECONDS = 24 * 60 * 60


def reset_legacy_state_once(conn) -> tuple[int, int] | None:
    """图片索引的 user_version=0 表示尚未完成固定窗口切换。"""
    try:
        conn.execute("BEGIN IMMEDIATE")
        if conn.execute("PRAGMA user_version").fetchone()[0] != 0:
            conn.commit()
            return None
        removed_usage = conn.execute("DELETE FROM image_usage").rowcount
        removed_cursors = conn.execute("DELETE FROM source_page_cursor").rowcount
        conn.execute("PRAGMA user_version = 1")
        conn.commit()
        return removed_usage, removed_cursors
    except Exception:
        conn.rollback()
        raise


def window_start(now: datetime, feature: str) -> datetime:
    if feature == "checkin":
        return (now - timedelta(days=CHECKIN_WINDOW_DAYS - 1)).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
    if feature == "normal":
        return now - timedelta(seconds=NORMAL_WINDOW_SECONDS)
    raise ValueError("未知图片业务类别")


def page_cursor_cutoff(now: datetime) -> datetime:
    return now - timedelta(seconds=PAGE_CURSOR_WINDOW_SECONDS)


def usage_id(value: object) -> str:
    """Pixiv 首张 ID 和 Lolicon 的 PID:0 表示同一页，其余页保持独立。"""
    text = str(value or "")
    return text[:-2] if text.endswith(":0") else text


def id_aliases(value: str) -> tuple[str, str]:
    identity = usage_id(value)
    return identity, identity + ":0" if ":" not in identity else identity


def pending_key(feature: str, owner: str) -> str:
    key = feature.removesuffix("_pending") + ":inflight"
    return f"{key}:{owner}" if owner else key


def cutoff_day(date_key: str) -> str:
    return (datetime.fromisoformat(date_key).date() - timedelta(days=CHECKIN_WINDOW_DAYS - 1)).isoformat()


def active_records(date_key: str, now: str, feature: str, ignore_history=False):
    window = window_start(datetime.fromisoformat(now), "normal").isoformat(timespec="seconds")
    return (
        "date_key BETWEEN ? AND ? AND (? OR sent_at > ?) AND (feature = ? OR (feature = ? AND ?))",
        (cutoff_day(date_key), date_key, feature == "checkin", window,
         feature + "_pending", feature, not ignore_history),
    )


def used_ids(conn, date_key: str, now: str, scope: str, feature: str, ignore_history=False) -> set[str]:
    condition, params = active_records(date_key, now, feature, ignore_history)
    return {usage_id(row[0]) for row in conn.execute(
        f"SELECT illust_id FROM image_usage WHERE scope = ? AND {condition}",
        (scope, *params),
    )}


def claim(conn, date_key, scope, identity, feature, user_id, now, ignore_history, owner=""):
    family = feature.removesuffix("_pending")
    condition, params = active_records(date_key, now, family, ignore_history)
    try:
        conn.execute("BEGIN IMMEDIATE")
        occupied = conn.execute(
            f"SELECT 1 FROM image_usage WHERE scope = ? AND illust_id IN (?, ?) AND {condition} LIMIT 1",
            (scope, *id_aliases(identity), *params),
        ).fetchone()
        if occupied:
            conn.rollback()
            return False
        conn.execute(
            """INSERT INTO image_usage (date_key, scope, source_key, illust_id, feature, user_id, sent_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(date_key, scope, source_key, illust_id) DO UPDATE SET
            feature = excluded.feature, user_id = excluded.user_id, sent_at = excluded.sent_at""",
            (date_key, scope, pending_key(feature, owner), usage_id(identity), feature, user_id, now),
        )
        conn.commit()
        return True
    except Exception:
        conn.rollback()
        raise


def record(conn, date_key, scope, identity, feature, user_id, now, keep_pending=False, owner=""):
    try:
        conn.execute(
            """INSERT INTO image_usage (date_key, scope, source_key, illust_id, feature, user_id, sent_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(date_key, scope, source_key, illust_id) DO UPDATE SET
            feature = excluded.feature, user_id = excluded.user_id, sent_at = excluded.sent_at""",
            (date_key, scope, feature, usage_id(identity), feature, user_id, now),
        )
        if not keep_pending:
            conn.execute(
                "DELETE FROM image_usage WHERE scope = ? AND illust_id IN (?, ?) AND feature = ? AND (? = '' OR source_key = ?)",
                (scope, *id_aliases(identity), feature + "_pending", owner, pending_key(feature, owner)),
            )
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def release(conn, date_key, scope, identity, feature, owner=""):
    try:
        conn.execute(
            "DELETE FROM image_usage WHERE scope = ? AND illust_id IN (?, ?) AND feature = ? AND date_key BETWEEN ? AND ? AND (? = '' OR source_key = ?)",
            (scope, *id_aliases(identity), feature, cutoff_day(date_key), date_key, owner, pending_key(feature, owner)),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def cleanup(conn, date_key, now) -> tuple[int, int]:
    cutoff = window_start(datetime.fromisoformat(now), "normal").isoformat(timespec="seconds")
    try:
        cursor = conn.execute(
            "DELETE FROM image_usage WHERE date_key < ? OR (feature IN ('normal', 'normal_pending') AND sent_at <= ?)",
            (cutoff_day(date_key), cutoff),
        )
        removed_usage = max(0, cursor.rowcount)
        cursor = conn.execute(
            "DELETE FROM source_page_cursor WHERE updated_at <= ?",
            (page_cursor_cutoff(datetime.fromisoformat(now)).isoformat(timespec="seconds"),),
        )
        conn.commit()
        return removed_usage, max(0, cursor.rowcount)
    except Exception:
        conn.rollback()
        raise


# ── SQLite 去重索引存储 ───────────────────────────────────────────────

LOG_PREFIX = "[GetPx]"
SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")
_CLEANUP_THROTTLE_SECONDS = 3600  # 每小时最多清理一次旧记录
SchemaUpgrader = Callable[[sqlite3.Connection, Path], Path | None]

class ImageIndexStore:
    def __init__(
        self,
        data_dir: Path | str,
        *,
        schema_upgrader: SchemaUpgrader | None = None,
    ):
        self._schema_upgrader = schema_upgrader
        self._db_path = Path(data_dir) / "image_index.sqlite3"
        self._blacklist_thumb_dir = Path(data_dir) / "image_blacklist" / "thumbs"
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._blacklist_thumb_dir.mkdir(parents=True, exist_ok=True)
        self._lock = asyncio.Lock()
        self._last_cleanup_ts: float = 0.0
        self._conn: sqlite3.Connection | None = None
        try:
            self._init_db()
        except Exception:
            self.close()
            raise

    @staticmethod
    def today_key() -> str:
        return datetime.now(SHANGHAI_TZ).date().isoformat()

    @staticmethod
    def now_iso() -> str:
        return datetime.now(SHANGHAI_TZ).isoformat(timespec="seconds")

    def _get_conn(self) -> sqlite3.Connection:
        """获取持久数据库连接；如已关闭则自动重建。"""
        if self._conn is None:
            self._conn = sqlite3.connect(str(self._db_path), check_same_thread=False)
            self._conn.row_factory = sqlite3.Row
            self._conn.execute("PRAGMA journal_mode=WAL")
        return self._conn

    def close(self) -> None:
        """关闭数据库连接，释放资源。"""
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception as exc:
                logger.warning(
                    f"{LOG_PREFIX} 关闭图片索引连接失败: "
                    f"错误类型={type(exc).__name__}"
                )
            self._conn = None

    async def cleanup_old_days(self, *, trigger: str = "manual") -> int:
        async with self._lock:
            removed = await run_locked_io(self._cleanup_old_days_sync, self.today_key(), trigger=trigger)
            self._last_cleanup_ts = time.monotonic()
        return removed

    async def get_used_illust_ids(
        self, scope: str, *, feature: str = "normal", ignore_history: bool = False
    ) -> set[str]:
        async with self._lock:
            return await run_locked_io(
                used_ids, self._get_conn(), self.today_key(), self.now_iso(), scope, feature, ignore_history
            )

    async def record_usage(
        self,
        *,
        scope: str,
        illust_id: str,
        feature: str,
        user_id: str = "",
        keep_pending: bool = False,
        owner: str = "",
    ) -> None:
        illust_id = str(illust_id or "")
        if not illust_id:
            return
        date_key = self.today_key()
        now = self.now_iso()
        try:
            async with self._lock:
                await run_locked_io(
                    self._record_usage_sync,
                    date_key,
                    scope,
                    illust_id,
                    feature,
                    user_id,
                    now,
                    keep_pending,
                    owner,
                )
        except Exception as exc:
            logger.warning(
                f"{LOG_PREFIX} 图片去重索引操作失败: "
                f"操作=记录占用，功能={feature}，"
                f"窗口=固定，"
                f"错误类型={type(exc).__name__}"
            )
            raise

    async def get_page_cursor(self, scope: str, source_key: str, *, feature: str = "normal") -> dict | None:
        """按业务读取仍在窗口内的分页位置，不读取旧共享键。"""
        async with self._lock:
            return await run_locked_io(
                self._get_page_cursor_sync, scope, source_key, feature
            )

    async def save_page_cursor(
        self, scope: str, source_key: str, params: dict | None, *, feature: str = "normal"
    ) -> None:
        """保存上游真实续页参数；None 表示已到底，下次从首页开始。"""
        async with self._lock:
            await run_locked_io(
                self._save_page_cursor_sync, scope, source_key, params, feature
            )

    async def reset_page_cursor(self, scope: str, source_key: str, *, feature: str = "normal") -> None:
        async with self._lock:
            await run_locked_io(self._reset_page_cursor_sync, scope, f"{feature}:{source_key}")

    async def list_safety_terms(self) -> list[dict[str, str]]:
        async with self._lock:
            return await run_locked_io(self._list_safety_terms_sync)

    async def list_blacklist_illusts(self) -> list[dict[str, Any]]:
        async with self._lock:
            return await run_locked_io(self._list_blacklist_illusts_sync)

    async def get_blacklist_illust(self, illust_id: str) -> dict[str, Any] | None:
        async with self._lock:
            return await run_locked_io(self._get_blacklist_illust_sync, illust_id)

    async def get_blacklist_thumbnail_paths(
        self, illust_ids: Iterable[str]
    ) -> dict[str, Path]:
        ids = self._normalize_ids(illust_ids)
        if not ids:
            return {}
        async with self._lock:
            return await run_locked_io(
                self._get_blacklist_thumbnail_paths_sync, ids
            )

    async def save_blacklist_thumbnail(
        self, *, illust_id: str, source_path: Path | str | None
    ) -> str:
        illust_id = str(illust_id or "")
        if not illust_id or not source_path:
            return ""
        async with self._lock:
            return await run_locked_io(
                self._save_blacklist_thumbnail_sync, illust_id, Path(source_path)
            )

    async def add_blacklist_illust(
        self,
        *,
        illust_id: str,
        title: str = "",
        author: str = "",
        source: str = "",
        record_id: str = "",
        thumb_id: str = "",
        reason: str = "",
        added_by: str = "",
    ) -> bool:
        illust_id = str(illust_id or "")
        if not illust_id:
            return False
        now = self.now_iso()
        async with self._lock:
            return await run_locked_io(
                self._add_blacklist_illust_sync,
                illust_id,
                str(title or ""),
                str(author or ""),
                str(source or ""),
                str(record_id or ""),
                str(thumb_id or ""),
                str(reason or "")[:200],
                str(added_by or "")[:100],
                now,
            )

    async def remove_blacklist_illust(self, illust_id: str) -> dict[str, Any] | None:
        illust_id = str(illust_id or "")
        if not illust_id:
            return None
        async with self._lock:
            return await run_locked_io(
                self._remove_blacklist_illust_sync, illust_id
            )

    async def claim_usage(
        self,
        *,
        scope: str,
        illust_id: str,
        feature: str,
        user_id: str = "",
        ignore_history: bool = False,
        owner: str = "",
    ) -> bool:
        illust_id = str(illust_id or "")
        if not illust_id:
            return False
        date_key = self.today_key()
        now = self.now_iso()
        try:
            async with self._lock:
                return await run_locked_io(
                    self._claim_usage_sync,
                    date_key,
                    scope,
                    illust_id,
                    feature,
                    user_id,
                    now,
                    ignore_history,
                    owner,
                )
        except Exception as exc:
            logger.warning(
                f"{LOG_PREFIX} 图片去重索引操作失败: "
                f"操作=占用，功能={feature}，窗口=固定，"
                f"错误类型={type(exc).__name__}"
            )
            raise

    async def release_usage(
        self,
        *,
        scope: str,
        illust_id: str,
        feature: str,
        owner: str = "",
    ) -> None:
        illust_id = str(illust_id or "")
        if not illust_id or not feature:
            return
        date_key = self.today_key()
        try:
            async with self._lock:
                await run_locked_io(
                    self._release_usage_sync,
                    date_key,
                    scope,
                    illust_id,
                    feature,
                    owner,
                )
        except Exception as exc:
            logger.warning(
                f"{LOG_PREFIX} 图片去重索引操作失败: "
                f"操作=释放，功能={feature}，窗口=固定，"
                f"错误类型={type(exc).__name__}"
            )
            raise

    # ── 内部同步方法 ──────────────────────────────────────────

    def _init_db(self) -> None:
        conn = self._get_conn()
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS image_usage (
                date_key TEXT NOT NULL,
                scope TEXT NOT NULL,
                source_key TEXT NOT NULL,
                illust_id TEXT NOT NULL,
                feature TEXT NOT NULL,
                user_id TEXT NOT NULL DEFAULT '',
                sent_at TEXT NOT NULL,
                PRIMARY KEY (date_key, scope, source_key, illust_id)
            )
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_image_usage_lookup
            ON image_usage (date_key, scope, source_key)
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_image_usage_claim
            ON image_usage (scope, source_key, illust_id, date_key)
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS image_blacklist (
                illust_id TEXT PRIMARY KEY,
                title TEXT NOT NULL DEFAULT '',
                author TEXT NOT NULL DEFAULT '',
                source TEXT NOT NULL DEFAULT '',
                record_id TEXT NOT NULL DEFAULT '',
                thumb_id TEXT NOT NULL DEFAULT '',
                reason TEXT NOT NULL DEFAULT '',
                added_by TEXT NOT NULL DEFAULT '',
                added_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS source_page_cursor (
                scope TEXT NOT NULL,
                source_key TEXT NOT NULL,
                page_offset INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL,
                page_params TEXT,
                PRIMARY KEY (scope, source_key)
            )
            """
        )
        conn.commit()
        reset = reset_legacy_state_once(conn)
        if reset is not None:
            logger.info(
                f"{LOG_PREFIX} 图片索引固定窗口切换完成: "
                f"removed_usage_count={reset[0]} removed_cursor_count={reset[1]}"
            )
        if self._schema_upgrader is not None:
            backup = self._schema_upgrader(conn, self._db_path)
            if backup is not None:
                logger.info(f"{LOG_PREFIX} 图片索引续页结构升级完成: version=2 backup_file={backup.name}")

    def _cleanup_old_days_sync(self, date_key: str, *, trigger: str) -> int:
        removed_usage, removed_cursors = cleanup(self._get_conn(), date_key, self.now_iso())
        removed = removed_usage + removed_cursors
        if removed or trigger != "write":
            logger.info(
                f"{LOG_PREFIX} 图片索引过期记录清理完成: trigger={trigger} "
                f"removed_usage_count={removed_usage} removed_cursor_count={removed_cursors}"
            )
        return removed

    def _maybe_cleanup_old_days_sync(self, date_key: str) -> None:
        """每小时最多清理一次，避免写操作频繁触发 DELETE。"""
        now_ts = time.monotonic()
        if now_ts - self._last_cleanup_ts < _CLEANUP_THROTTLE_SECONDS:
            return
        self._cleanup_old_days_sync(date_key, trigger="write")
        self._last_cleanup_ts = now_ts

    @staticmethod
    def _page_params(source_key: str, params: object) -> dict:
        method = "illust_recommended" if source_key == "pixiv:recommended" else "search_illust"
        return validate_continuation(method, params)

    def _get_page_cursor_sync(self, scope: str, source_key: str, feature: str = "normal") -> dict | None:
        conn = self._get_conn()
        storage_key = f"{feature}:{source_key}"
        row = conn.execute(
            """
            SELECT page_offset, updated_at, page_params FROM source_page_cursor
            WHERE scope = ? AND source_key = ?
            """,
            (scope, storage_key),
        ).fetchone()
        if row is None:
            return None
        page_offset = row["page_offset"]
        updated_at = row["updated_at"]
        try:
            updated = datetime.fromisoformat(updated_at)
            if updated.tzinfo is None:
                updated = updated.replace(tzinfo=SHANGHAI_TZ)
            cutoff = page_cursor_cutoff(datetime.fromisoformat(self.now_iso()))
            if updated <= cutoff:
                self._reset_page_cursor_sync(scope, storage_key)
                logger.info(
                    f"{LOG_PREFIX} 分页位置已过期，起点归零: feature={feature} "
                    f"previous_offset={page_offset} ttl_seconds={PAGE_CURSOR_WINDOW_SECONDS}"
                )
                return None
            params = json.loads(row["page_params"]) if row["page_params"] is not None else {"offset": page_offset}
            return self._page_params(source_key, params)
        except (ValueError, TypeError):
            self._reset_page_cursor_sync(scope, storage_key)
            logger.warning(
                f"{LOG_PREFIX} 分页位置无效，起点归零: feature={feature} reason=invalid_cursor"
            )
            return None

    def _reset_page_cursor_sync(self, scope: str, source_key: str) -> None:
        conn = self._get_conn()
        conn.execute(
            "DELETE FROM source_page_cursor WHERE scope = ? AND source_key = ?",
            (scope, source_key),
        )
        conn.commit()

    def _save_page_cursor_sync(
        self, scope: str, source_key: str, params: dict | None, feature: str = "normal"
    ) -> None:
        if params is not None:
            params = self._page_params(source_key, params)
        self._maybe_cleanup_old_days_sync(self.today_key())
        now = self.now_iso()
        conn = self._get_conn()
        source_key = f"{feature}:{source_key}"
        if params is None:
            self._reset_page_cursor_sync(scope, source_key)
            return
        conn.execute(
            """
            INSERT INTO source_page_cursor (scope, source_key, page_offset, updated_at, page_params)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(scope, source_key) DO UPDATE SET
                page_offset = excluded.page_offset,
                updated_at = excluded.updated_at,
                page_params = excluded.page_params
            """,
            (scope, source_key, params.get("offset", 0), now, json.dumps(params, sort_keys=True)),
        )
        conn.commit()

    def _list_blacklist_illusts_sync(self) -> list[dict[str, Any]]:
        conn = self._get_conn()
        rows = conn.execute(
            """
            SELECT illust_id, title, author, source, record_id, thumb_id,
                   reason, added_by, added_at
            FROM image_blacklist
            ORDER BY added_at DESC, illust_id DESC
            """
        ).fetchall()
        return [dict(row) for row in rows]

    def _list_safety_terms_sync(self) -> list[dict[str, str]]:
        # 仅升级归档时读取历史表；新安装不再创建数据库词表。
        if not self._get_conn().execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='content_safety_terms'").fetchone():
            return []
        rows = (
            self._get_conn()
            .execute(
                "SELECT term, normalized_term, added_by, added_at "
                "FROM content_safety_terms ORDER BY added_at DESC, term"
            )
            .fetchall()
        )
        return [dict(row) for row in rows]

    def _get_blacklist_thumbnail_paths_sync(
        self, illust_ids: list[str]
    ) -> dict[str, Path]:
        placeholders = ",".join("?" for _ in illust_ids)
        conn = self._get_conn()
        rows = conn.execute(
            f"""
            SELECT illust_id, thumb_id FROM image_blacklist
            WHERE illust_id IN ({placeholders})
            """,
            illust_ids,
        ).fetchall()
        thumb_dir = self._blacklist_thumb_dir.resolve()
        paths: dict[str, Path] = {}
        for row in rows:
            illust_id = str(row["illust_id"] or "")
            thumb_id = str(row["thumb_id"] or "")
            if not illust_id or not thumb_id:
                continue
            path = (self._blacklist_thumb_dir / Path(thumb_id).name).resolve()
            if thumb_dir not in path.parents:
                continue
            if path.exists():
                paths[illust_id] = path
        return paths

    def _save_blacklist_thumbnail_sync(self, illust_id: str, source_path: Path) -> str:
        if not source_path.is_file():
            return ""
        thumb_id = f"{illust_id}.jpg"
        dest_path = self._blacklist_thumb_dir / thumb_id
        tmp_path = dest_path.with_suffix(dest_path.suffix + ".tmp")
        self._blacklist_thumb_dir.mkdir(parents=True, exist_ok=True)
        try:
            shutil.copyfile(source_path, tmp_path)
            tmp_path.replace(dest_path)
        except Exception:
            # 写入失败时清理临时文件，避免残留
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError as cleanup_exc:
                logger.warning(
                    f"{LOG_PREFIX} 清理黑名单缩略图临时文件失败: "
                    f"error_type={type(cleanup_exc).__name__}"
                )
            raise
        return thumb_id

    def _add_blacklist_illust_sync(
        self,
        illust_id: str,
        title: str,
        author: str,
        source: str,
        record_id: str,
        thumb_id: str,
        reason: str,
        added_by: str,
        added_at: str,
    ) -> bool:
        conn = self._get_conn()
        cursor = conn.execute(
            """
            INSERT INTO image_blacklist (
                illust_id, title, author, source, record_id, thumb_id,
                reason, added_by, added_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(illust_id)
            DO UPDATE SET
                title = CASE
                    WHEN excluded.title != '' THEN excluded.title
                    ELSE image_blacklist.title
                END,
                author = CASE
                    WHEN excluded.author != '' THEN excluded.author
                    ELSE image_blacklist.author
                END,
                source = CASE
                    WHEN excluded.source != '' THEN excluded.source
                    ELSE image_blacklist.source
                END,
                record_id = CASE
                    WHEN excluded.record_id != '' THEN excluded.record_id
                    ELSE image_blacklist.record_id
                END,
                thumb_id = CASE
                    WHEN excluded.thumb_id != '' THEN excluded.thumb_id
                    ELSE image_blacklist.thumb_id
                END,
                reason = CASE
                    WHEN excluded.reason != '' THEN excluded.reason
                    ELSE image_blacklist.reason
                END,
                added_by = CASE
                    WHEN excluded.added_by != '' THEN excluded.added_by
                    ELSE image_blacklist.added_by
                END,
                added_at = excluded.added_at
            """,
            (
                illust_id,
                title,
                author,
                source,
                record_id,
                thumb_id,
                reason,
                added_by,
                added_at,
            ),
        )
        conn.commit()
        return cursor.rowcount > 0

    def _get_blacklist_illust_sync(self, illust_id: str) -> dict[str, Any] | None:
        conn = self._get_conn()
        row = conn.execute(
            """
            SELECT illust_id, title, author, source, record_id, thumb_id,
                   reason, added_by, added_at
            FROM image_blacklist
            WHERE illust_id = ?
            """,
            (illust_id,),
        ).fetchone()
        return dict(row) if row is not None else None

    def _remove_blacklist_illust_sync(self, illust_id: str) -> dict[str, Any] | None:
        record = self._get_blacklist_illust_sync(illust_id)
        if record is None:
            return None
        conn = self._get_conn()
        conn.execute("DELETE FROM image_blacklist WHERE illust_id = ?", (illust_id,))
        conn.commit()
        thumb_id = str(record.get("thumb_id") or "")
        if thumb_id:
            self._safe_unlink(self._blacklist_thumb_dir / Path(thumb_id).name)
        return record

    @staticmethod
    def _safe_unlink(path: Path) -> None:
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:
            logger.warning(
                f"{LOG_PREFIX} 清理黑名单缩略图失败: "
                f"error_type={type(exc).__name__}"
            )

    @staticmethod
    def _normalize_ids(values: Iterable[str]) -> list[str]:
        ids: list[str] = []
        seen: set[str] = set()
        for value in values:
            item = str(value or "").strip()
            if not item or item in seen:
                continue
            seen.add(item)
            ids.append(item)
        return ids

    def _record_usage_sync(self, date_key, scope, illust_id, feature, user_id, sent_at, keep_pending=False, owner=""):
        self._maybe_cleanup_old_days_sync(date_key)
        record(self._get_conn(), date_key, scope, illust_id, feature, user_id, sent_at, keep_pending, owner)

    def _claim_usage_sync(self, date_key, scope, illust_id, feature, user_id, sent_at, ignore_history=False, owner=""):
        self._maybe_cleanup_old_days_sync(date_key)
        return claim(self._get_conn(), date_key, scope, illust_id, feature, user_id, sent_at, ignore_history, owner)

    def _release_usage_sync(self, date_key, scope, illust_id, feature, owner=""):
        self._maybe_cleanup_old_days_sync(date_key)
        release(self._get_conn(), date_key, scope, illust_id, feature, owner)
