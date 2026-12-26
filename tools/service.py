"""模型工具的请求编排、同事件幂等与生命周期。"""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from dataclasses import dataclass, field
import math
import time

from astrbot.api import logger
from ..checkin.application import checkin_enabled_for_event
from ..checkin.application import checkin_summary
from ..checkin.store import CheckinStore
from ..group_safety import normalize_session

from ..pixiv.catalog import CandidateStream
from ..pixiv.execution import SearchResult
from ..pixiv.query import (
    ArtworkQuery,
    ImageSelection,
    MAX_IMAGE_COUNT,
    MODES,
    QUERY_KEYS,
    QueryError,
    SELECTION_PARAMETERS,
)
from ..pixiv.recent import recent_candidates, with_recent_detail
from ..pixiv.discovery import DiscoveryService
from .definitions import (
    GetPxArtworksTool,
    GetPxCheckinInfoTool,
    GetPxCheckinTool,
    GetPxContextTool,
    GetPxImageTool,
    GetPxUsersTool,
    MAX_TOOL_TAG_LENGTH,
)


@dataclass
class ToolResult(SearchResult):
    retry_allowed: bool = False
    submission_uncertain: bool = False

def image_summary(result) -> dict:
    uncertain = any(
        result.delivery.get(state, 0) for state in ("accepted", "timed_out", "unknown")
    )
    summary = {
        "running": result.running,
        "requested_count": result.requested_count,
        "effective_count": result.count,
        "max_count": result.max_count,
        "count_limits": list(result.count_limits),
        "downloaded_count": result.downloaded_count,
        "delivery": dict(result.delivery),
        "settlement": result.settlement,
        "message": result.message,
        "notice": result.notice,
        "interrupted": result.interrupted,
        "retry_allowed": result.retry_allowed,
        "guidance": (
            "本结果只属于当前取图任务，其他不同任务可继续。"
            "running 为 true 时仍在执行；没有 delivery 状态时不得声称已发送。"
            "数量缩减按 count_limits 和 notice 的实际原因解释。"
            "发送调用返回不等于用户实际收到；不主动报告金额或余额。"
            + ("送达尚未确认，请勿宣称已收到。" if uncertain else "")
        ),
    }
    if result.targets:
        summary["targets"] = [dict(target) for target in result.targets]
    if getattr(result, "artworks", None):
        summary["artworks"] = [dict(artwork) for artwork in result.artworks]
    if result.retry_allowed:
        summary["guidance"] += (
            "本任务未提交图片，可在原需求内调整条件或重试；遵守本消息总预算。"
        )
    elif getattr(result, "rejection_reason", ""):
        summary["guidance"] += (
            "本任务因计费预检未通过而停止，不要重试、拆单或代为签到；如实向用户说明原因。"
        )
    else:
        summary["guidance"] += "不要重试已提交或送达待确认的任务。"
    return summary


@dataclass
class EventRequests:
    limit: int
    deadline: float
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    results: dict = field(default_factory=dict)
    used: int = 0
    admitted: bool = False
    query_deadline: float | None = None

    @classmethod
    def for_event(cls, event, limit, timeout):
        key = "get_px_tool_requests"
        state = event.get_extra(key)
        if state is None:
            state = cls(limit, time.monotonic() + timeout)
            event.set_extra(key, state)
        return state

    def duplicate(self, key):
        result = self.results.get(key)
        if result is None or (not result.running and result.retry_allowed):
            return None
        summary = image_summary(result)
        summary.update(duplicate_call=True, notice="", retry_allowed=False)
        summary["guidance"] += (
            "这是同一取图任务的已有结果，没有新增发送；其他不同任务可继续。"
        )
        return summary

    async def send(self, key, count, event, admit, execute):
        existing = self.duplicate(key)
        if existing is not None:
            return existing
        async with self.lock:
            existing = self.duplicate(key)
            if existing is not None:
                return existing
            outcome = ToolResult(count)
            outcome.max_count = self.limit
            self.results[key] = outcome
            event.set_extra("get_px_image_execution", outcome)
            previous_used = self.used
            allowed = min(count, max(0, self.limit - self.used))
            try:
                if time.monotonic() >= self.deadline:
                    outcome.message = "本条消息的取图等待预算已用尽，本任务未开始发送。"
                elif not allowed:
                    outcome.message = (
                        "本条消息的取图总张数已达配置上限，本任务未开始发送。"
                    )
                    outcome.count_limits.append("event_limit")
                else:
                    wait = 0 if self.admitted else admit()
                    if wait:
                        outcome.message = (
                            f"请求触发频率限制，还需等待 {wait} 秒，本任务未开始取图。"
                        )
                        outcome.retry_allowed = True
                    else:
                        self.admitted = True
                        await execute(outcome, allowed, self.deadline)
            finally:
                outcome.running = False
                outcome.requested_count = count
                submitted = sum(
                    n for status, n in outcome.delivery.items() if status != "failed"
                )
                self.used += (
                    allowed
                    if outcome.submission_uncertain and not outcome.delivery
                    else submitted
                )
                if time.monotonic() >= self.deadline:
                    outcome.retry_allowed = False
                if allowed and allowed < count:
                    if previous_used:
                        outcome.count_limits.append("event_limit")
                        outcome.notice += (
                            f"本条消息剩余名额为 {allowed} 张，其余未执行。"
                        )
                    else:
                        outcome.count_limits.insert(0, "max_count")
                        outcome.notice = (
                            f"本次请求 {count} 张，插件单次上限为 {self.limit} 张。"
                            + outcome.notice
                        )
            return image_summary(outcome)


class ImageToolService:
    """请求内幂等与生命周期；不保存图片或另起后台取图。"""

    EVENT_KEY = "get_px_image_execution"

    def __init__(self, plugin):
        self.plugin = plugin
        self.active = True
        self._calls: set[asyncio.Task] = set()
        self.tools = []
        self.discovery = DiscoveryService(plugin)
        self._explicit_claims = set()

    def _services(self):
        services = getattr(self.plugin, "services", None)
        if services is None and callable(getattr(self.plugin, "wire_services", None)):
            services = self.plugin.wire_services()
        return services

    @contextmanager
    def _track_call(self):
        """同一任务嵌套调用时，只有最外层负责注销。"""
        task = asyncio.current_task()
        if task in self._calls:
            yield
            return
        self._calls.add(task)
        try:
            yield
        finally:
            self._calls.discard(task)

    def register(self):
        image = GetPxImageTool(self)
        self.tools = [
            image,
            GetPxContextTool(self),
            GetPxArtworksTool(self),
            GetPxUsersTool(self),
        ]
        if self.plugin.checkin_options().enabled:
            self.tools.extend(
                [
                    GetPxCheckinInfoTool(self),
                    GetPxCheckinTool(self),
                ]
            )
        manager = self.plugin.context.get_llm_tool_manager()
        names = {tool.name for tool in self.tools}
        previous = [
            (i, tool) for i, tool in enumerate(manager.func_list)
            if getattr(tool, "name", None) in names
        ]
        try:
            self.plugin.context.add_llm_tools(*self.tools)
            # 旧框架 add_llm_tools 的归属解析不完整，显式指向已注册入口模块。
            for tool in self.tools:
                tool.handler_module_path = type(self.plugin).__module__
        except BaseException:
            self._unregister()
            for i, old in previous:
                if not any(getattr(t, "name", None) == old.name for t in manager.func_list):
                    manager.func_list.insert(i, old)
            raise

    def _unregister(self):
        if not self.tools:
            return
        manager = self.plugin.context.get_llm_tool_manager()
        manager.func_list[:] = [
            tool
            for tool in manager.func_list
            if all(tool is not owned for owned in self.tools)
        ]

    async def close(self):
        self.active = False
        for tool in self.tools:
            tool.active = False
        try:
            self._unregister()
        finally:
            tasks = tuple(self._calls)
            for task in tasks:
                task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            self.discovery.clear()
            self._explicit_claims.clear()
            await self.discovery.stats_client.close()

    def _event(self, context):
        event = context.context.event
        if not self.active or event is None:
            raise ValueError("取图工具暂不可用")
        if (
            not isinstance(event.get_sender_id(), str)
            or not event.get_sender_id().strip()
        ):
            raise ValueError("无法确认当前用户")
        return event

    async def image(self, context, args):
        if not set(args).issubset(
            QUERY_KEYS | {"count", "send_mode"} | SELECTION_PARAMETERS
        ):
            raise ValueError("取图参数不受支持")
        query = ArtworkQuery.from_args(args)
        tag, count = args.get("tag", ""), args.get("count", 1)
        if query.mode == "artwork":
            if "count" in args and (
                type(args["count"]) is not int or args["count"] != len(query.targets)
            ):
                raise ValueError("指定作品的count必须等于合并重复目标后的数量")
            count = len(query.targets)
        send_mode = args.get("send_mode", "single")
        if (
            not isinstance(tag, str)
            or len(tag) > MAX_TOOL_TAG_LENGTH
            or any(ord(char) < 32 for char in tag)
        ):
            raise ValueError("标签必须为不含控制字符的短文本")
        if type(count) is not int or count < 1 or count > MAX_IMAGE_COUNT:
            raise ValueError("数量必须为范围内的正整数")
        if not isinstance(send_mode, str) or send_mode not in (
            "auto",
            "single",
            "forward",
        ):
            raise ValueError("发送方式必须为 auto、single 或 forward")
        selection = ImageSelection.from_args(args)
        event = self._event(context)
        # 先校验会话，不能给缺失 UMO 的请求默认全局放行。
        normalize_session(event.unified_msg_origin)
        timeout = context.tool_call_timeout
        if (
            isinstance(timeout, bool)
            or not isinstance(timeout, (int, float))
            or not math.isfinite(timeout)
            or timeout <= 0
        ):
            raise ValueError("工具等待预算无效")
        state = EventRequests.for_event(
            event, self.plugin.search_options().max_count,
            timeout - min(30.0, timeout / 2),
        )
        key = (query, selection)
        search_service = self._services().pixiv_search
        with self._track_call():
            return await state.send(
                key, count, event,
                lambda: search_service.check_rate_limit(event.get_sender_id()),
                lambda outcome, allowed, deadline: self._execute_image(
                    event, query, allowed, send_mode, selection, outcome, deadline
                ),
            )

    async def _execute_image(self, event, query, count, send_mode, selection, outcome, deadline):
        holds = {(event.unified_msg_origin, target.key) for target in query.targets}
        acquired = False
        try:
            if holds & self._explicit_claims:
                raise QueryError(
                    "inflight", "指定作品正在执行，本次没有新增发送或消费。"
                )
            self._explicit_claims.update(holds)
            acquired = True
            # 留一半（最多30秒）给发送、结算和清理，实际发送仍遵循已有回执规则。
            await self._services().pixiv_search.execute_search(
                event,
                query.tag,
                str(count),
                tool=True,
                result=outcome,
                selection_deadline=deadline,
                send_mode=send_mode,
                selection=selection,
                rate_limit_checked=True,
                query=query,
            )
        except asyncio.CancelledError:
            outcome.interrupted = True
            raise
        except QueryError as exc:
            outcome.message = str(exc)
        except Exception as exc:
            logger.warning(
                f"[GetPx] Tool 取图执行异常: error_type={type(exc).__name__}"
            )
            outcome.submission_uncertain = outcome.submission_started
            outcome.retry_allowed = not outcome.submission_started
            outcome.message = (
                "取图执行未完整结束，请勿重复调用；发送或结算状态需核对。"
                if outcome.submission_started
                else "取源或准备阶段未完成，本任务尚未提交，可在原需求和剩余预算内重试。"
            )
        else:
            outcome.retry_allowed = (
                not any(n for status, n in outcome.delivery.items() if status != "failed")
                and outcome.settlement == "not_required"
                and not outcome.interrupted
                and not outcome.rejection_reason
            )
        finally:
            outcome.running = False
            if acquired:
                self._explicit_claims.difference_update(holds)
            if query.mode == "artwork":
                by_target = {
                    (item["id"], item["page"]): item for item in outcome.targets
                }
                outcome.targets = [
                    by_target.get(
                        (str(target.illust_id), target.page),
                        target.summary("not_submitted"),
                    )
                    for target in query.targets
                ]
                for target in outcome.targets:
                    if target["status"] == "candidate":
                        target["status"] = "not_submitted"

    async def query(self, context, kind, args):
        is_recent = kind == "artworks" and args.get("mode") == "recent"
        if is_recent and not set(args).issubset({"mode", "limit"}):
            return {
                "status": "invalid_request",
                "matched_by": "none",
                "artworks": [],
                "message": "mode=recent 仅支持搭配 limit（1 至 10）。",
            }
        try:
            with self._track_call():
                event = self._event(context)
                normalize_session(event.unified_msg_origin)
                timeout = context.tool_call_timeout
                if (
                    type(timeout) not in (int, float)
                    or not math.isfinite(timeout)
                    or timeout <= 0
                ):
                    raise ValueError("工具等待预算无效")
                search_opts = self.plugin.search_options()
                state = EventRequests.for_event(
                    event, search_opts.max_count,
                    timeout - min(30.0, timeout / 2),
                )
                if state.query_deadline is None:
                    state.query_deadline = time.monotonic() + min(
                        timeout, search_opts.request_timeout
                    )
                if is_recent:
                    recent_args = {"limit": args["limit"]} if "limit" in args else {}
                    return await self.recent_artworks(
                        context, recent_args, deadline=state.query_deadline
                    )
                remaining = min(timeout, state.query_deadline - time.monotonic())
                if remaining <= 0:
                    return self.discovery.error(TimeoutError())
                return await self.discovery.query(event, kind, args, remaining)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            return self.discovery.error(exc)

    async def get_context(self, context, args):
        if args:
            raise ValueError("状态工具不接受参数")
        event = self._event(context)
        normalize_session(event.unified_msg_origin)
        with self._track_call():
            policy = await self.plugin.safety_policy(event)
            search = self._services().pixiv_search
            search_opts = search.search_options()
            charge = await search.image_charge_for_event(
                event, unit_cost=search_opts.p_coin_cost
            )
            coins = None
            affordable_count = None
            if charge.charging:
                wallet = charge.wallet
                if wallet is None:
                    raise ValueError("余额服务暂不可用")
                snapshot_fn = getattr(wallet, "get_balance_snapshot", None)
                if callable(snapshot_fn):
                    coins, held = await snapshot_fn(event.get_sender_id())
                else:
                    profile = await wallet.find_profile(event.get_sender_id())
                    coins = profile.coins if profile is not None else 0
                    held = 0
                affordable_count = max(0, coins - held) // charge.unit_cost
                guidance = (
                    "当前已有收费取图，预留金币暂不可用。此时再发起收费取图会提示繁忙。"
                    if held > 0
                    else "本次查询不预留金币，发送工具会再次检查。"
                )
                guidance += "只有用户明确询问时才报告金额或余额。"
            else:
                guidance = (
                    "当前取图免费，不读取余额、不按金币限制数量。无需核对金币即可调用取图工具，"
                    "仍受数量、频率与内容安全限制。"
                )
            token_configured = search_opts.pixiv_token_configured
            return {
                "balance": coins,
                "charging": charge.charging,
                "checkin_enabled": charge.enabled,
                "unit_cost": charge.unit_cost if charge.charging else 0,
                "affordable_count": affordable_count,
                "max_count": search_opts.max_count,
                "preferred_source": search_opts.preferred_source,
                "quality": search_opts.image_quality,
                "size_limit_mib": search_opts.auto_downgrade_original_mb,
                "forward_threshold": search_opts.forward_threshold,
                "allow_r18": not policy.general_only_enabled,
                "keyword_match_mode": policy.match_mode,
                "capabilities": {
                    "configured_sources": ["lolicon"]
                    + (["pixiv"] if token_configured else []),
                    "available_modes": list(MODES) if token_configured else ["auto"],
                    "pixiv_auth_verified": False,
                    "public_query_free": True,
                },
                "guidance": guidance,
            }

    async def recent_artworks(self, context, args, *, deadline: float | None = None):
        if not set(args).issubset({"limit"}):
            return {
                "status": "invalid_request",
                "matched_by": "none",
                "artworks": [],
                "message": "仅支持 limit 参数。",
            }
        limit = args.get("limit", 5)
        if type(limit) is not int or not 1 <= limit <= 10:
            return {
                "status": "invalid_request",
                "matched_by": "none",
                "artworks": [],
                "message": "limit 必须为 1 至 10 的整数。",
            }
        event = self._event(context)
        normalize_session(event.unified_msg_origin)
        with self._track_call():
            store = getattr(self.plugin, "recent_artworks", None)
            if store is None:
                return {
                    "status": "empty",
                    "matched_by": "none",
                    "artworks": [],
                    "message": "当前会话暂无最近普通发图记录。",
                }
            resolved = store.resolve_for_event(event, limit=limit)
            if not resolved["artworks"]:
                return {
                    "status": "empty",
                    "matched_by": "none",
                    "artworks": [],
                    "message": "未找到可关联的普通发图记录（不包含签到卡，也不支持识别外部图片）。",
                }
            policy = await self.plugin.safety_policy(event)
            filter_stream = None
            admitted = False
            artworks = []
            effective_deadline = deadline
            if effective_deadline is None:
                timeout = getattr(context, "tool_call_timeout", 30.0)
                if type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0:
                    timeout = 30.0
                effective_deadline = time.monotonic() + min(
                    timeout, self.plugin.search_options().request_timeout
                )
            for item, needs_detail, policy_changed in recent_candidates(
                resolved["artworks"], policy
            ):
                if needs_detail:
                    if not admitted:
                        try:
                            self.discovery._admit(event)
                        except QueryError as exc:
                            return {
                                "status": exc.code,
                                "matched_by": "none",
                                "artworks": [],
                                "message": str(exc),
                            }
                        admitted = True
                    remaining = effective_deadline - time.monotonic()
                    if remaining <= 0:
                        if not artworks:
                            return {
                                "status": "budget_exhausted",
                                "matched_by": "none",
                                "artworks": [],
                                "message": "公开查询等待预算已用尽，本次没有发送或扣费。",
                            }
                        break
                    if getattr(self.plugin, "client", None) is None:
                        self._services().pixiv_search.init_client()
                    client = getattr(self.plugin, "client", None)
                    detail = None
                    if client is not None:
                        try:
                            detail = await asyncio.wait_for(
                                client.public_detail(int(item["id"])), remaining
                            )
                        except asyncio.TimeoutError:
                            if not artworks:
                                return {
                                    "status": "budget_exhausted",
                                    "matched_by": "none",
                                    "artworks": [],
                                    "message": "公开查询等待预算已用尽，本次没有发送或扣费。",
                                }
                            break
                        except Exception as exc:
                            logger.warning(
                                f"[GetPx] 引用作品补查详情失败: error_type={type(exc).__name__}"
                            )
                            detail = None
                    if detail is None:
                        # 策略变化导致重验但无法拉取详情时 fail-closed，避免泄漏旧元数据。
                        if policy_changed:
                            continue
                    else:
                        if filter_stream is None:
                            filter_stream = CandidateStream(
                                self.plugin, event, ArtworkQuery(), policy
                            )
                        allowed = await filter_stream.filter([detail], dimensions=False)
                        if not allowed:
                            continue
                        item = with_recent_detail(item, detail)
                item["index"] = len(artworks) + 1
                artworks.append(item)
            return {
                "status": "ok" if artworks else "empty",
                "matched_by": resolved["matched_by"] if artworks else "none",
                "artworks": artworks,
                "message": "" if artworks else "未找到可关联的普通发图记录（不包含签到卡，也不支持识别外部图片）。",
            }

    async def checkin_info(self, context, args):
        scope = args.get("scope")
        if scope not in ("status", "ranking", "shop"):
            return {
                "status": "invalid_request",
                "message": "scope 仅支持 status、ranking、shop。",
            }
        if scope == "status":
            if set(args) != {"scope"}:
                return {
                    "status": "invalid_request",
                    "message": "scope=status 不接受其他参数。",
                }
            return await self.checkin_status(context, {})
        if scope == "shop":
            if set(args) != {"scope"}:
                return {
                    "status": "invalid_request",
                    "message": "scope=shop 不接受其他参数。",
                }
            return await self.shop_catalog(context, {})
        if not set(args).issubset({"scope", "ranking_type", "limit"}):
            return {
                "status": "invalid_request",
                "message": "scope=ranking 仅支持 ranking_type 和 limit 参数。",
            }
        ranking_args = {k: v for k, v in args.items() if k != "scope"}
        return await self.checkin_ranking(context, ranking_args)

    async def checkin_action(self, context, args):
        action = args.get("action", "checkin")
        if not isinstance(action, str) or action not in ("checkin", "calendar"):
            return {
                "status": "invalid_request",
                "message": "action 仅支持 checkin、calendar。",
            }
        if action == "checkin":
            if not set(args).issubset({"action"}):
                return {
                    "status": "invalid_request",
                    "message": "action=checkin 不接受其他参数。",
                }
            return await self.do_checkin(context, {})
        if not set(args).issubset({"action", "month"}):
            return {
                "status": "invalid_request",
                "message": "action=calendar 仅支持可选参数 month。",
            }
        cal_args = {"month": args["month"]} if "month" in args else {}
        return await self.checkin_calendar(context, cal_args)

    async def checkin_status(self, context, args):
        if args:
            return {"status": "invalid_request", "message": "签到状态查询不接受参数。"}
        event = self._event(context)
        normalize_session(event.unified_msg_origin)
        with self._track_call():
            return await self._services().checkin_queries.get_status_payload(event)

    async def checkin_ranking(self, context, args):
        if not set(args).issubset({"ranking_type", "limit"}):
            return {"status": "invalid_request", "message": "仅支持 ranking_type 和 limit 参数。"}
        ranking_type = args.get("ranking_type", "today")
        limit = args.get("limit", 10)
        if not isinstance(ranking_type, str) or ranking_type not in ("today", "month", "streak", "total"):
            return {"status": "invalid_request", "message": "ranking_type 仅支持 today、month、streak、total。"}
        if type(limit) is not int or not 1 <= limit <= 20:
            return {"status": "invalid_request", "message": "limit 必须为 1 至 20 的整数。"}
        event = self._event(context)
        normalize_session(event.unified_msg_origin)
        with self._track_call():
            return await self._services().checkin_queries.get_ranking_payload(
                event, ranking_type=ranking_type, limit=limit
            )

    async def shop_catalog(self, context, args):
        if args:
            return {"status": "invalid_request", "message": "商店目录查询不接受参数。"}
        event = self._event(context)
        normalize_session(event.unified_msg_origin)
        with self._track_call():
            return await self._services().checkin_queries.get_shop_catalog_payload(event)

    @staticmethod
    def _get_event_flag(event, key: str) -> bool:
        getter = getattr(event, "get_extra", None)
        if callable(getter):
            return bool(getter(key))
        return bool(getattr(event, f"_{key}", False))

    @staticmethod
    def _set_event_flag(event, key: str) -> None:
        setter = getattr(event, "set_extra", None)
        if callable(setter):
            setter(key, True)
            return
        setattr(event, f"_{key}", True)

    async def do_checkin(self, context, args):
        if args:
            return {"status": "invalid_request", "message": "签到工具不接受参数。"}
        event = self._event(context)
        normalize_session(event.unified_msg_origin)
        enabled, reason = await checkin_enabled_for_event(self.plugin, event)
        if not enabled:
            return {"status": "disabled", "enabled": False, "message": reason}
        guard_key = "get_px_tool_checkin_ran"
        if self._get_event_flag(event, guard_key):
            return {
                "status": "duplicate_call",
                "message": "本条消息已执行过签到，请勿重复调用。",
            }
        self._set_event_flag(event, guard_key)
        with self._track_call():
            outcome = await self._services().checkin_service.run_checkin(event)
            payload = {"status": outcome.status, "message": outcome.message}
            if outcome.status == "disabled":
                payload["enabled"] = False
            if outcome.delivery_status is not None:
                payload["delivery_status"] = outcome.delivery_status.value
            if outcome.profile is not None:
                payload["summary"] = checkin_summary(outcome.profile, CheckinStore.today_key())
            return payload

    async def checkin_calendar(self, context, args):
        if not set(args).issubset({"month"}):
            return {"status": "invalid_request", "message": "签到日历工具仅支持可选参数 month。"}
        month = args.get("month", "")
        if not isinstance(month, str):
            return {"status": "invalid_request", "message": "month 必须为 YYYY-MM 字符串。"}
        event = self._event(context)
        normalize_session(event.unified_msg_origin)
        enabled, reason = await checkin_enabled_for_event(self.plugin, event)
        if not enabled:
            return {"status": "disabled", "enabled": False, "message": reason}
        normalized_month = month.strip() or CheckinStore.today_key()[:7]
        guard_key = f"get_px_tool_calendar_ran:{normalized_month}"
        if self._get_event_flag(event, guard_key):
            return {
                "status": "duplicate_call",
                "message": "本条消息已发送过该月签到日历，请勿重复调用。",
            }
        self._set_event_flag(event, guard_key)
        with self._track_call():
            outcome = await self._services().checkin_commands.build_and_send_calendar(
                event, month
            )
            if outcome.status == "disabled":
                return {
                    "status": "disabled",
                    "enabled": False,
                    "message": outcome.message,
                }
            if outcome.status != "ok":
                return {"status": "error", "message": outcome.message}
            return {
                "status": "ok",
                "month": outcome.month or normalized_month,
                "message": outcome.message,
            }
