"""模型工具的请求编排、同事件幂等与生命周期。"""

from __future__ import annotations

import asyncio
import math
import time

from astrbot.api import logger
from ..checkin.application import checkin_enabled_for_event
from ..checkin.store import CheckinStore
from ..group_safety import normalize_session

from ..pixiv.catalog import CandidateStream, artwork_record
from ..pixiv.constants import MAX_IMAGE_COUNT
from ..pixiv.selection import ImageSelection, SELECTION_PARAMETERS
from ..pixiv.query import ArtworkQuery, QUERY_KEYS, MODES, QueryError
from ..pixiv.safety import matched_illustration_term
from ..pixiv.discovery import DiscoveryService
from .checkin_tools import (
    GetPxCheckinInfoTool,
    GetPxCheckinTool,
)
from .definitions import MAX_TOOL_TAG_LENGTH
from .requests import EventRequests
from .images import GetPxImageTool, GetPxContextTool
from .discovery import GetPxArtworksTool, GetPxUsersTool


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

    def register(self):
        image = GetPxImageTool(self)
        self.tools = [
            image,
            GetPxContextTool(self),
            GetPxArtworksTool(self),
            GetPxUsersTool(self),
        ]
        if self.plugin._cfg_bool("checkin_enabled", False):
            self.tools.extend(
                [
                    GetPxCheckinInfoTool(self),
                    GetPxCheckinTool(self),
                ]
            )
        self.plugin.context.add_llm_tools(*self.tools)
        # 旧框架 add_llm_tools 的归属解析不完整，显式指向已注册入口模块。
        for tool in self.tools:
            tool.handler_module_path = type(self.plugin).__module__

    async def close(self):
        self.active = False
        for tool in self.tools:
            tool.active = False
        tasks = tuple(self._calls)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self.discovery.clear()
        await self.discovery.stats_client.close()
        self._explicit_claims.clear()
        manager = self.plugin.context.get_llm_tool_manager()
        manager.func_list[:] = [
            tool
            for tool in manager.func_list
            if all(tool is not owned for owned in self.tools)
        ]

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
            event, self.plugin._cfg_int("max_count", 5, 1, MAX_IMAGE_COUNT),
            timeout - min(30.0, timeout / 2),
        )
        key = (query, selection)
        task = asyncio.current_task()
        self._calls.add(task)
        try:
            return await state.send(
                key, count, event,
                lambda: self.plugin._check_rate_limit(event.get_sender_id()),
                lambda outcome, allowed, deadline: self._execute_image(
                    event, query, allowed, send_mode, selection, outcome, deadline
                ),
            )
        finally:
            self._calls.discard(task)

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
            await self.plugin._execute_search(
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
        task = asyncio.current_task()
        try:
            event = self._event(context)
            normalize_session(event.unified_msg_origin)
            timeout = context.tool_call_timeout
            if (
                type(timeout) not in (int, float)
                or not math.isfinite(timeout)
                or timeout <= 0
            ):
                raise ValueError("工具等待预算无效")
            self._calls.add(task)
            state = EventRequests.for_event(
                event, self.plugin._cfg_int("max_count", 5, 1, MAX_IMAGE_COUNT),
                timeout - min(30.0, timeout / 2),
            )
            if state.query_deadline is None:
                state.query_deadline = time.monotonic() + min(
                    timeout, self.plugin._cfg_float("request_timeout", 30.0, 5.0, 120.0)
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
        finally:
            self._calls.discard(task)

    async def get_context(self, context, args):
        if args:
            raise ValueError("状态工具不接受参数")
        event = self._event(context)
        normalize_session(event.unified_msg_origin)
        task = asyncio.current_task()
        self._calls.add(task)
        try:
            policy = await self.plugin._content_safety_policy(event)
            cost = self.plugin._p_unit_cost()
            checkin_on, _ = await checkin_enabled_for_event(self.plugin, event)
            charging = cost > 0 and checkin_on
            coins = None
            if charging:
                wallet = self.plugin.checkin_store
                if wallet is None:
                    raise ValueError("余额服务暂不可用")
                profile = await wallet.find_profile(event.get_sender_id())
                coins = profile.coins if profile is not None else 0
            return {
                "balance": coins,
                "charging": charging,
                "checkin_enabled": checkin_on,
                "unit_cost": cost if charging else 0,
                "affordable_count": coins // cost if charging else None,
                "max_count": self.plugin._cfg_int("max_count", 5, 1, MAX_IMAGE_COUNT),
                "preferred_source": self.plugin._cfg_str(
                    "preferred_image_source", "Lolicon"
                ),
                "quality": self.plugin._cfg_str("image_quality", "original"),
                "size_limit_mib": self.plugin._cfg_float(
                    "auto_downgrade_original_mb", 10.0, 0.0, 25.0
                ),
                "forward_threshold": self.plugin._forward_threshold(),
                "allow_r18": not policy.general_only_enabled,
                "keyword_match_mode": policy.match_mode,
                "capabilities": {
                    "configured_sources": ["lolicon"]
                    + (
                        ["pixiv"]
                        if self.plugin._cfg_str("pixiv_refresh_token", "")
                        else []
                    ),
                    "available_modes": list(MODES)
                    if self.plugin._cfg_str("pixiv_refresh_token", "")
                    else ["auto"],
                    "pixiv_auth_verified": False,
                    "public_query_free": True,
                },
                "guidance": (
                    "仅为当前快照，不预留金币；发送工具会再次检查。不要主动报告金额或余额，只有用户明确询问时才说明。"
                    if charging
                    else "当前取图免费，不读取余额、不按金币限制数量；无需核对金币即可调用取图工具，仍受数量、频率与内容安全限制。"
                ),
            }
        finally:
            self._calls.discard(task)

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
        task = asyncio.current_task()
        self._calls.add(task)
        try:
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
            policy = await self.plugin._content_safety_policy(event)
            current_identity = policy.cache_identity()
            blocked_ids = set(policy.blacklisted_illust_ids)
            filter_stream = None
            admitted = False
            artworks = []
            effective_deadline = deadline
            if effective_deadline is None:
                timeout = getattr(context, "tool_call_timeout", 30.0)
                if type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0:
                    timeout = 30.0
                effective_deadline = time.monotonic() + min(
                    timeout, self.plugin._cfg_float("request_timeout", 30.0, 5.0, 120.0)
                )
            for item in resolved["artworks"]:
                saved_identity = item.pop("_safety_identity", None)
                needs_detail = bool(item.pop("needs_detail", False))
                pid = str(item.get("id") or "").partition(":")[0]
                if pid and pid in blocked_ids:
                    continue
                if not needs_detail:
                    # 缓存摘要先按当前黑名单与关键词过滤，不联网也能即时拦截。
                    pseudo_illust = {
                        "id": pid,
                        "title": item.get("title", ""),
                        "tags": [
                            {"name": t} if isinstance(t, str) else t
                            for t in (item.get("tags") or [])
                        ],
                    }
                    if matched_illustration_term(pseudo_illust, policy):
                        continue
                    if saved_identity is not None and saved_identity != current_identity:
                        # 安全规则变化（如关闭 R18 或新增词涉及翻译标签）时重新拉取详情复核。
                        needs_detail = True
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
                    if getattr(self.plugin, "client", None) is None and hasattr(self.plugin, "_init_client"):
                        self.plugin._init_client()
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
                        if saved_identity is not None and saved_identity != current_identity:
                            continue
                    else:
                        if filter_stream is None:
                            filter_stream = CandidateStream(
                                self.plugin, event, ArtworkQuery(), policy
                            )
                        allowed = await filter_stream.filter([detail], dimensions=False)
                        if not allowed:
                            continue
                        rec = artwork_record(detail)
                        item.update(
                            {
                                "title": rec["title"],
                                "author": {
                                    "id": rec["author"]["id"],
                                    "name": rec["author"]["name"],
                                },
                                "tags": rec["tags"][:12],
                                "source": "pixiv",
                            }
                        )
                        if "page_count" in rec:
                            item["page_count"] = rec["page_count"]
                item["index"] = len(artworks) + 1
                artworks.append(item)
            return {
                "status": "ok" if artworks else "empty",
                "matched_by": resolved["matched_by"] if artworks else "none",
                "artworks": artworks,
                "message": "" if artworks else "未找到可关联的普通发图记录（不包含签到卡，也不支持识别外部图片）。",
            }
        finally:
            self._calls.discard(task)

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
        task = asyncio.current_task()
        self._calls.add(task)
        try:
            return await self.plugin._get_checkin_status_payload(event)
        finally:
            self._calls.discard(task)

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
        task = asyncio.current_task()
        self._calls.add(task)
        try:
            return await self.plugin._get_checkin_ranking_payload(
                event, ranking_type=ranking_type, limit=limit
            )
        finally:
            self._calls.discard(task)

    async def shop_catalog(self, context, args):
        if args:
            return {"status": "invalid_request", "message": "商店目录查询不接受参数。"}
        event = self._event(context)
        normalize_session(event.unified_msg_origin)
        task = asyncio.current_task()
        self._calls.add(task)
        try:
            return await self.plugin._get_shop_catalog_payload(event)
        finally:
            self._calls.discard(task)

    @staticmethod
    def _extract_result_texts(outputs: list) -> list[str]:
        texts = []
        for out in outputs:
            chain = getattr(out, "chain", None)
            if isinstance(chain, (list, tuple)):
                parts = [
                    str(getattr(seg, "text", "") or "").strip()
                    for seg in chain
                    if getattr(seg, "text", None)
                ]
                joined = "\n".join(p for p in parts if p)
                if joined:
                    texts.append(joined)
        return texts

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
        task = asyncio.current_task()
        self._calls.add(task)
        try:
            setter = getattr(event, "set_extra", None)
            if callable(setter):
                setter("get_px_checkin_delivery", None)
            outputs = [item async for item in self.plugin._handle_checkin(event)]
            texts = self._extract_result_texts(outputs)
            getter = getattr(event, "get_extra", None)
            delivery_status = getter("get_px_checkin_delivery") if callable(getter) else None
            status_payload = await self.plugin._get_checkin_status_payload(event)
            summary = {
                "signed_today": status_payload.get("signed_today"),
                "total_days": status_payload.get("total_days"),
                "streak_days": status_payload.get("streak_days"),
                "coins": status_payload.get("coins"),
                "relationship_level": status_payload.get("relationship_level"),
            }
            if texts:
                joined = "\n".join(texts)
                failed_messages = (
                    "签到数据尚未初始化，请稍后再试",
                    "无法识别用户 ID，暂时不能签到",
                    "签到失败，请稍后再试",
                )
                is_error = any(text in failed_messages for text in texts) or (
                    status_payload.get("status") != "ok"
                    or not status_payload.get("signed_today")
                )
                if is_error:
                    return {"status": "error", "message": joined}
                return {
                    "status": "completed_with_notice",
                    "message": joined,
                    "summary": summary,
                }
            if delivery_status in ("unknown", "timed_out"):
                return {
                    "status": "delivery_unknown",
                    "delivery_status": delivery_status,
                    "message": "签到记录已保存，但签到卡送达结果未确认，请勿重复调用。",
                    "summary": summary,
                }
            if delivery_status == "confirmed":
                return {
                    "status": "ok",
                    "delivery_status": "confirmed",
                    "message": "已完成每日签到流程并发送签到卡。",
                    "summary": summary,
                }
            if delivery_status == "accepted":
                return {
                    "status": "ok",
                    "delivery_status": "accepted",
                    "message": "已完成每日签到流程，签到卡已提交发送。",
                    "summary": summary,
                }
            return {
                "status": "ok",
                "message": "已完成每日签到流程。",
                "summary": summary,
            }
        finally:
            self._calls.discard(task)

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
        task = asyncio.current_task()
        self._calls.add(task)
        try:
            outputs = [
                item async for item in self.plugin._handle_checkin_calendar(event, month)
            ]
            texts = self._extract_result_texts(outputs)
            if texts:
                return {"status": "error", "message": "\n".join(texts)}
            return {
                "status": "ok",
                "month": normalized_month,
                "message": "已生成并发送签到日历图。",
            }
        finally:
            self._calls.discard(task)
