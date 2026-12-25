from __future__ import annotations

import asyncio
import base64
from collections import Counter
from dataclasses import asdict, is_dataclass
from datetime import date, datetime, timedelta
import hashlib
import inspect
from io import BytesIO
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
import threading
from typing import Any, Awaitable, Callable
from zoneinfo import ZoneInfo

from astrbot.api import logger
from PIL import Image

from ..async_utils import run_locked_io
from .models import CardBackground, CheckinRecord


LOG_PREFIX = "[GetPx]"
SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")
_CACHE_KEY_PATTERN = re.compile(r"[0-9a-f]{64}")
_DEFAULT_EXPECTED_SIZE = (960, 540)
# 缓存与签到卡共用内联预算，磁盘只存编码前的图片字节。
CARD_ARTWORK_MAX_EDGE = 1920
CARD_ARTWORK_MAX_BYTES = 1_500_000

Renderer = Callable[[], str | Path | Awaitable[str | Path]]


class CheckinCardCache:
    """按北京时间日期保存成卡、在线背景与跨群背景摘要。"""

    def __init__(self, root: Path, retention_days: int = 1):
        if retention_days < 1:
            raise ValueError("retention_days must be at least 1")
        self.root = Path(root).expanduser().resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.retention_days = int(retention_days)
        self._locks: dict[str, asyncio.Lock] = {}
        self._last_cleanup_date: date | None = None
        self._active_store_lock = threading.Lock()
        self._active_store_dates: dict[str, Counter[str]] = {}

    @staticmethod
    def cache_key(
        *,
        date_key: str,
        user_id: str,
        template_version: str,
        view_model: Any,
    ) -> str:
        normalized_date = _validated_date_key(date_key)
        view_model_json = json.dumps(
            view_model,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            default=_json_default,
        )
        view_model_digest = hashlib.sha256(view_model_json.encode("utf-8")).hexdigest()
        identity = json.dumps(
            {
                "date_key": normalized_date,
                "template_version": str(template_version or ""),
                "user_id": str(user_id or ""),
                "view_model_digest": view_model_digest,
            },
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        return hashlib.sha256(identity.encode("utf-8")).hexdigest()

    def get(
        self,
        date_key: str,
        key: str,
        *,
        expected_size: tuple[int, int] = _DEFAULT_EXPECTED_SIZE,
    ) -> Path | None:
        """Return a validated cache hit, removing corrupt derived files."""
        path = self._cache_path(date_key, key)
        self.cleanup_expired()
        if not path.is_file():
            return None
        rejection_reason = _card_jpeg_rejection_reason(path, expected_size)
        if rejection_reason is None:
            return path
        width, height = expected_size
        logger.warning(
            f"{LOG_PREFIX} 签到卡缓存拒绝: reason={rejection_reason} "
            f"date={date_key} size={width}x{height}"
        )
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:
            logger.warning(
                f"{LOG_PREFIX} 签到卡缓存清理失败: stage=remove_rejected_file "
                f"error_type={type(exc).__name__}"
            )
        return None

    async def store(
        self,
        date_key: str,
        key: str,
        renderer: Renderer,
        *,
        expected_size: tuple[int, int] = _DEFAULT_EXPECTED_SIZE,
    ) -> Path:
        """Render at most once for a key and atomically publish the result."""
        final_path = self._cache_path(date_key, key)
        with self._active_store_lock:
            lock = self._locks.setdefault(f"{date_key}:{key}", asyncio.Lock())
            self._active_store_dates.setdefault(date_key, Counter())[key] += 1
        try:
            async with lock:
                cached = await asyncio.to_thread(
                    self.get,
                    date_key,
                    key,
                    expected_size=expected_size,
                )
                if cached is not None:
                    logger.debug(
                        f"{LOG_PREFIX} 签到卡缓存并发命中: date={date_key} "
                        f"size={expected_size[0]}x{expected_size[1]}"
                    )
                    return cached

                rendered = renderer()
                source = await rendered if inspect.isawaitable(rendered) else rendered
                stored = await run_locked_io(
                    self._store_sync, Path(source), final_path, expected_size
                )
                logger.debug(
                    f"{LOG_PREFIX} 签到卡缓存写入完成: date={date_key} "
                    f"size={expected_size[0]}x{expected_size[1]}"
                )
                return stored
        finally:
            self._end_store(date_key, key)

    def background_key(
        self, record: CheckinRecord, safety_identity: dict,
        background: CardBackground | None = None,
    ) -> str:
        """摘要跟随数据库原作品，图片跟随实际选中页。两者均独立于主题和输出画质。"""
        return self.cache_key(
            date_key=record.date_key,
            user_id=record.user_id,
            template_version="daily-background:1",
            view_model={
                "illust_id": background.illust_id if background else record.background_illust_id,
                "quality": background.quality if background else record.background_quality,
                "source": background.source if background else record.background_source,
                "policy": safety_identity,
            },
        )

    def get_background(self, record: CheckinRecord, safety_identity: dict) -> CardBackground | None:
        """Read the background summary for a daily safety variant."""
        try:
            key = self.background_key(record, safety_identity)
            path = self._cache_path(record.date_key, key, ".json")
            data = json.loads(path.read_text(encoding="utf-8"))
            fields = ("mode", "source", "illust_id", "title", "author", "quality")
            if not isinstance(data, dict) or set(data) != set(fields):
                raise ValueError("invalid background summary")
            if any(not isinstance(data[field], str) for field in fields):
                raise ValueError("invalid background field")
            if data["mode"] != "pixiv_daily" or not data["illust_id"]:
                raise ValueError("invalid online background")
            return CardBackground(**data)
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as exc:
            logger.warning(
                f"{LOG_PREFIX} 签到背景缓存读取失败: error_type={type(exc).__name__}"
            )
            return None

    def get_background_image(
        self, record: CheckinRecord, safety_identity: dict, background: CardBackground
    ) -> str | None:
        """只交付已验证的内联内容，缓存路径不会进入临时文件清理流程。"""
        self.cleanup_expired()
        try:
            key = self.background_key(record, safety_identity, background)
            path = self._cache_path(record.date_key, key, ".bg")
            with path.open("rb") as stream:
                payload = stream.read(CARD_ARTWORK_MAX_BYTES + 1)
            if len(payload) > CARD_ARTWORK_MAX_BYTES:
                raise ValueError("oversized background")
            with Image.open(BytesIO(payload)) as image:
                mime = Image.MIME.get(image.format, "")
                if not mime.startswith("image/") or max(image.size) > CARD_ARTWORK_MAX_EDGE:
                    raise ValueError("invalid background")
                image.load()
            return f"data:{mime};base64,{base64.b64encode(payload).decode('ascii')}"
        except FileNotFoundError:
            return None
        except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as exc:
            logger.warning(
                f"{LOG_PREFIX} 签到背景图片缓存不可用: error_type={type(exc).__name__}"
            )
            return None

    def store_background(
        self, record: CheckinRecord, safety_identity: dict, background: CardBackground
    ) -> None:
        """先原子发布已内联的图片，再发布摘要，不保存路径、下载地址或完整作品元数据。"""
        if background.mode != "pixiv_daily" or not background.illust_id or not background.data_url:
            return
        payload = base64.b64decode(background.data_url.partition(",")[2], validate=True)
        if not 0 < len(payload) <= CARD_ARTWORK_MAX_BYTES:
            raise ValueError("invalid background byte count")
        date_key = record.date_key
        key = self.background_key(record, safety_identity)
        image_key = self.background_key(record, safety_identity, background)
        image_path = self._cache_path(date_key, image_key, ".bg")
        summary_path = self._cache_path(date_key, key, ".json")
        data = {
            field: getattr(background, field)
            for field in ("mode", "source", "illust_id", "title", "author", "quality")
        }
        keys = {key, image_key}
        with self._active_store_lock:
            self._active_store_dates.setdefault(date_key, Counter()).update(keys)
        try:
            self._publish_bytes(image_path, payload)
            self._publish_bytes(summary_path, json.dumps(data, ensure_ascii=False).encode("utf-8"))
        finally:
            for active_key in keys:
                self._end_store(date_key, active_key)

    @staticmethod
    def _publish_bytes(path: Path, payload: bytes) -> None:
        temporary = None
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                mode="wb", dir=path.parent,
                prefix=f".{path.stem}.", suffix=".tmp", delete=False,
            ) as stream:
                temporary = Path(stream.name)
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def cleanup_expired(
        self,
        *,
        today: date | None = None,
        force: bool = False,
    ) -> int:
        """Remove expired date directories and temporary files once per day."""
        current = today or datetime.now(SHANGHAI_TZ).date()
        if not force and self._last_cleanup_date == current:
            return 0

        removed = 0
        cleanup_incomplete = False
        cutoff = current - timedelta(days=self.retention_days - 1)
        with self._active_store_lock:
            deferred_expired_store = any(
                active_date is not None and active_date < cutoff
                for active_date in (
                    _directory_date(date_key) for date_key in self._active_store_dates
                )
            )
            try:
                self.root.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                logger.warning(
                    f"{LOG_PREFIX} 签到卡缓存清理失败: stage=prepare_cache_dir "
                    f"error_type={type(exc).__name__}"
                )
                return 0
            try:
                entries = tuple(self.root.iterdir())
            except OSError as exc:
                logger.warning(
                    f"{LOG_PREFIX} 签到卡缓存清理失败: stage=read_cache_dir "
                    f"error_type={type(exc).__name__}"
                )
                return 0
            for entry in entries:
                try:
                    if entry.is_file() or entry.is_symlink():
                        if entry.name.endswith(".tmp"):
                            entry.unlink(missing_ok=True)
                            removed += 1
                        elif entry.is_symlink():
                            entry_date = _directory_date(entry.name)
                            if entry_date is not None and entry_date < cutoff:
                                entry.unlink(missing_ok=True)
                                removed += 1
                        continue

                    if not entry.is_dir():
                        continue
                    entry_date = _directory_date(entry.name)
                    if entry_date is None:
                        continue
                    if entry.name in self._active_store_dates:
                        if entry_date < cutoff:
                            deferred_expired_store = True
                        continue
                    try:
                        resolved = _inside(entry, self.root)
                    except ValueError:
                        cleanup_incomplete = True
                        logger.warning(
                            f"{LOG_PREFIX} 签到卡缓存清理跳过越界目录"
                        )
                        continue
                    if entry_date < cutoff:
                        shutil.rmtree(resolved)
                        removed += 1
                        continue
                    for temporary in resolved.glob("*.tmp"):
                        if temporary.is_file() or temporary.is_symlink():
                            temporary.unlink(missing_ok=True)
                            removed += 1
                except OSError as exc:
                    cleanup_incomplete = True
                    logger.warning(
                        f"{LOG_PREFIX} 签到卡缓存清理失败: stage=remove_cache_entry "
                        f"error_type={type(exc).__name__}"
                    )

            self._locks = {
                lock_key: lock
                for lock_key, lock in self._locks.items()
                if lock.locked()
                or (lock_date := _directory_date(lock_key.split(":", 1)[0])) is None
                or lock_date >= cutoff
            }

        if removed:
            logger.debug(
                f"{LOG_PREFIX} 签到卡缓存清理完成: removed_count={removed} "
                f"cutoff_date={cutoff.isoformat()}"
            )
        if not deferred_expired_store and not cleanup_incomplete:
            self._last_cleanup_date = current
        return removed

    def clear(self) -> tuple[int, int, int]:
        """Return bytes freed, files deleted and active files skipped."""
        freed = deleted = skipped = 0
        # 同一把锁覆盖活跃键检查和删除，避免渲染或原子写入在两者之间启动。
        with self._active_store_lock:
            if not self.root.exists():
                return 0, 0, 0
            for directory in self.root.iterdir():
                if directory.is_symlink() or _directory_date(directory.name) is None:
                    continue
                try:
                    if not directory.is_dir() or _inside(directory, self.root) != directory:
                        continue
                    active = self._active_store_dates.get(directory.name, {})
                    for path in directory.iterdir():
                        if path.suffix not in {".jpg", ".json", ".bg", ".tmp"}:
                            continue
                        # 成卡、摘要和背景分别按键保护，临时文件名为 .<key>.<随机串>.tmp。
                        key = path.name.lstrip(".").partition(".")[0]
                        if key in active:
                            skipped += 1
                            continue
                        try:
                            if path.is_symlink() or not path.is_file():
                                continue
                            size = path.stat().st_size
                            path.unlink()
                        except OSError as exc:
                            logger.warning(
                                f"{LOG_PREFIX} 签到卡缓存清理失败: stage=remove_file "
                                f"error_type={type(exc).__name__}"
                            )
                            continue
                        freed += size
                        deleted += 1
                    if not active and not any(directory.iterdir()):
                        directory.rmdir()
                except (OSError, ValueError) as exc:
                    logger.warning(
                        f"{LOG_PREFIX} 签到卡缓存清理失败: stage=clear_directory "
                        f"error_type={type(exc).__name__}"
                    )
        return freed, deleted, skipped

    def _end_store(self, date_key: str, key: str) -> None:
        with self._active_store_lock:
            active = self._active_store_dates[date_key]
            active[key] -= 1
            if not active[key]:
                del active[key]
            if not active:
                del self._active_store_dates[date_key]

    def _cache_path(self, date_key: str, key: str, suffix: str = ".jpg") -> Path:
        normalized_date = _validated_date_key(date_key)
        normalized_key = str(key or "")
        if _CACHE_KEY_PATTERN.fullmatch(normalized_key) is None:
            raise ValueError("cache key must be a lowercase SHA-256 digest")
        path = self.root / normalized_date / f"{normalized_key}{suffix}"
        if _inside(path, self.root) != path:
            raise ValueError("cache path must not be redirected")
        return path

    @staticmethod
    def _store_sync(
        source: Path,
        final_path: Path,
        expected_size: tuple[int, int],
    ) -> Path:
        if not source.is_file():
            raise ValueError("renderer did not produce a file")
        final_path.parent.mkdir(parents=True, exist_ok=True)
        temporary_path: Path | None = None
        try:
            with (
                source.open("rb") as source_file,
                tempfile.NamedTemporaryFile(
                    mode="wb",
                    dir=final_path.parent,
                    prefix=f".{final_path.stem}.",
                    suffix=".tmp",
                    delete=False,
                ) as temporary_file,
            ):
                temporary_path = Path(temporary_file.name)
                shutil.copyfileobj(source_file, temporary_file)
                temporary_file.flush()
                os.fsync(temporary_file.fileno())

            if not is_valid_card_jpeg(temporary_path, expected_size):
                width, height = expected_size
                raise ValueError(
                    f"renderer output must be a valid {width}x{height} JPEG"
                )
            os.replace(temporary_path, final_path)
            temporary_path = None
            return final_path.resolve()
        finally:
            if temporary_path is not None:
                try:
                    temporary_path.unlink(missing_ok=True)
                except OSError as exc:
                    logger.warning(
                        f"{LOG_PREFIX} 签到卡缓存清理失败: "
                        f"stage=remove_temp_file error_type={type(exc).__name__}"
                    )


def _validated_date_key(value: str) -> str:
    raw = str(value or "")
    try:
        parsed = date.fromisoformat(raw)
    except ValueError as exc:
        raise ValueError("date_key must use YYYY-MM-DD") from exc
    if parsed.isoformat() != raw:
        raise ValueError("date_key must use YYYY-MM-DD")
    return raw


def _directory_date(name: str) -> date | None:
    try:
        parsed = date.fromisoformat(name)
    except ValueError:
        return None
    return parsed if parsed.isoformat() == name else None


def _inside(path: Path, root: Path) -> Path:
    resolved_root = root.resolve()
    resolved_path = path.resolve()
    try:
        resolved_path.relative_to(resolved_root)
    except ValueError as exc:
        raise ValueError("cache path escapes its root") from exc
    return resolved_path


def is_valid_card_jpeg(path: Path, expected_size: tuple[int, int]) -> bool:
    return _card_jpeg_rejection_reason(path, expected_size) is None


def _card_jpeg_rejection_reason(
    path: Path, expected_size: tuple[int, int]
) -> str | None:
    try:
        with Image.open(path) as image:
            if image.format != "JPEG":
                return "format_mismatch"
            if image.size != expected_size:
                return "size_mismatch"
            image.verify()
        return None
    except (OSError, ValueError):
        return "corrupt_or_unreadable"


def _json_default(value: Any) -> Any:
    if is_dataclass(value) and not isinstance(value, type):
        return asdict(value)
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, (set, frozenset)):
        return sorted(value, key=repr)
    raise TypeError(f"unsupported cache key value: {type(value).__name__}")
