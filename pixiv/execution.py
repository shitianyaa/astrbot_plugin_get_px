"""一次取图请求的选图、下载、发送与结算状态。"""

from __future__ import annotations

import asyncio
import time
import secrets
from dataclasses import dataclass, field, replace
from typing import Protocol

from astrbot.api import logger
from astrbot.api.all import Image, Plain
from astrbot.api.message_components import Node, Nodes

from .query import AIOCQHTTP_PLATFORM, MAX_IMAGE_COUNT
from .delivery import (
    DeliveryNotSubmitted,
    DeliveryStatus,
    log_delivery_error,
    send_once,
)
from .downloader import cleanup
from .safety import (
    blocked_query_term,
    event_scope,
    filter_blacklisted_illusts,
    filter_manga,
    get_service,
    read_search_options,
    resolve_content_safety_policy,
)
from .recent import summarize_sent_artwork
from .query import ImageSelection
from .client import SourceRequest

class WalletProfileProtocol(Protocol):
    coins: int


class WalletSpendResultProtocol(Protocol):
    success: bool
    message: str
    profile: WalletProfileProtocol


class WalletProtocol(Protocol):
    async def find_profile(self, user_id: str) -> WalletProfileProtocol | None: ...

    async def get_profile(self, user_id: str) -> WalletProfileProtocol: ...

    async def spend_coins(
        self, *, user_id: str, cost: int
    ) -> WalletSpendResultProtocol: ...


@dataclass
class SearchResult:
    """取图执行事实，供命令和工具共用；模型反馈由 tools/ 投影。"""

    requested_count: int
    max_count: int = 0
    count_limits: list[str] = field(default_factory=list)
    count: int = 0
    downloaded_count: int = 0
    delivery: dict[str, int] = field(default_factory=dict)
    settlement: str = "not_required"
    message: str = ""
    notice: str = ""
    interrupted: bool = False
    submission_started: bool = False
    running: bool = True
    targets: list[dict] = field(default_factory=list)
    artworks: list[dict] = field(default_factory=list)

    def record_delivery(self, status: DeliveryStatus, count: int) -> None:
        self.delivery[status.value] = self.delivery.get(status.value, 0) + count


LOG_PREFIX = "[GetPx]"
DEFAULT_IMAGE_SIZE_LIMIT_MB = 10.0
SEARCH_BATCH_SIZE = 20
SEARCH_BATCH_ATTEMPTS = 3
SEARCH_DOWNLOAD_ATTEMPTS = 20


def _search_quality_label(value: object) -> str:
    return {
        "original": "原图",
        "large": "大图",
        "medium": "中图",
        "square_medium": "方形缩略图",
    }.get(str(value or ""), str(value or ""))


def _search_source_label(value: object) -> str:
    source = str(value or "")
    if source.startswith("lolicon"):
        return "Lolicon"
    if source.startswith("pixiv"):
        return "Pixiv"
    return source


@dataclass(frozen=True)
class ImageCharge:
    """请求开始时确定的有效单价和钱包，贯穿并发保护、预检和结算。"""

    unit_cost: int
    wallet: WalletProtocol | None

    @property
    def charging(self) -> bool:
        return self.unit_cost > 0 and self.wallet is not None


class SearchExecution:
    """状态仅属于本次请求，命令与模型工具共用同一执行链。"""

    def __init__(
        self,
        plugin,
        event,
        tag,
        count_str,
        *,
        charge: ImageCharge,
        tool=False,
        result=None,
        selection_deadline=None,
        send_mode="auto",
        selection=None,
        candidate_stream=None,
        rate_limit_checked=False,
    ):
        self.plugin = plugin
        self.event = event
        self.sender_id = str(event.get_sender_id() or "")
        self.charge = charge
        self.tag = tag
        self.count_str = count_str
        self.tool = tool
        self.result = result
        self.selection_deadline = selection_deadline
        self.send_mode = send_mode
        self.selection = selection
        self.candidate_stream = candidate_stream
        self.rate_limit_checked = rate_limit_checked
        self.source_request = SourceRequest()
        self.claim_owner = secrets.token_hex(16)

    async def run(self) -> SearchResult:
        if not await self._prepare() or not await self._load_candidates():
            return self.result
        try:
            if not await self._download_images():
                return self.result
            if not self.downloaded:
                if self.download_attempts:
                    self.result.message = "本次尝试的图片均下载失败或未通过文件校验。"
                elif not self.upstream_candidates_seen:
                    self.result.message = "图片源没有返回候选，本次未进入下载和发送。"
                else:
                    self.result.message = self.failure_message
                return self.result
            if self.tool and len(self.downloaded) < self.count:
                self.result.message = f"本次只找到 {len(self.downloaded)} 张可用图片（原需 {self.count} 张），其余已跳过；未放宽筛选条件。"
            await self._send_images()
        except asyncio.CancelledError:
            self.result.interrupted = True
            raise
        finally:
            await self._finish()
        return self.result

    def _image_index(self):
        return get_service(self.plugin, "image_index")

    def _downloader(self):
        return get_service(self.plugin, "downloader")

    def _recent_artworks(self):
        return get_service(self.plugin, "recent_artworks")

    def _check_rate_limit(self, user_id: str) -> int:
        checker = getattr(self.plugin, "check_rate_limit", None) or getattr(
            self.plugin, "_check_rate_limit", None
        )
        return checker(user_id) if callable(checker) else 0

    async def _balance_error(self, user_id: str, count: int) -> str:
        checker = getattr(self.plugin, "p_balance_error", None) or getattr(
            self.plugin, "_p_balance_error", None
        )
        if callable(checker):
            return await checker(user_id, count, charge=self.charge)
        cost = self.charge.unit_cost
        if not user_id or cost <= 0 or count <= 0 or self.charge.wallet is None:
            return ""
        try:
            profile = await self.charge.wallet.get_profile(user_id)
        except Exception as exc:
            logger.warning(
                f"{LOG_PREFIX} /p 金币预检失败，本次免检放行: "
                f"error_type={type(exc).__name__}"
            )
            return ""
        total = cost * count
        if profile.coins < total:
            return f"金币不足，需要 {total}，当前只有 {profile.coins}。"
        return ""

    def _delivery_host(self):
        getter = getattr(self.plugin, "delivery_host", None)
        return getter() if callable(getter) else self.plugin

    async def _prepare(self):
        """校验数量、余额和安全策略，准备本次下载配置。"""
        self.selection = (
            self.selection
            if self.tool and self.selection is not None
            else ImageSelection()
        )
        self.result = self.result if self.result is not None else SearchResult(1)
        opts = read_search_options(self.plugin)
        self.max_count = opts.max_count
        self.result.max_count = self.max_count
        self.forward_threshold = opts.forward_threshold
        if self.tool and self.send_mode == "single":
            self.forward_threshold = MAX_IMAGE_COUNT
        elif self.tool and self.send_mode == "forward":
            self.forward_threshold = 0
        wait = (
            0
            if self.rate_limit_checked
            else self._check_rate_limit(self.event.get_sender_id())
        )
        if wait > 0:
            logger.debug(
                f"{LOG_PREFIX} 搜索请求触发频率限制: retry_after_seconds={wait}"
            )
            self.result.message = (
                f"请求触发频率限制，还需等待 {wait} 秒，本次未开始取图。"
                if self.tool
                else f"⏳ 请求太频繁，请 {wait} 秒后再试"
            )
            return False
        try:
            requested_count = max(1, int(self.count_str)) if self.count_str else 1
        except (TypeError, ValueError):
            requested_count = 1
        self.count = min(requested_count, self.max_count)
        self.result.requested_count = requested_count
        self.result.count = self.count
        if self.tool and self.count < requested_count:
            self.result.count_limits.append("max_count")
            self.result.notice = (
                f"本次请求 {requested_count} 张，插件单次上限为 {self.max_count} 张。"
            )
        if self.tool and (
            not self.sender_id or (self.charge.unit_cost > 0 and self.charge.wallet is None)
        ):
            self.result.message = "发图服务暂不可用，本次未执行。"
            return False
        if self.charge.charging:
            if self.tool:
                try:
                    profile = await self.charge.wallet.find_profile(self.sender_id)
                    affordable = (
                        profile.coins if profile is not None else 0
                    ) // self.charge.unit_cost
                except Exception as exc:
                    logger.warning(
                        f"{LOG_PREFIX} Tool 余额读取失败，请求已拒绝: error_type={type(exc).__name__}"
                    )
                    self.result.message = "暂时无法确认可用余额，这次先不取图。"
                    return False
                if affordable <= 0:
                    self.result.message = "现在的金币不够取图，签到后再来吧。"
                    return False
                if affordable < self.count:
                    self.count = affordable
                    self.result.count = self.count
                    self.result.count_limits.append("balance")
                    self.result.notice += (
                        f"现在的金币只够取 {self.count} 张，这次先取这些。"
                    )
            else:
                balance_error = await self._balance_error(self.sender_id, self.count)
                if balance_error:
                    self.result.message = balance_error
                    return False
        try:
            self.policy = await resolve_content_safety_policy(self.plugin, self.event)
            if self.tag and blocked_query_term(self.tag, self.policy):
                self.result.message = "🚫 搜索词不符合内容安全要求"
                return False
        except RuntimeError:
            self.result.message = "🚫 内容安全服务暂不可用，本次请求已拒绝"
            return False
        self.timeout_sec = opts.request_timeout
        self.quality = opts.image_quality
        size_limit_mb = opts.auto_downgrade_original_mb
        self.size_limit_bytes = self.selection.size_limit_bytes(
            int(size_limit_mb * 1024 * 1024)
        )
        self.filter_manga = opts.filter_manga
        return True

    async def _load_candidates(self):
        """取得首批候选并初始化本次占用、文件和预算状态。"""
        if self.candidate_stream is not None:
            self.candidate_stream.policy = self.policy
            if self.candidate_stream.query.mode == "artwork":
                omitted = self.candidate_stream.query.targets[self.count :]
                self.candidate_stream.query = replace(
                    self.candidate_stream.query,
                    targets=self.candidate_stream.query.targets[: self.count],
                )
                self.result.targets = self.candidate_stream.target_results
                self.result.targets.extend(
                    (target.summary("count_limited") for target in omitted)
                )
        fetch = self._fetch_batch()
        if self.selection_deadline is None:
            self.illusts, self.raw_count, self.source_key = await fetch
        else:
            try:
                self.illusts, self.raw_count, self.source_key = await asyncio.wait_for(
                    fetch, timeout=max(0, self.selection_deadline - time.monotonic())
                )
            except asyncio.TimeoutError:
                self.result.message = "本次取图等待时间已用尽，未开始发送。"
                return False
        continuation = (
            self.candidate_stream.continuation
            if self.candidate_stream is not None else self.source_request.next_params
        )
        logger.info(
            f"{LOG_PREFIX}"
            f" 搜索候选获取完成: tag_configured={('yes' if self.tag else 'no')}"
            f" source={_search_source_label(self.source_key)}"
            f" requested_count={self.result.requested_count}"
            f" effective_count={self.count}"
            f" max_count={self.max_count}"
            f" quality={_search_quality_label(self.quality)}"
            f" candidate_count={self.raw_count}"
            f" pixiv_next_page={'yes' if continuation is not None else 'no'}"
        )
        try:
            self.illusts = await self._filter_batch(self.illusts)
        except RuntimeError:
            self.result.message = "🚫 内容安全服务暂不可用，本次请求已拒绝"
            return False
        self.pending_illust_ids: set[str] = set()
        self.sent_illust_ids: set[str] = set()
        self.unknown_illust_ids: set[str] = set()
        self.retained_paths: set[str] = set()
        self.file_transport = (
            self.event.get_platform_name() == AIOCQHTTP_PLATFORM
            and getattr(self.event, "bot", None) is not None
        )
        self.downloaded: list[tuple[dict, str, str, int]] = []
        self.temp_paths: list[str] = []
        self.explicit_artwork = (
            self.candidate_stream is not None
            and self.candidate_stream.query.mode == "artwork"
        )
        self.attempted_ids: set[str] = set()
        self.batch_attempts = 1 + int(self.source_request.retried_first_page)
        self.download_attempts = 0
        self.upstream_candidates_seen = self.raw_count
        self.transient_offset = self.raw_count
        self.queue: list[dict] = []
        self.deadline = time.monotonic() + self.timeout_sec * max(3, self.count)
        if self.selection_deadline is not None:
            self.deadline = min(self.deadline, self.selection_deadline)
        self.failure_message = (
            "本次未找到符合筛选条件的可用图片，未放宽条件。"
            if self.selection.active
            else "本次没有可发送的图片；候选可能为空、被过滤、处于去重窗口或在途占用中。"
        )
        if self.tool and (not self.selection.active):
            self.failure_message = "本次未获取到可发送的图片。"
        return True

    async def _filter_batch(self, items: list[dict]) -> list[dict]:
        if self.candidate_stream is not None:
            # 显式 Pixiv 查询已在 next_batch 按目标页和安全策略过滤。
            return items
        if self.filter_manga:
            items = filter_manga(items)
        items = filter_blacklisted_illusts(items, self.policy)
        return [
            item for item in items
            if self.selection.matches_dimensions(item.get("width"), item.get("height"))
        ]

    async def _fetch_batch(self, offset: int = 0):
        """获取下一批候选，沿用当前入口的来源与游标。"""
        if self.candidate_stream is None:
            fetcher = getattr(self.plugin, "fetch_source_candidates", None) or getattr(
                self.plugin, "_fetch_source_candidates"
            )
            return await fetcher(
                self.event, self.tag, count=SEARCH_BATCH_SIZE, policy=self.policy,
                request_state=self.source_request, offset=offset,
            )
        before = self.candidate_stream.raw_count
        items = await self.candidate_stream.next_batch()
        return (
            items,
            self.candidate_stream.raw_count - before,
            "pixiv",
        )

    async def _download_images(self):
        """有界补取和下载；每张失败时及时释放临时占用。"""
        while (
            len(self.downloaded) < self.count
            and self.download_attempts < SEARCH_DOWNLOAD_ATTEMPTS
        ):
            if time.monotonic() >= self.deadline:
                logger.info(
                    f"{LOG_PREFIX} 发图取图总时间预算耗尽: downloaded_count={len(self.downloaded)}"
                )
                break
            if not self.queue:
                remaining = [
                    item
                    for item in self.illusts
                    if str(item.get("id") or "") not in self.attempted_ids
                ]
                if remaining:
                    self.queue = await self._pick_candidates(
                        remaining,
                        min(self.count - len(self.downloaded), len(remaining)),
                    )
                if not self.queue:
                    await self._save_next_page()
                    if self.batch_attempts >= SEARCH_BATCH_ATTEMPTS or (
                        self.candidate_stream is not None
                        and self.candidate_stream.exhausted
                    ) or (self.candidate_stream is None and self.source_request.exhausted):
                        break
                    try:
                        fetch = self._fetch_batch(
                            offset=self.transient_offset if self._image_index() is None else 0
                        )
                        (
                            self.illusts,
                            self.raw_count,
                            self.source_key,
                        ) = await asyncio.wait_for(
                            fetch, timeout=max(0, self.deadline - time.monotonic())
                        )
                        self.upstream_candidates_seen += self.raw_count
                        self.illusts = await self._filter_batch(self.illusts)
                    except Exception as exc:
                        logger.warning(
                            f"{LOG_PREFIX} 发图候选补取失败: error_type={type(exc).__name__}"
                        )
                        break
                    self.batch_attempts += 1
                    self.transient_offset += self.raw_count
                    continue
            illust = self.queue.pop(0)
            illust_id = illust.get("id", "?")
            item_id = str(illust.get("id") or "")
            if item_id in self.attempted_ids:
                continue
            self.attempted_ids.add(item_id)
            self.download_attempts += 1
            idx = self.download_attempts
            download_ready = False
            path = ""
            try:
                path, actual_q, file_size = await asyncio.wait_for(
                    self._downloader().download_for_send(
                        illust,
                        self.quality,
                        timeout=self.timeout_sec,
                        size_limit_bytes=self.size_limit_bytes,
                        log_context=f"[候选 {idx}/{SEARCH_DOWNLOAD_ATTEMPTS}] 作品 {illust_id}",
                        allow_quality_fallback=False,
                    ),
                    timeout=max(0, self.deadline - time.monotonic()),
                )
                self.temp_paths.append(path)
                if not self.selection.matches_file(path):
                    self._target_status(item_id, "filtered")
                    logger.debug(
                        f"{LOG_PREFIX} 下载候选跳过: illust_id={illust_id} download_attempt={idx}/{SEARCH_DOWNLOAD_ATTEMPTS} reason=dimensions"
                    )
                    continue
                logger.debug(
                    f"{LOG_PREFIX} [候选 {idx}/{SEARCH_DOWNLOAD_ATTEMPTS}] 作品 {illust_id} 下载完成（大小={file_size / 1024:.2f}KB，画质={_search_quality_label(actual_q)}）"
                )
                self.downloaded.append((illust, path, actual_q, file_size))
                self.result.downloaded_count = len(self.downloaded)
                download_ready = True
            except asyncio.TimeoutError:
                self._target_status(item_id, "download_failed")
                logger.debug(
                    f"{LOG_PREFIX} 下载候选跳过: illust_id={illust_id} candidate={idx}/{SEARCH_DOWNLOAD_ATTEMPTS} reason=timeout timeout_seconds={self.timeout_sec}"
                )
            except Exception as e:
                self._target_status(item_id, "download_failed")
                logger.debug(
                    f"{LOG_PREFIX}"
                    f" 下载候选跳过: illust_id={illust_id}"
                    f" candidate={idx}"
                    f"/{SEARCH_DOWNLOAD_ATTEMPTS}"
                    f" reason=download_error error_type={type(e).__name__}"
                )
            finally:
                if not download_ready:
                    cleanup(path)
                item_id = str(illust.get("id") or "")
                image_index = self._image_index()
                if (
                    not download_ready
                    and image_index is not None
                    and (item_id in self.pending_illust_ids)
                ):
                    try:
                        await image_index.release_usage(
                            scope=event_scope(self.event),
                            illust_id=item_id,
                            feature="normal_pending",
                            owner=self.claim_owner,
                        )
                        self.pending_illust_ids.discard(item_id)
                    except Exception as exc:
                        log_delivery_error(
                            exc,
                            context=f"illust_id={item_id}",
                            phase="release_usage",
                            delivery_status="not_submitted",
                        )
        if not self.queue and all(str(item.get("id") or "") in self.attempted_ids for item in self.illusts):
            await self._save_next_page()
        return True

    async def _save_next_page(self):
        image_index = self._image_index()
        if (
            image_index is not None and self.candidate_stream is None
            and self.source_request.source == "pixiv"
        ):
            try:
                await image_index.save_page_cursor(
                    event_scope(self.event), self.source_key,
                    self.source_request.next_params,
                )
            except Exception as exc:
                logger.warning(f"{LOG_PREFIX} 保存图片源续页位置失败: error_type={type(exc).__name__}")

    async def _pick_candidates(self, items, amount):
        """等待去重占用结果，再记录本次待清理状态。"""
        image_index = self._image_index()
        extra = (
            {
                "ordered": True,
                "allow_repeat": self.explicit_artwork,
            }
            if self.candidate_stream is not None
            else {}
        )
        if image_index is not None:
            extra["owner"] = self.claim_owner
        picker = getattr(self.plugin, "pick_illusts", None) or getattr(
            self.plugin, "_pick_illusts"
        )
        # 占用可能在线程内落库；取消后仍等待结果，再交给统一清理。
        pick_task = asyncio.create_task(
            picker(
                self.event,
                items,
                amount,
                **extra,
            )
        )
        cancelled = False
        while True:
            try:
                picked = await asyncio.shield(pick_task)
                break
            except asyncio.CancelledError:
                cancelled = True
                if pick_task.cancelled():
                    raise
        for item in picked:
            item_id = str(item.get("id") or "")
            if image_index is not None and item_id:
                self.pending_illust_ids.add(item_id)
        if cancelled:
            raise asyncio.CancelledError
        return picked

    def _target_status(self, item_id, status):
        for target in self.result.targets:
            key = (
                target["id"]
                if target["page"] == 1
                else f"{target['id']}:{target['page'] - 1}"
            )
            if key == item_id:
                target["status"] = status

    async def _send_images(self):
        """按本次发送方式提交已下载图片。"""
        forward_fn = getattr(self.plugin, "should_use_forward", None) or getattr(
            self.plugin, "_should_use_forward", None
        )
        if callable(forward_fn):
            use_forward = forward_fn(
                downloaded_count=len(self.downloaded),
                threshold=self.forward_threshold,
                platform_name=self.event.get_platform_name(),
            )
        else:
            use_forward = (
                self.event.get_platform_name() == AIOCQHTTP_PLATFORM
                and len(self.downloaded) > self.forward_threshold
            )
        if use_forward:
            raw_self_id = self.event.get_self_id()
            self_id = "0" if raw_self_id is None else str(raw_self_id)
            nodes = Nodes([])
            for illust, path, _actual_q, _file_size in self.downloaded:
                title = illust.get("title", "无标题")
                illust_id = illust.get("id", "?")
                content = [
                    Plain(f"🎨 {title} (ID: {illust_id})"),
                    Image.fromFileSystem(path),
                ]
                nodes.nodes.append(Node(uin=self_id, name="Pixiv", content=content))
            failed_count = self.count - len(self.downloaded)
            if failed_count > 0:
                nodes.nodes.append(
                    Node(
                        uin=self_id,
                        name="Pixiv",
                        content=[
                            Plain(
                                f"⚠️ 少 {failed_count} 张符合画质和筛选条件的可用图片，已跳过"
                            )
                        ],
                    )
                )
            await self._deliver_images(
                [nodes], self.downloaded, context="send_mode=forward"
            )
        else:
            for illust, path, actual_q, file_size in self.downloaded:
                illust_id = illust.get("id", "?")
                content = [
                    Plain(f"🎨 {illust.get('title', '无标题')} (ID: {illust_id})"),
                    Image.fromFileSystem(path),
                ]
                await self._deliver_images(
                    content,
                    [(illust, path, actual_q, file_size)],
                    context=f"send_mode=single illust_id={illust_id}",
                )

    async def _deliver_images(self, content, images, *, context: str):
        """按实际提交阶段维护计费、去重占用和文件读取窗口。"""
        ids = {str(illust["id"]) for illust, *_ in images if illust.get("id")}
        delivery_meta: dict = {}
        try:
            self.result.submission_started = True
            status = await send_once(
                self.event,
                content,
                context=context,
                plugin=self._delivery_host(),
                delivery_meta=delivery_meta,
            )
        except DeliveryNotSubmitted:
            self.result.submission_started = any(
                n for state, n in self.result.delivery.items() if state != "failed"
            )
            raise
        except asyncio.CancelledError:
            # 提交期间取消也可能已送达，保留占用与协议端读取窗口。
            self._retain_unknown(ids, images)
            self.result.record_delivery(DeliveryStatus.UNKNOWN, len(images))
            raise
        except Exception as exc:
            self._retain_unknown(ids, images)
            self.result.record_delivery(DeliveryStatus.UNKNOWN, len(images))
            log_delivery_error(
                exc, context=context, phase="submit", delivery_status="unknown"
            )
            raise
        self.result.record_delivery(status, len(images))
        self.result.submission_started = any(
            n for state, n in self.result.delivery.items() if state != "failed"
        )
        for item_id in ids:
            self._target_status(item_id, status.value)
        if status is not DeliveryStatus.FAILED:
            start_idx = len(self.result.artworks) + 1
            batch_summaries = [
                summarize_sent_artwork(illust, index=start_idx + offset)
                for offset, (illust, *_rest) in enumerate(images)
            ]
            self.result.artworks.extend(batch_summaries)
            recent = self._recent_artworks()
            if recent is not None and batch_summaries:
                session = str(getattr(self.event, "unified_msg_origin", "") or "").strip()
                mid = delivery_meta.get("message_id")
                recent.record(
                    session,
                    batch_summaries,
                    message_ids=(mid,) if mid else (),
                    safety_identity=(
                        self.policy.cache_identity()
                        if getattr(self, "policy", None) is not None
                        else None
                    ),
                )
        if status is DeliveryStatus.UNKNOWN:
            self._retain_unknown(ids, images)
        if status in (
            DeliveryStatus.CONFIRMED,
            DeliveryStatus.ACCEPTED,
            DeliveryStatus.TIMED_OUT,
        ):
            keep_pending = status in (DeliveryStatus.ACCEPTED, DeliveryStatus.TIMED_OUT)
            if keep_pending:
                self.unknown_illust_ids.update(ids)
            if (
                status in (DeliveryStatus.ACCEPTED, DeliveryStatus.TIMED_OUT)
                and self.file_transport
            ):
                self.retained_paths.update((path for _, path, *_ in images))
            self.sent_illust_ids.update(ids)
            recorder = getattr(self.plugin, "record_image_usage", None) or getattr(
                self.plugin, "_record_image_usage"
            )
            for illust, *_ in images:
                await recorder(
                    self.event,
                    illust,
                    feature="normal",
                    user_id=self.sender_id,
                    keep_pending=keep_pending,
                    owner=self.claim_owner,
                )

    def _retain_unknown(self, ids, images):
        self.unknown_illust_ids.update(ids)
        for item_id in ids:
            self._target_status(item_id, "unknown")
        if self.file_transport:
            self.retained_paths.update((path for _, path, *_ in images))

    async def _finish(self):
        """等待结算清理完成，重复取消也不跳过收尾。"""
        # 结算与文件清理必须完成；重复取消不应跳过收尾。
        cleanup_task = asyncio.create_task(self._settle_and_cleanup())
        cancelled = False
        while True:
            try:
                await asyncio.shield(cleanup_task)
                break
            except asyncio.CancelledError:
                self.result.interrupted = True
                cancelled = True
                if cleanup_task.cancelled():
                    raise
        if cancelled:
            raise asyncio.CancelledError
        for target in self.result.targets:
            if target["status"] == "candidate":
                target["status"] = "not_submitted"

    async def _settle_and_cleanup(self):
        """按提交结果结算，保留送达未知的文件和去重占用。"""
        try:
            if self.charge.charging and self.sent_illust_ids:
                total_cost = self.charge.unit_cost * len(self.sent_illust_ids)
                self.result.settlement = "unknown"
                try:
                    result = await self.charge.wallet.spend_coins(
                        user_id=self.sender_id, cost=total_cost
                    )
                    if not result.success:
                        self.result.settlement = "failed"
                        if self.tool:
                            self.result.message = "图片发送已尝试，但金币结算未完成，请联系管理员核对；不要重复取图。"
                        logger.warning(
                            f"{LOG_PREFIX} /p 金币结算未完成: sent_count={len(self.sent_illust_ids)} cost={total_cost} result_message={result.message}"
                        )
                        try:
                            if not self.tool:
                                await self.event.send(
                                    self.event.plain_result(
                                        f"⚠️ 金币结算未完成：{result.message}"
                                    )
                                )
                        except Exception as exc:
                            logger.warning(
                                f"{LOG_PREFIX} 发送金币结算警告失败: error_type={type(exc).__name__}"
                            )
                    else:
                        self.result.settlement = "completed"
                        after = result.profile.coins // self.charge.unit_cost
                        before = (result.profile.coins + total_cost) // self.charge.unit_cost
                        if (
                            self.tool
                            and (not self.result.notice)
                            and (before > 2)
                            and (after <= 2)
                        ):
                            self.result.notice = (
                                "剩下的金币快不够取图了，记得签到补充一下。"
                            )
                        logger.info(
                            f"{LOG_PREFIX} /p 金币结算: sent_count={len(self.sent_illust_ids)} cost={total_cost}"
                        )
                        try:
                            if not self.tool:
                                await self.event.send(
                                    self.event.plain_result(
                                        f"💰 本次发图消耗 {total_cost} 金币（{len(self.sent_illust_ids)} 张），余额 {result.profile.coins}。"
                                    )
                                )
                        except Exception as exc:
                            logger.warning(
                                f"{LOG_PREFIX} 发送金币结算提醒失败: error_type={type(exc).__name__}"
                            )
                except Exception as exc:
                    if self.tool:
                        self.result.message = (
                            "金币结算状态暂时无法确认，请联系管理员核对；不要重复取图。"
                        )
                    logger.warning(
                        f"{LOG_PREFIX} /p 金币结算调用异常，扣费状态待核对: error_type={type(exc).__name__}"
                    )
        finally:
            downloader = self._downloader()
            for p in self.temp_paths:
                if p in self.retained_paths:
                    downloader.defer_cleanup(p)
                else:
                    cleanup(p)
            image_index = self._image_index()
            if self.pending_illust_ids and image_index is not None:
                releasable = self.pending_illust_ids - self.unknown_illust_ids
                if not self.explicit_artwork:
                    releasable -= self.sent_illust_ids
                for illust_id in releasable:
                    try:
                        await image_index.release_usage(
                            scope=event_scope(self.event),
                            illust_id=illust_id,
                            feature="normal_pending",
                            owner=self.claim_owner,
                        )
                    except Exception as exc:
                        log_delivery_error(
                            exc,
                            context=f"illust_id={illust_id}",
                            phase="release_usage",
                            delivery_status="not_confirmed",
                        )
