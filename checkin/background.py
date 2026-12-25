from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
import hashlib
from pathlib import Path
import random
import time
import uuid

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent
from astrbot.core.star.star_tools import StarTools
from PIL import Image as PILImage

from ..async_utils import finish_on_cancel
from ..pixiv.client import SourceRequest
from ..pixiv.downloader import cleanup
from ..pixiv.safety import (
    blacklist_reason_for_illust,
    event_scope,
    filter_blacklisted_illusts,
    filter_manga,
    resolve_content_safety_policy,
    split_config_tags,
)
from ..pixiv.search import PixivSearchService
from ..pixiv.usage import usage_id
from .models import (
    CardBackground,
    CheckinRecord,
    DEFAULT_CHECKIN_RENDER_TIER,
    get_checkin_render_tier,
    normalize_checkin_render_tier,
)


CHECKIN_ARTWORK_TARGET_RATIO = 0.75
CHECKIN_ARTWORK_TOLERANCE = 0.20

# Lolicon aspectRatio 只接受数值条件组合（gt/gte/lt/lte/eq，如 "gt0.6lt0.9"）；
# "vertical"/"landscape" 等枚举值不是合法语法，传了等于没筛。
# 由目标比例和容差推导，保持与本地精筛同一数值口径。
CHECKIN_ARTWORK_ASPECT_PARAM = (
    f"gt{CHECKIN_ARTWORK_TARGET_RATIO * (1 - CHECKIN_ARTWORK_TOLERANCE):.2f}"
    f"lt{CHECKIN_ARTWORK_TARGET_RATIO * (1 + CHECKIN_ARTWORK_TOLERANCE):.2f}"
)


def filter_illusts_by_aspect_ratio(
    illusts: list[dict],
    target_ratio: float,
    tolerance: float,
) -> list[dict]:
    if target_ratio <= 0:
        return list(illusts)
    return [
        illust
        for illust in illusts
        if aspect_ratio_matches(illust, target_ratio, tolerance)
    ]


def aspect_ratio_matches(illust: dict, target_ratio: float, tolerance: float) -> bool:
    if target_ratio <= 0:
        return True
    actual_ratio = illust_aspect_ratio(illust)
    if actual_ratio <= 0:
        return False
    allowed_delta = target_ratio * max(0.0, tolerance)
    return abs(actual_ratio - target_ratio) <= allowed_delta


def illust_aspect_ratio(illust: dict) -> float:
    width, height = illust_dimensions(illust)
    if width <= 0 or height <= 0:
        return 0.0
    return width / height


def illust_dimensions(illust: dict) -> tuple[int, int]:
    width = _positive_int(illust.get("width"))
    height = _positive_int(illust.get("height"))
    if width > 0 and height > 0:
        return width, height

    meta_pages = illust.get("meta_pages") or []
    if meta_pages:
        first_page = meta_pages[0] or {}
        image_urls = first_page.get("image_urls") or {}
        width = _positive_int(first_page.get("width") or image_urls.get("width"))
        height = _positive_int(first_page.get("height") or image_urls.get("height"))
        if width > 0 and height > 0:
            return width, height

    return 0, 0


def _positive_int(value: object) -> int:
    try:
        result = int(float(value))
    except (TypeError, ValueError):
        return 0
    return result if result > 0 else 0


_CHECKIN_BACKGROUND_MODE_LABELS = {
    "pixiv_daily": "在线图片",
    "custom": "自定义背景",
    "fallback": "占位图",
}

_CALENDAR_BG_RATIO = 16 / 9
_CALENDAR_BG_RATIO_TOLERANCE = 0.10
# Lolicon aspectRatio 支持数值条件组合（gt/gte/lt/lte/eq）；
# "landscape"/"portrait" 等枚举值不是合法语法，传了等于没筛。
_CALENDAR_BG_ASPECT_PARAM = "gt1.7lt1.8"

LOG_PREFIX = "[GetPx]"
PLUGIN_NAME = "astrbot_plugin_get_px"
CHECKIN_BACKGROUND_PAGE_ATTEMPTS = 5
CHECKIN_PREVIEW_BACKGROUND_TTL_SECONDS = 300.0
CHECKIN_BACKGROUND_REFRESH_COST_MAX = 300


@dataclass(frozen=True)
class _RenderOptionsSnapshot:
    avatar_enabled: bool
    quality_tier: str
    background_mode: str
    background_tag: str
    custom_background: str
    background_refresh_cost: int
    request_timeout: float
    filter_manga: bool
    pixiv_token_configured: bool

def resolve_dep(host, name: str, default=None):
    """Read a live attribute from host, falling back to host.services."""
    if hasattr(host, name):
        return getattr(host, name)
    services = getattr(host, "services", None)
    if services is not None and hasattr(services, name):
        return getattr(services, name)
    return default

def read_checkin_render_options(host):
    """Read check-in render options snapshot, supporting minimal test doubles."""
    reader = getattr(host, "checkin_render_options", None)
    if callable(reader):
        return reader()
    return _RenderOptionsSnapshot(
        avatar_enabled=host._cfg_bool("checkin_avatar_enabled", True),
        quality_tier=host._cfg_str(
            "checkin_card_quality_tier", DEFAULT_CHECKIN_RENDER_TIER
        ),
        background_mode=host._cfg_str("checkin_background_mode", "pixiv_daily")
        or "pixiv_daily",
        background_tag=host._cfg_str("checkin_background_tag", ""),
        custom_background=host._cfg_str("checkin_custom_background", ""),
        background_refresh_cost=host._cfg_int(
            "checkin_background_refresh_cost",
            100,
            0,
            CHECKIN_BACKGROUND_REFRESH_COST_MAX,
        ),
        request_timeout=host._cfg_float("request_timeout", 30.0, 5.0, 120.0),
        filter_manga=host._cfg_bool("filter_manga", True),
        pixiv_token_configured=bool(host._cfg_str("pixiv_refresh_token", "")),
    )

async def read_safety_policy(host, event: AstrMessageEvent | None = None):
    """Resolve content safety policy via public reader or safety evaluator."""
    return await resolve_content_safety_policy(host, event)

def checkin_background_from_record(record: CheckinRecord) -> CardBackground:
    """Reconstruct a background metadata placeholder from a stored record."""
    return CardBackground(
        mode=record.background_mode or "fallback",
        source=record.background_source,
        illust_id=record.background_illust_id,
        title=record.background_title,
        author=record.background_author,
        quality=str(getattr(record, "background_quality", "") or ""),
    )

def record_checkin_render_tier(record: CheckinRecord) -> str:
    """Normalize the persisted render tier stored on a check-in record."""
    return normalize_checkin_render_tier(
        getattr(record, "render_tier", DEFAULT_CHECKIN_RENDER_TIER)
    )

def select_pixiv_detail_page(illust: dict, page: int) -> dict | None:
    """把 Pixiv 详情转换为 Lolicon 记录所指向的具体页面。"""
    if page < 0:
        return None
    meta_pages = illust.get("meta_pages") or []
    if not meta_pages:
        return illust if page == 0 else None
    if page >= len(meta_pages):
        return None
    page_data = meta_pages[page] or {}
    page_urls = page_data.get("image_urls") or {}
    selected = dict(illust)
    selected["id"] = f"{illust['id']}:{page}"
    selected["meta_single_page"] = {
        "original_image_url": str(page_urls.get("original") or "")
    }
    selected["image_urls"] = dict(page_urls)
    selected["meta_pages"] = [page_data]
    return selected

def _checkin_background_mode_label(background: CardBackground | None) -> str:
    mode = getattr(background, "mode", "") or "none"
    return _CHECKIN_BACKGROUND_MODE_LABELS.get(str(mode), str(mode))

def _is_online_background(background: CardBackground | None) -> bool:
    return bool(
        background is not None
        and background.mode == "pixiv_daily"
        and background.source
        and background.illust_id
    )


class CheckinBackgroundService:
    """Manage background selection, restore, and owner-scoped claims."""

    def __init__(self, host, *, search_service=None):
        self.host = host
        self._search_service = search_service
        self._preview_sequence = 0
        self._preview_background_ids: dict[str, list[tuple[str, float]]] = {}

    def _search_service_instance(self):
        if self._search_service is not None:
            return self._search_service
        wired = resolve_dep(self.host, "pixiv_search")
        if wired is not None:
            return wired
        return PixivSearchService.from_plugin(self.host)

    def render_options(self):
        return read_checkin_render_options(self.host)

    def configured_render_tier(self) -> str:
        return normalize_checkin_render_tier(self.render_options().quality_tier)

    def _claim_key(self, event: AstrMessageEvent, illust_id: str) -> tuple[str, str]:
        return (event_scope(event), usage_id(illust_id))

    async def record_background(
        self,
        event: AstrMessageEvent,
        background: CardBackground | None,
        *,
        owner: str = "",
    ) -> None:
        if not _is_online_background(background):
            return
        assert background is not None
        illust = dict(background.illust or {})
        illust.setdefault("id", background.illust_id)
        illust.setdefault("title", background.title)
        illust.setdefault("user", {"name": background.author})
        await self._search_service_instance().record_image_usage(
            event,
            illust,
            feature="checkin",
            user_id=str(event.get_sender_id() or ""),
            keep_pending=not bool(owner),
            owner=owner,
        )

    async def restore_background(
        self,
        event: AstrMessageEvent,
        record: CheckinRecord,
        *,
        policy=None,
    ) -> CardBackground:
        opts = self.render_options()
        saved = checkin_background_from_record(record)
        if record.background_mode == "custom":
            custom_path = self.resolve_custom_background_path(opts.custom_background)
            if custom_path is not None:
                logger.debug(f"{LOG_PREFIX} 签到背景恢复完成: mode=custom")
                return replace(saved, image_path=str(custom_path), mode="custom")
            logger.warning(
                f"{LOG_PREFIX} 签到背景恢复失败: mode=custom "
                f"reason=custom_file_unavailable"
            )
            return replace(saved, mode="fallback")

        if not record.background_illust_id:
            logger.debug(f"{LOG_PREFIX} 签到背景恢复跳过: reason=no_persisted_illust")
            return replace(saved, mode="fallback")

        if policy is None:
            policy = await read_safety_policy(self.host, event)
        source = str(record.background_source or "")
        detail_id_text = str(record.background_illust_id)
        detail_page = 0
        if source.startswith("lolicon:"):
            detail_id_text, separator, page_text = detail_id_text.partition(":")
            if separator:
                try:
                    detail_page = int(page_text)
                except ValueError:
                    logger.warning(
                        f"{LOG_PREFIX} 签到背景恢复失败: "
                        f"reason=invalid_lolicon_page"
                    )
                    return replace(saved, mode="fallback")
            if not opts.pixiv_token_configured:
                logger.warning(
                    f"{LOG_PREFIX} 签到背景恢复失败: "
                    f"reason=lolicon_restore_requires_pixiv_token"
                )
                return replace(saved, mode="fallback")
        try:
            detail_id = int(detail_id_text)
        except ValueError:
            logger.warning(
                f"{LOG_PREFIX} 签到背景恢复失败: reason=invalid_illust_id"
            )
            return replace(saved, mode="fallback")
        client = resolve_dep(self.host, "client")
        if client is None and callable(getattr(self.host, "_init_client", None)):
            self.host._init_client()
            client = resolve_dep(self.host, "client")
        if client is None:
            logger.warning(
                f"{LOG_PREFIX} 签到背景恢复失败: reason=pixiv_client_unavailable"
            )
            return replace(saved, mode="fallback")

        try:
            illust = await client.illust_detail(detail_id)
            if not illust:
                logger.warning(
                    f"{LOG_PREFIX} 签到背景恢复失败: reason=detail_not_found "
                    f"illust_id={record.background_illust_id}"
                )
                return replace(saved, mode="fallback")
            if source.startswith("lolicon:"):
                illust = select_pixiv_detail_page(illust, detail_page)
                if not illust:
                    logger.warning(
                        f"{LOG_PREFIX} 签到背景恢复失败: "
                        f"reason=detail_page_not_found "
                        f"illust_id={record.background_illust_id}"
                    )
                    return replace(saved, mode="fallback")
            if blacklist_reason_for_illust(
                illust, record.background_illust_id, policy
            ):
                logger.warning(
                    f"{LOG_PREFIX} 签到背景恢复被内容安全策略拒绝: "
                    f"illust_id={record.background_illust_id}"
                )
                return replace(saved, mode="fallback")
            if not filter_illusts_by_aspect_ratio(
                [illust],
                CHECKIN_ARTWORK_TARGET_RATIO,
                CHECKIN_ARTWORK_TOLERANCE,
            ):
                logger.warning(
                    f"{LOG_PREFIX} 签到背景恢复拒绝非 3:4 作品 {record.background_illust_id}"
                )
                return replace(saved, mode="fallback")
            if source.startswith("lolicon:"):
                illust = dict(illust)
                illust["_source"] = "lolicon"

            saved_quality = str(getattr(record, "background_quality", "") or "")
            background_quality = saved_quality or get_checkin_render_tier(
                record_checkin_render_tier(record)
            ).background_quality
            downloader = resolve_dep(self.host, "downloader")
            path, actual_quality, file_size = await downloader.download_for_send(
                illust,
                background_quality,
                timeout=opts.request_timeout,
                size_limit_bytes=0,
                log_context=f"[签到背景恢复] 作品 {record.background_illust_id}",
            )
            logger.debug(
                f"{LOG_PREFIX} 签到背景恢复完成: mode=pixiv_daily "
                f"source={source.partition(':')[0] or 'unknown'} "
                f"illust_id={record.background_illust_id} quality={actual_quality}"
            )
            return CardBackground(
                image_path=path,
                mode="pixiv_daily",
                source=record.background_source,
                illust_id=record.background_illust_id,
                title=record.background_title,
                author=record.background_author,
                illust=illust,
                quality=actual_quality,
                file_size=file_size,
            )
        except Exception as e:
            logger.warning(
                f"{LOG_PREFIX} 签到背景恢复失败，使用占位图: "
                f"illust_id={record.background_illust_id} "
                f"error_type={type(e).__name__}"
            )
            return replace(saved, mode="fallback")

    async def prepare_background(
        self,
        event: AstrMessageEvent,
        record: CheckinRecord,
        *,
        claim_usage: bool = True,
        refresh_preview: bool = False,
        render_tier: str | None = None,
        policy=None,
        owner: str = "",
    ) -> CardBackground | None:
        opts = self.render_options()
        mode = opts.background_mode or "pixiv_daily"
        if mode == "custom":
            custom_path = self.resolve_custom_background_path(opts.custom_background)
            if custom_path:
                logger.debug(f"{LOG_PREFIX} 签到背景选择完成: mode=custom")
                return CardBackground(
                    image_path=str(custom_path),
                    mode="custom",
                    source="custom",
                )
            logger.info(f"{LOG_PREFIX} 签到自定义背景不可用，回退在线图片源背景")

        preview_nonce = 0
        preview_excluded_ids: set[str] = set()
        if refresh_preview:
            preview_nonce = self._preview_sequence + 1
            self._preview_sequence = preview_nonce
            now_monotonic = time.monotonic()
            for recent_user_id, recent_items in list(
                self._preview_background_ids.items()
            ):
                active_items = [
                    (illust_id, created_at)
                    for illust_id, created_at in recent_items
                    if now_monotonic - created_at
                    < CHECKIN_PREVIEW_BACKGROUND_TTL_SECONDS
                ]
                if active_items:
                    self._preview_background_ids[recent_user_id] = active_items[-20:]
                else:
                    self._preview_background_ids.pop(recent_user_id, None)
            active_recent = list(
                self._preview_background_ids.get(record.user_id, ())
            )
            self._preview_background_ids[record.user_id] = active_recent
            preview_excluded_ids.update(item[0] for item in active_recent)

        pixiv_bg = await self.download_pixiv_background(
            event,
            record,
            claim_usage=claim_usage,
            preview_nonce=preview_nonce,
            preview_excluded_ids=preview_excluded_ids,
            background_quality=get_checkin_render_tier(
                render_tier or normalize_checkin_render_tier(opts.quality_tier)
            ).background_quality,
            _policy=policy,
            owner=owner,
        )
        if pixiv_bg is not None:
            if refresh_preview and pixiv_bg.illust_id:
                recent = list(self._preview_background_ids.get(record.user_id, ()))
                recent.append((pixiv_bg.illust_id, time.monotonic()))
                self._preview_background_ids[record.user_id] = recent[-20:]
            return pixiv_bg
        logger.info(
            f"{LOG_PREFIX} 签到背景选择失败，使用占位图: "
            f"reason=no_available_online_background"
        )
        return CardBackground(mode="fallback", source="fallback")

    def resolve_custom_background_path(self, value: str) -> Path | None:
        raw = str(value or "").strip().strip('"')
        if not raw:
            return None
        path = Path(raw)
        if not path.is_absolute():
            path = Path(StarTools.get_data_dir(PLUGIN_NAME)) / raw
        try:
            resolved = path.resolve()
        except OSError as exc:
            logger.debug(
                f"{LOG_PREFIX} 签到自定义背景不可用: stage=resolve "
                f"error_type={type(exc).__name__}"
            )
            return None
        if not resolved.is_file():
            logger.debug(f"{LOG_PREFIX} 签到自定义背景不可用: reason=file_not_found")
            return None
        if resolved.suffix.lower() not in {".jpg", ".jpeg", ".png", ".webp"}:
            logger.debug(
                f"{LOG_PREFIX} 签到自定义背景不可用: reason=unsupported_format"
            )
            return None
        try:
            with PILImage.open(resolved) as img:
                img.verify()
        except Exception:
            logger.debug(
                f"{LOG_PREFIX} 签到自定义背景不可用: reason=corrupt_or_unreadable"
            )
            return None
        return resolved

    async def background_candidates(
        self,
        items,
        policy,
        used_ids: set[str],
        *,
        ratio: float,
        tolerance: float,
        allow_reuse: bool = False,
    ) -> tuple[list[dict], str]:
        """两类背景共用安全与比例检查，只有日历允许在全用过时复用。"""
        if self.render_options().filter_manga:
            items = filter_manga(items)
        items = filter_blacklisted_illusts(items, policy)
        items = filter_illusts_by_aspect_ratio(items, ratio, tolerance)
        if not items:
            return [], "filtered_out"
        fresh = [
            item for item in items if usage_id(item.get("id")) not in used_ids
        ]
        if fresh or allow_reuse:
            return fresh or items, ""
        return [], "used_or_pending"

    async def background_allowed(
        self, illust: dict, illust_id: str, policy
    ) -> bool:
        if not illust_id:
            return False
        return not blacklist_reason_for_illust(illust, illust_id, policy)

    async def download_pixiv_background(
        self,
        event: AstrMessageEvent,
        record: CheckinRecord,
        *,
        claim_usage: bool = True,
        preview_nonce: int = 0,
        preview_excluded_ids: set[str] | None = None,
        background_quality: str = "medium",
        _policy=None,
        owner: str = "",
    ) -> CardBackground | None:
        if _policy is None:
            _policy = await read_safety_policy(self.host, event)
        tag_config = self.render_options().background_tag
        for tag in self.background_tag_candidates(tag_config):
            if not tag and str(tag_config or "").strip():
                logger.info(
                    f"{LOG_PREFIX} 签到标签未取得背景，尝试随机推荐: fallback=untagged"
                )
            background = await self.download_background_for_tag(
                event,
                record,
                tag,
                policy=_policy,
                claim_usage=claim_usage,
                preview_nonce=preview_nonce,
                preview_excluded_ids=preview_excluded_ids,
                background_quality=background_quality,
                owner=owner,
            )
            if background is not None:
                return background
        return None

    async def download_background_for_tag(
        self,
        event: AstrMessageEvent,
        record: CheckinRecord,
        selected_tag: str,
        *,
        policy,
        claim_usage: bool,
        preview_nonce: int,
        preview_excluded_ids: set[str] | None,
        background_quality: str,
        owner: str = "",
    ) -> CardBackground | None:
        used_ids = {usage_id(value) for value in preview_excluded_ids or ()}
        used_ids.update(await self.background_used_ids(event))
        image_index = resolve_dep(self.host, "image_index")
        request_state = SourceRequest()
        page_attempt = 0
        while page_attempt < CHECKIN_BACKGROUND_PAGE_ATTEMPTS:
            retried_home = request_state.retried_first_page
            try:
                illusts, raw_count, source_key = (
                    await self._search_service_instance().fetch_source_candidates(
                        event,
                        selected_tag,
                        count=20,
                        aspect_ratio=CHECKIN_ARTWORK_ASPECT_PARAM,
                        use_page_cursor=not preview_nonce,
                        feature="checkin",
                        policy=policy,
                        request_state=request_state,
                    )
                )
            except Exception as exc:
                logger.warning(
                    f"{LOG_PREFIX} 签到背景请求失败: tag_configured={'yes' if selected_tag else 'no'} "
                    f"error_type={type(exc).__name__}"
                )
                return None
            page_attempt += 1 + int(
                request_state.retried_first_page and not retried_home
            )
            try:
                illusts, reason = await self.background_candidates(
                    illusts,
                    policy,
                    used_ids,
                    ratio=CHECKIN_ARTWORK_TARGET_RATIO,
                    tolerance=CHECKIN_ARTWORK_TOLERANCE,
                )
            except RuntimeError as exc:
                logger.warning(
                    f"{LOG_PREFIX} 签到背景安全检查不可用，本阶段停止选图: error_type={type(exc).__name__}"
                )
                return None
            if illusts:
                break
            if raw_count == 0:
                reason = "empty_batch"
            if (
                not preview_nonce
                and image_index is not None
                and request_state.source == "pixiv"
            ):
                await self.save_page_cursor(event, source_key, request_state)
            logger.info(
                f"{LOG_PREFIX} 签到背景本批未选出可用作品: batch={page_attempt} raw_count={raw_count} "
                f"reason={reason} has_next={'no' if request_state.exhausted else 'yes'} "
                f"selection={'tagged' if selected_tag else 'untagged'}"
            )
            if request_state.exhausted:
                return None
        else:
            logger.info(
                f"{LOG_PREFIX} 签到背景本阶段候选批次已耗尽: max_batches={CHECKIN_BACKGROUND_PAGE_ATTEMPTS} "
                f"selection={'tagged' if selected_tag else 'untagged'}"
            )
            return None

        seed_text = f"checkin-bg|{record.date_key}|{record.user_id}|{source_key}"
        if preview_nonce:
            seed_text += f"|{preview_nonce}"
        seed = int.from_bytes(
            hashlib.sha256(seed_text.encode("utf-8")).digest()[:8], "big"
        )
        start = seed % len(illusts)
        ordered = illusts[start:] + illusts[:start]
        timeout_sec = self.render_options().request_timeout
        downloader = resolve_dep(self.host, "downloader")
        claim_owner = owner or uuid.uuid4().hex
        for idx, illust in enumerate(ordered[:8], 1):
            illust_id = str(illust.get("id") or "")
            if not await self.background_allowed(illust, illust_id, policy):
                continue
            claimed = False
            if claim_usage:
                claimed = await self.claim_background_usage(
                    event, illust_id, owner=claim_owner
                )
                if not claimed:
                    logger.debug(
                        f"{LOG_PREFIX} 签到背景候选未取得占用: illust_id={illust_id} reason=claim_rejected"
                    )
                    continue
            title = illust.get("title", "无标题")
            background_ready = False
            path = ""
            try:
                path, actual_q, file_size = await downloader.download_for_send(
                    illust,
                    background_quality,
                    timeout=timeout_sec,
                    size_limit_bytes=0,
                    log_context=f"[签到背景 {idx}] 作品 {illust_id}",
                )
                author = str((illust.get("user") or {}).get("name") or "")
                background = CardBackground(
                    image_path=path,
                    mode="pixiv_daily",
                    source=source_key,
                    illust_id=illust_id,
                    title=str(title or ""),
                    author=author,
                    illust=illust,
                    quality=actual_q,
                    file_size=file_size,
                )
                if (
                    not preview_nonce
                    and idx == len(ordered)
                    and request_state.source == "pixiv"
                ):
                    await self.save_page_cursor(event, source_key, request_state)
                background_ready = True
                logger.info(
                    f"{LOG_PREFIX} 签到背景选择完成: mode=pixiv_daily "
                    f"source={source_key.partition(':')[0] or 'unknown'} "
                    f"selection={'tagged' if selected_tag else 'untagged'} "
                    f"illust_id={illust_id} quality={actual_q} file_size={file_size}"
                )
                return background
            except asyncio.TimeoutError:
                logger.debug(
                    f"{LOG_PREFIX} 签到背景候选跳过: reason=timeout "
                    f"illust_id={illust_id}"
                )
            except Exception as e:
                logger.debug(
                    f"{LOG_PREFIX} 签到背景候选跳过: reason=download_error "
                    f"illust_id={illust_id} "
                    f"error_type={type(e).__name__}"
                )
            finally:
                if not background_ready:
                    cleanup(path)
                    if claimed:
                        await self.release_background_usage(
                            event, illust_id, owner=claim_owner
                        )
        if not preview_nonce and len(ordered) <= 8 and request_state.source == "pixiv":
            await self.save_page_cursor(event, source_key, request_state)
        logger.info(
            f"{LOG_PREFIX} 签到背景本阶段未取得可下载作品: "
            f"selection={'tagged' if selected_tag else 'untagged'} candidate_count={min(len(ordered), 8)}"
        )
        return None

    async def save_page_cursor(self, event, source_key, state) -> None:
        image_index = resolve_dep(self.host, "image_index")
        if image_index is not None:
            try:
                await image_index.save_page_cursor(
                    event_scope(event),
                    source_key,
                    state.next_params,
                    feature="checkin",
                )
            except Exception as exc:
                logger.warning(
                    f"{LOG_PREFIX} 签到背景续页位置保存失败: error_type={type(exc).__name__}"
                )

    def background_tag_candidates(self, tag_config: object) -> list[str]:
        tags = split_config_tags(tag_config)
        if not tags:
            return [""]
        candidates = list(tags)
        random.shuffle(candidates)
        return candidates + [""]

    async def claim_background_usage(
        self, event: AstrMessageEvent, illust_id: str, *, owner: str = ""
    ) -> bool:
        image_index = resolve_dep(self.host, "image_index")
        if image_index is None or not illust_id:
            return True
        claim_owner = owner or uuid.uuid4().hex
        key = self._claim_key(event, illust_id)

        async def discard_claim(claimed: bool) -> None:
            if claimed:
                await image_index.release_usage(
                    scope=key[0],
                    illust_id=illust_id,
                    feature="checkin_pending",
                    owner=claim_owner,
                )

        try:
            claimed = await finish_on_cancel(
                image_index.claim_usage(
                    scope=key[0],
                    illust_id=illust_id,
                    feature="checkin_pending",
                    user_id=str(event.get_sender_id() or ""),
                    owner=claim_owner,
                ),
                discard=discard_claim,
            )
            logger.debug(
                f"{LOG_PREFIX} 签到背景占用结果: "
                f"result={'claimed' if claimed else 'duplicate'} "
                f"illust_id={illust_id}"
            )
            return claimed
        except Exception as exc:
            logger.debug(
                f"{LOG_PREFIX} 签到背景占用失败，拒绝使用候选: "
                f"reason=index_error error_type={type(exc).__name__}"
            )
            return False

    async def release_background_usage(
        self, event: AstrMessageEvent, illust_id: str, *, owner: str = ""
    ) -> None:
        image_index = resolve_dep(self.host, "image_index")
        if image_index is None or not illust_id:
            return
        key = self._claim_key(event, illust_id)
        if not owner:
            # Never pass empty owner to SQLite release_usage (it acts as a wildcard).
            logger.debug(
                f"{LOG_PREFIX} 签到背景占用释放跳过: "
                f"reason=no_owned_claim illust_id={illust_id}"
            )
            return
        try:
            await finish_on_cancel(
                image_index.release_usage(
                    scope=key[0],
                    illust_id=illust_id,
                    feature="checkin_pending",
                    owner=owner,
                )
            )
            logger.debug(
                f"{LOG_PREFIX} 签到背景占用已释放: "
                f"illust_id={illust_id}"
            )
        except Exception as exc:
            logger.debug(
                f"{LOG_PREFIX} 签到背景占用释放未完成: "
                f"reason=index_error error_type={type(exc).__name__}"
            )

    async def release_background_claim(
        self,
        event: AstrMessageEvent,
        background: CardBackground | None,
        *,
        owner: str = "",
    ) -> None:
        if not _is_online_background(background):
            return
        assert background is not None
        await self.release_background_usage(
            event, background.illust_id, owner=owner
        )

    async def prepare_calendar_background(
        self,
        event: AstrMessageEvent,
        *,
        user_id: str,
        background_quality: str = "medium",
        policy=None,
    ) -> CardBackground | None:
        """为日历取一张 16:9 邻域横图氛围背景；不占去重池，失败按无图兜底。

        ``background_quality`` 跟随签到卡画质档位（省流量=medium、清晰/极致=large）；
        两源在下载器内已归一化到同一质量枚举，无需按来源区分。
        """
        if policy is None:
            policy = await read_safety_policy(self.host, event)
        try:
            illusts, _raw_count, source_key = (
                await self._search_service_instance().fetch_source_candidates(
                    event,
                    "",
                    count=20,
                    aspect_ratio=_CALENDAR_BG_ASPECT_PARAM,
                    use_page_cursor=False,
                    policy=policy,
                )
            )
        except Exception as exc:
            logger.warning(
                f"{LOG_PREFIX} 日历背景请求失败，使用无图兜底: "
                f"error_type={type(exc).__name__}"
            )
            return CardBackground(mode="fallback", source="fallback")
        try:
            ordered, _ = await self.background_candidates(
                illusts,
                policy,
                await self.background_used_ids(event),
                ratio=_CALENDAR_BG_RATIO,
                tolerance=_CALENDAR_BG_RATIO_TOLERANCE,
                allow_reuse=True,
            )
        except RuntimeError as exc:
            logger.warning(
                f"{LOG_PREFIX} 日历背景安全检查不可用，使用无图兜底: "
                f"error_type={type(exc).__name__}"
            )
            return CardBackground(mode="fallback", source="fallback")
        timeout_sec = self.render_options().request_timeout
        downloader = resolve_dep(self.host, "downloader")
        for illust in ordered[:8]:
            illust_id = str(illust.get("id") or "")
            if not await self.background_allowed(illust, illust_id, policy):
                continue
            try:
                path, actual_q, file_size = await downloader.download_for_send(
                    illust,
                    background_quality,
                    timeout=timeout_sec,
                    size_limit_bytes=0,
                    log_context=f"[日历背景] 作品 {illust_id}",
                )
            except Exception as exc:
                logger.debug(
                    f"{LOG_PREFIX} 日历背景候选跳过: reason=download_error "
                    f"illust_id={illust_id} error_type={type(exc).__name__}"
                )
                continue
            return CardBackground(
                image_path=path,
                mode="pixiv_daily",
                source=source_key,
                illust_id=illust_id,
                title=str(illust.get("title") or ""),
                author=str((illust.get("user") or {}).get("name") or ""),
                illust=illust,
                quality=actual_q,
                file_size=file_size,
            )
        logger.info(
            f"{LOG_PREFIX} 日历背景无可用横图，使用无图兜底: "
            f"reason=no_landscape_candidate"
        )
        return CardBackground(mode="fallback", source="fallback")

    async def background_used_ids(self, event: AstrMessageEvent) -> set[str]:
        image_index = resolve_dep(self.host, "image_index")
        if image_index is None:
            return set()
        try:
            return await image_index.get_used_illust_ids(
                event_scope(event), feature="checkin"
            )
        except Exception as exc:
            logger.warning(
                f"{LOG_PREFIX} 签到背景读取去重索引失败: "
                f"error_type={type(exc).__name__}"
            )
            return set()
