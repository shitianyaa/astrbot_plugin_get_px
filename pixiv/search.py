from __future__ import annotations

import asyncio
import time
from typing import Callable

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent
from astrbot.core.star.filter.command import GreedyStr

from .billing import CoinBillingService, ImageCharge, WalletProtocol
from .catalog import CandidateStream, source_order
from .client import SourceRequest
from .delivery import log_delivery_error
from .execution import SearchExecution, SearchResult
from .safety import (
    PixivSafetyEvaluator,
    RuntimeOptionsSnapshot,
    SearchOptionsSnapshot,
    ContentSafetyPolicy,
    STRICT_CONTENT_SAFETY_POLICY,
    event_scope,
    get_service,
    read_runtime_options,
    read_search_options,
    resolve_content_safety_policy,
)
from .query import AIOCQHTTP_PLATFORM, ArtworkQuery, ImageSelection, QueryError


LOG_PREFIX = "[GetPx]"


def should_use_forward(
    *, downloaded_count: int, threshold: int, platform_name: str
) -> bool:
    return platform_name == AIOCQHTTP_PLATFORM and downloaded_count > threshold


def source_key(tag: str, source: str) -> str:
    prefix = "search" if tag.strip() else "random"
    return (
        f"{source}:{prefix}:{tag.strip().casefold()}"
        if tag.strip()
        else f"{source}:random"
    )


class _StandaloneDeliveryHost:
    """为独立运行的 PixivSearchService 提供 send_once 所需的最小只读视图。"""

    def __init__(self, service: PixivSearchService) -> None:
        self._service = service

    @property
    def _onebot_diagnostics(self):
        return self._service.diagnostics

    def _cfg_bool(self, key: str, default: bool) -> bool:
        if key == "onebot_use_framework_send":
            return bool(self._service.runtime_options().onebot_use_framework_send)
        return default


class PixivSearchService:
    """显式组合的取图、选源、去重占用与结算服务，不依赖 AstrBot Star 插件继承。"""

    def __init__(
        self,
        *,
        plugin: object | None = None,
        client: object | None = None,
        lolicon_client: object | None = None,
        downloader: object | None = None,
        image_index: object | None = None,
        safety_service: object | None = None,
        wallet: WalletProtocol | None = None,
        recent_artworks: object | None = None,
        diagnostics: object | None = None,
        search_options: Callable[[], object] | None = None,
        runtime_options: Callable[[], object] | None = None,
        safety_policy: Callable[[AstrMessageEvent | None], object] | None = None,
        checkin_enabled_for: Callable[[AstrMessageEvent], object] | None = None,
        init_client: Callable[[], None] | None = None,
        check_rate_limit: Callable[[str], int] | None = None,
        billing: CoinBillingService | None = None,
        safety_evaluator: PixivSafetyEvaluator | None = None,
    ) -> None:
        self._plugin = plugin
        self._client = client
        self._lolicon_client = lolicon_client
        self._downloader = downloader
        self._image_index = image_index
        self._safety_service = safety_service
        self._wallet = wallet
        self._recent_artworks = recent_artworks
        self._diagnostics = diagnostics
        self._search_options_reader = search_options
        self._runtime_options_reader = runtime_options
        self._safety_policy_reader = safety_policy
        self._checkin_enabled_reader = checkin_enabled_for
        self._init_client_fn = init_client
        self._check_rate_limit_fn = check_rate_limit
        self.billing = billing if billing is not None else CoinBillingService()
        self._active_searches: dict[asyncio.Task, str | None] = {}
        self._closed = False
        self._last_request: dict[str, float] = {}
        self._delivery_adapter = _StandaloneDeliveryHost(self)
        self.safety_evaluator = (
            safety_evaluator
            if safety_evaluator is not None
            else PixivSafetyEvaluator(
                safety_service_getter=lambda: self.safety_service,
                image_index_getter=lambda: self.image_index,
            )
        )

    @classmethod
    def from_plugin(
        cls,
        plugin: object,
        *,
        billing: CoinBillingService | None = None,
        safety_evaluator: PixivSafetyEvaluator | None = None,
    ) -> PixivSearchService:
        """从插件或鸭子类型宿主构建动态解析协作者的搜索服务。"""
        return cls(
            plugin=plugin,
            search_options=lambda: read_search_options(plugin),
            runtime_options=lambda: read_runtime_options(plugin),
            safety_policy=lambda event=None: resolve_content_safety_policy(plugin, event),
            checkin_enabled_for=lambda event: cls._plugin_checkin_enabled(plugin, event),
            billing=billing,
            safety_evaluator=safety_evaluator,
        )

    @staticmethod
    async def _plugin_checkin_enabled(plugin: object, event: AstrMessageEvent) -> tuple[bool, str]:
        checker = getattr(plugin, "checkin_enabled_for", None) or getattr(
            plugin, "_is_checkin_enabled_for_event", None
        )
        if callable(checker):
            return await checker(event)
        cfg_bool = getattr(plugin, "_cfg_bool", None)
        return (bool(cfg_bool("checkin_enabled", False)) if callable(cfg_bool) else False), ""

    def _resolve_dep(self, name: str, local_value: object) -> object:
        if self._plugin is not None:
            return get_service(self._plugin, name)
        return local_value

    @property
    def client(self):
        return self._resolve_dep("client", self._client)

    @property
    def lolicon_client(self):
        return self._resolve_dep("lolicon_client", self._lolicon_client)

    @property
    def downloader(self):
        return self._resolve_dep("downloader", self._downloader)

    @property
    def image_index(self):
        return self._resolve_dep("image_index", self._image_index)

    @property
    def safety_service(self):
        return self._resolve_dep("safety_service", self._safety_service)

    @property
    def wallet(self) -> WalletProtocol | None:
        return self._resolve_dep("checkin_store", self._wallet)

    @property
    def recent_artworks(self):
        return self._resolve_dep("recent_artworks", self._recent_artworks)

    @property
    def diagnostics(self):
        return self._resolve_dep("_onebot_diagnostics", self._diagnostics)

    def search_options(self):
        if self._search_options_reader is not None:
            return self._search_options_reader()
        return SearchOptionsSnapshot()

    def runtime_options(self):
        if self._runtime_options_reader is not None:
            return self._runtime_options_reader()
        return RuntimeOptionsSnapshot()

    async def safety_policy(
        self, event: AstrMessageEvent | None = None
    ) -> ContentSafetyPolicy:
        if self._safety_policy_reader is not None:
            return await self._safety_policy_reader(event)
        return await self.safety_evaluator.resolve_policy(event)

    def init_client(self) -> None:
        if self._init_client_fn is not None:
            self._init_client_fn()
            return
        if self._plugin is not None:
            initializer = getattr(self._plugin, "_init_client", None)
            if callable(initializer):
                initializer()

    def check_rate_limit(self, user_id: str) -> int:
        if self._check_rate_limit_fn is not None:
            return self._check_rate_limit_fn(user_id)
        if self._plugin is not None:
            checker = getattr(self._plugin, "_check_rate_limit", None)
            if callable(checker):
                return checker(user_id)
        rate_limit = int(self.runtime_options().rate_limit_seconds or 0)
        if rate_limit <= 0:
            return 0
        now = time.monotonic()
        if len(self._last_request) > 1024:
            cutoff = now - max(float(rate_limit) * 2, 60.0)
            self._last_request = {
                key: timestamp
                for key, timestamp in self._last_request.items()
                if timestamp >= cutoff
            }
        last = self._last_request.get(user_id, 0.0)
        elapsed = now - last
        if elapsed < rate_limit:
            return int(rate_limit - elapsed) + 1
        self._last_request[user_id] = now
        return 0

    def delivery_host(self):
        return self._plugin if self._plugin is not None else self._delivery_adapter

    def has_active_paid_user(self, user_id: str) -> bool:
        if user_id in self._active_searches.values():
            return True
        checker = getattr(self.wallet, "has_active_image_hold", None)
        return callable(checker) and bool(checker(user_id))

    async def close(self) -> None:
        self._closed = True
        tasks = tuple(t for t in self._active_searches if t is not asyncio.current_task())
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    @staticmethod
    def should_use_forward(
        *, downloaded_count: int, threshold: int, platform_name: str
    ) -> bool:
        return should_use_forward(
            downloaded_count=downloaded_count,
            threshold=threshold,
            platform_name=platform_name,
        )

    @staticmethod
    def event_scope(event: AstrMessageEvent) -> str:
        return event_scope(event)

    @staticmethod
    def source_key(tag: str, source: str) -> str:
        return source_key(tag, source)

    def p_unit_cost(self) -> int:
        return self.search_options().p_coin_cost

    async def image_charge_for_event(
        self, event: AstrMessageEvent, *, unit_cost: int | None = None
    ) -> ImageCharge:
        """查询时复用配置快照的单价，发图时重新取价。单价为零仍读取签到开关。"""
        if unit_cost is None:
            unit_cost = self.p_unit_cost()
        wallet = self.wallet
        if self._checkin_enabled_reader is not None:
            enabled, _ = await self._checkin_enabled_reader(event)
        else:
            enabled = False
        return ImageCharge(unit_cost, wallet, enabled=bool(enabled))

    def ensure_client_or_error(self, event: AstrMessageEvent) -> bool:
        lolicon = self.lolicon_client
        if lolicon and lolicon.available:
            return True
        client = self.client
        if client and client.api:
            return True
        self.init_client()
        lolicon = self.lolicon_client
        return bool((lolicon and lolicon.available) or self.client)

    async def pick_illusts(
        self,
        event: AstrMessageEvent,
        illusts: list[dict],
        pick_count: int,
        *,
        ordered: bool = False,
        allow_repeat: bool = False,
        owner: str = "",
    ) -> list[dict]:
        return await self.safety_evaluator.pick_illusts(
            event,
            illusts,
            pick_count,
            ordered=ordered,
            allow_repeat=allow_repeat,
            owner=owner,
        )

    async def fetch_source_candidates(
        self,
        event: AstrMessageEvent,
        tag: str,
        *,
        count: int = 20,
        offset: int = 0,
        aspect_ratio: str = "",
        use_page_cursor: bool = True,
        feature: str = "normal",
        policy: ContentSafetyPolicy = STRICT_CONTENT_SAFETY_POLICY,
        request_state: SourceRequest | None = None,
    ) -> tuple[list[dict], int, str]:
        """按首选图片源顺序取图，请求失败或无结果时尝试另一源。"""
        state = request_state if request_state is not None else SourceRequest()
        sources = source_order(self, state.source)
        if self.lolicon_client is None and self.client is None:
            self.init_client()
        resolved_source_key = ""
        image_index = self.image_index
        for source_index, source in enumerate(sources):
            fallback_allowed = source_index + 1 < len(sources)
            resolved_source_key = source_key(tag, source)
            if source == "pixiv" and not tag:
                resolved_source_key = "pixiv:recommended"
            client = self.lolicon_client if source == "lolicon" else self.client
            if client is None or (source == "lolicon" and not client.available):
                logger.debug(f"{LOG_PREFIX} 图片源不可用，跳过请求: source={source}")
                continue
            try:
                if source == "lolicon":
                    method = client.search if tag else client.random
                    illusts = await method(
                        *((tag,) if tag else ()),
                        count=count,
                        aspect_ratio=aspect_ratio,
                        r18=0 if policy.general_only_enabled else 2,
                    )
                    state.next_params, state.exhausted = None, False
                else:
                    continuation = state.next_params if state.source else {"offset": offset}
                    if (
                        use_page_cursor
                        and not state.source
                        and offset == 0
                        and image_index is not None
                    ):
                        try:
                            continuation = await image_index.get_page_cursor(
                                event_scope(event), resolved_source_key, feature=feature
                            ) or {"offset": 0}
                        except Exception as exc:
                            logger.warning(
                                f"{LOG_PREFIX} 读取 Pixiv 分页游标失败: "
                                f"error_type={type(exc).__name__}"
                            )
                    query = ArtworkQuery(mode="search" if tag else "recommended", tag=tag)
                    page = await client.query_page(query, continuation)
                    illusts = page.items
                    state.next_params, state.exhausted = (
                        page.next_params,
                        page.next_params is None,
                    )
                    logger.info(
                        f"{LOG_PREFIX} Pixiv 分页候选获取完成: feature={feature} "
                        f"query_mode={query.mode} offset={(continuation or {}).get('offset', 'none')} "
                        f"cursor_keys={','.join((continuation or {}).keys()) or 'none'} "
                        f"candidate_count={len(illusts)} has_next={'yes' if page.next_params is not None else 'no'}"
                    )
                    if (
                        use_page_cursor
                        and not illusts
                        and any((continuation or {}).values())
                        and state.exhausted
                    ):
                        if image_index is not None:
                            await image_index.reset_page_cursor(
                                event_scope(event), resolved_source_key, feature=feature
                            )
                        if not state.source:
                            logger.info(
                                f"{LOG_PREFIX} Pixiv 起始空页已回到首页: feature={feature}"
                            )
                            state.retried_first_page = True
                            page = await client.query_page(query, {"offset": 0})
                            illusts = page.items
                            state.next_params, state.exhausted = (
                                page.next_params,
                                page.next_params is None,
                            )
                            logger.info(
                                f"{LOG_PREFIX} Pixiv 首页重查完成: feature={feature} "
                                f"offset=0 candidate_count={len(illusts)}"
                            )
                if illusts or (source == "pixiv" and state.next_params is not None):
                    state.source = source
                    return illusts, len(illusts), resolved_source_key
                logger.info(
                    f"{LOG_PREFIX} 图片源未返回候选: source={source} feature={feature} "
                    f"tag_configured={'yes' if tag else 'no'} "
                    f"fallback_allowed={'yes' if fallback_allowed else 'no'}"
                )
            except Exception as exc:
                logger.warning(
                    f"{LOG_PREFIX} 图片源请求失败: source={source} feature={feature} "
                    f"tag_configured={'yes' if tag else 'no'} "
                    f"fallback_allowed={'yes' if fallback_allowed else 'no'} "
                    f"error_type={type(exc).__name__}"
                )
        state.exhausted = True
        return [], 0, resolved_source_key

    async def record_image_usage(
        self,
        event: AstrMessageEvent,
        illust: dict,
        *,
        feature: str,
        user_id: str = "",
        keep_pending: bool = False,
        owner: str = "",
    ) -> None:
        image_index = self.image_index
        if image_index is None:
            return
        illust_id = str(illust.get("id") or "")
        if not illust_id:
            return
        try:
            await image_index.record_usage(
                scope=event_scope(event),
                illust_id=illust_id,
                feature=feature,
                user_id=user_id,
                keep_pending=keep_pending,
                owner=owner,
            )
        except Exception as exc:
            log_delivery_error(
                exc,
                context=f"illust_id={illust_id}",
                phase="record_usage",
                delivery_status="confirmed",
            )

    async def execute_search(
        self,
        event: AstrMessageEvent,
        tag: str,
        count_str: str,
        *,
        tool: bool = False,
        result: SearchResult | None = None,
        selection_deadline: float | None = None,
        send_mode: str = "auto",
        selection: ImageSelection | None = None,
        query: ArtworkQuery | None = None,
        rate_limit_checked: bool = False,
    ) -> SearchResult:
        if self._closed:
            raise QueryError("unavailable", "取图服务已停止，本次未执行。")
        # 在首次等待前登记，卸载时也能等到仍在读取会话策略的请求退出。
        task = asyncio.current_task()
        self._active_searches[task] = None
        try:
            charge = await self.image_charge_for_event(event)
            candidate_stream = (
                CandidateStream(
                    self, event, query, None, selection or ImageSelection(), delivery=True
                )
                if query is not None and query.mode != "auto"
                else None
            )
            execution = SearchExecution(
                self,
                event,
                tag,
                count_str,
                charge=charge,
                billing=self.billing,
                tool=tool,
                result=result,
                selection_deadline=selection_deadline,
                send_mode=send_mode,
                selection=selection,
                candidate_stream=candidate_stream,
                rate_limit_checked=rate_limit_checked,
            )
            # 冻结在扣库后即可释放，同用户单活持续到通知和文件清理结束。
            if charge.charging and execution.sender_id:
                if self.has_active_paid_user(execution.sender_id):
                    raise QueryError("busy", "当前已有一笔收费取图正在执行，请稍后另发消息再试。")
                self._active_searches[task] = execution.sender_id
            return await execution.run()
        finally:
            self._active_searches.pop(task, None)


# ── /p、/pd、/pr 指令参数适配与分发 ───────────────────────────────────

COMMAND_USAGE = {
    "auto": "用法：/p [关键词，可用空格组合] [数量]",
    "artwork": "用法：/pd <作品ID或标准Pixiv链接> [页码，默认1]",
    "ranking": "用法：/pr <日|周|月，也可用day|week|month> [数量]",
}
RANKING_NAMES = {
    "日": "day", "周": "week", "月": "month",
    "day": "day", "week": "week", "month": "month",
}

def split_tag_and_count(query: str) -> tuple[str, str]:
    """保留多词搜索文本；尾部独立数字作为数量，兼容原 /p。"""
    tokens = query.split()
    if not tokens:
        return "", ""
    if tokens[-1].isdigit():
        return " ".join(tokens[:-1]), tokens[-1]
    return " ".join(tokens), ""

def parse_command(mode: str, text: str) -> tuple[ArtworkQuery, int]:
    """将三个明确 Pixiv 指令适配为模型工具共用的查询对象。"""
    parts = text.split()
    args = {"mode": mode}
    count = 1
    try:
        if mode == "auto":
            tag, amount = split_tag_and_count(text)
            args["tag"] = tag
            count = int(amount) if amount else 1
        elif mode == "artwork":
            if not 1 <= len(parts) <= 2:
                raise ValueError
            args["targets"] = [{
                "artwork": parts[0],
                "page": int(parts[1]) if len(parts) == 2 else 1,
            }]
        elif mode == "ranking":
            if not 1 <= len(parts) <= 2:
                raise ValueError
            args["ranking_mode"] = RANKING_NAMES[parts[0].lower()]
            count = int(parts[1]) if len(parts) == 2 else 1
        if count < 1:
            raise ValueError
    except (ValueError, KeyError):
        raise QueryError("invalid_request", COMMAND_USAGE[mode]) from None
    try:
        return ArtworkQuery.from_args(args), count
    except QueryError as exc:
        raise QueryError(exc.code, f"{exc} {COMMAND_USAGE[mode]}") from None

class PixivCommandService:
    """/p、/pd、/pr 指令参数适配与执行服务，委托 PixivSearchService。"""

    def __init__(self, search_service: PixivSearchService) -> None:
        self.search_service = search_service

    async def handle(self, event, mode: str, raw_query):
        event.stop_event()
        text = "" if raw_query is GreedyStr else str(raw_query or "")
        try:
            query, count = parse_command(mode, text)
        except QueryError as exc:
            yield event.plain_result(str(exc))
            return
        if mode == "auto" and not self.search_service.ensure_client_or_error(event):
            yield event.plain_result("图片源暂不可用，请检查图源配置。")
            return
        if (
            mode != "auto"
            and not read_search_options(self.search_service).pixiv_token_configured
        ):
            yield event.plain_result("此指令需要配置 Pixiv Token，不回退其他图源。")
            return
        outcome = SearchResult(count)
        try:
            await self.search_service.execute_search(
                event, query.tag, str(count), query=query, result=outcome
            )
        except QueryError as exc:
            yield event.plain_result(str(exc))
            return
        except Exception as exc:
            logger.warning(
                f"[GetPx] Pixiv 指令执行未完成: mode={mode} "
                f"error_type={type(exc).__name__}"
            )
            yield event.plain_result(
                "取图执行未完整结束，请核对实际收图和结算情况，勿重复补发。"
                if outcome.submission_started
                else "Pixiv 查询或准备失败，本次未提交图片。"
            )
            return
        if outcome.targets:
            reason = {
                "not_found": "未找到指定作品或当前账号无法访问。",
                "filtered": "指定作品未通过当前内容安全或类型筛选。",
                "page_unavailable": "指定作品没有该页，未改取其他页面。",
            }.get(outcome.targets[0]["status"])
            if reason:
                outcome.message = reason
        if outcome.message:
            yield event.plain_result(outcome.message)
