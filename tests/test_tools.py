"""指令和模型工具共用的查询、发送及会话约束。"""

import asyncio
import time
from unittest.mock import AsyncMock

import pytest
from astrbot.core.star.filter.command import CommandFilter, GreedyStr
from astrbot.core.star.star_handler import EventType, star_handlers_registry

from astrbot_plugin_get_px.checkin.application import CheckinOutcome
from astrbot_plugin_get_px.checkin.calendar import CalendarOutcome
from astrbot_plugin_get_px.pixiv.client import PixivPage
from astrbot_plugin_get_px.pixiv.search import parse_command
from astrbot_plugin_get_px.pixiv.delivery import DeliveryStatus
from astrbot_plugin_get_px.pixiv.safety import event_scope
from astrbot_plugin_get_px.pixiv.query import QueryError
from astrbot_plugin_get_px.pixiv.safety import ContentSafetyPolicy
from astrbot_plugin_get_px.pixiv.query import ImageSelection
from astrbot_plugin_get_px.tools.service import EventRequests
from astrbot_plugin_get_px.tools.service import ImageToolService


@pytest.mark.parametrize(
    "mode,text,expected,count",
    [
        ("auto", "白子 蔚蓝档案 2", ("白子 蔚蓝档案",), 2),
        ("auto", "洛茜 白丝", ("洛茜 白丝",), 1),
        ("artwork", "42", (42, 1), 1),
        ("artwork", "https://www.pixiv.net/artworks/42 2", (42, 2), 1),
        ("ranking", "周 3", ("week",), 3),
        ("ranking", "MONTH", ("month",), 1),
    ],
)
def test_command_text_preserves_conditions_and_page_semantics(mode, text, expected, count):
    query, actual_count = parse_command(mode, text)
    assert actual_count == count and query.mode == mode
    if mode == "auto":
        assert (query.tag,) == expected
    elif mode == "artwork":
        assert (query.targets[0].illust_id, query.targets[0].page) == expected
    else:
        assert (query.ranking_mode,) == expected


@pytest.mark.parametrize(
    "mode,text",
    [
        ("auto", "白子 0"),
        ("auto", "名" * 49),
        ("artwork", ""),
        ("artwork", "https://example.com/artworks/42"),
        ("artwork", "https://["),
        ("artwork", "42 0"),
        ("artwork", "42 1 2"),
        ("ranking", ""),
        ("ranking", "热门 2"),
        ("ranking", "周 -1"),
    ],
)
def test_invalid_command_arguments_are_rejected_before_execution(mode, text):
    with pytest.raises(QueryError):
        parse_command(mode, text)


def test_native_commands_register_greedy_queries():
    found = {}
    for handler in star_handlers_registry.get_handlers_by_event_type(EventType.AdapterMessageEvent):
        if "astrbot_plugin_get_px" not in str(handler.handler_module_path):
            continue
        if handler.handler_name not in {"cmd_p", "cmd_pd", "cmd_pr"}:
            continue
        command = next(f for f in handler.event_filters if isinstance(f, CommandFilter))
        found[handler.handler_name] = command.get_complete_command_names()
        assert command.handler_params["query"] is GreedyStr
        params = command.validate_and_convert_params(["白子", "蔚蓝档案", "2"], command.handler_params)
        assert params["query"] == "白子 蔚蓝档案 2"
    assert found == {"cmd_p": ["p"], "cmd_pd": ["pd"], "cmd_pr": ["pr"]}


@pytest.mark.parametrize(
    "args,size,expected",
    [
        ({}, (None, 0), True),
        ({"orientation": "landscape"}, (1200, 800), True),
        ({"orientation": "landscape"}, (800, 800), False),
        ({"orientation": "portrait"}, (800, 1200), True),
        ({"orientation": "portrait"}, (1200, 800), False),
        ({"orientation": "square"}, (800, 800), True),
        ({"orientation": "square"}, (801, 800), False),
        ({"aspect_ratio": 0.75, "ratio_tolerance": 0.15}, (600, 1000), True),
        ({"aspect_ratio": 0.75, "ratio_tolerance": 0.15}, (900, 1000), True),
        ({"aspect_ratio": 0.75, "ratio_tolerance": 0.15}, (901, 1000), False),
        ({"aspect_ratio": 0.75, "ratio_tolerance": 0}, (750, 1000), True),
        ({"aspect_ratio": 0.75, "ratio_tolerance": 0}, (751, 1000), False),
        ({"orientation": "landscape", "aspect_ratio": 0.75}, (750, 1000), False),
        ({"min_width": 1000, "min_height": 1500}, (1000, 1500), True),
        ({"min_width": 1000, "min_height": 1500}, (999, 1500), False),
        ({"min_width": 1000, "min_height": 1500}, (1000, 1499), False),
        ({"orientation": "portrait"}, (None, 1500), False),
        ({"orientation": "portrait"}, (True, 1500), False),
        ({"orientation": "portrait"}, (0, 1500), False),
    ],
)
def test_dimension_constraints(args, size, expected):
    assert ImageSelection.from_args(args).matches_dimensions(*size) is expected


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [True, False])
async def test_tool_registration_and_owned_cleanup(plugin, enabled):
    plugin.config["checkin_basic"]["checkin_enabled"] = enabled
    service = ImageToolService(plugin)
    tools = plugin.context.get_llm_tool_manager().func_list
    unrelated = object()
    tools.append(unrelated)
    service.register()
    expected = ["get_px_image", "get_px_context", "get_px_artworks", "get_px_users"]
    if enabled:
        expected += ["get_px_checkin_info", "get_px_checkin"]
    assert [tool.name for tool in tools[1:]] == expected
    assert all(tool.handler_module_path == type(plugin).__module__ for tool in tools[1:])
    await service.close()
    assert tools == [unrelated]
    assert all(not tool.active for tool in service.tools)


@pytest.mark.asyncio
async def test_reentrant_task_lives_until_outer_call_exits(service):
    task = asyncio.current_task()
    with service._track_call():
        with pytest.raises(ValueError):
            with service._track_call():
                assert service._calls == {task}
                raise ValueError()
        assert service._calls == {task}
    assert not service._calls


@pytest.mark.asyncio
async def test_distinct_tasks_share_event_limit_and_repeat_is_idempotent(
    plugin, service, tool_context, sender, store, illust_factory
):
    plugin.config["pixiv_source"]["max_count"] = 2
    plugin.client.query_page.side_effect = [PixivPage([illust_factory(i)]) for i in (1, 2)]

    async def search(tag, count=1):
        return await service.image(tool_context, {"mode": "search", "tag": tag, "count": count})

    first, second, third = await asyncio.gather(*(search(tag) for tag in ("a", "b", "c")))
    assert first["delivery"] == second["delivery"] == {"confirmed": 1}
    assert third["count_limits"] == ["event_limit"] and not third["delivery"]
    assert (await search("a", 2))["duplicate_call"]
    assert sender.await_count == 2
    assert (await store.find_profile("10001")).coins == 60


@pytest.mark.asyncio
async def test_context_reports_book_balance_and_affordability_without_reserving(
    plugin, service, store, tool_context, sender
):
    hold = await store.acquire_image_hold(
        user_id="10001", unit_cost=20, requested_count=3, allow_partial=False
    )
    state = await service.get_context(tool_context, {})
    assert state["checkin_enabled"] and state["charging"] and state["unit_cost"] == 20
    assert state["balance"] == 100 and state["affordable_count"] == 2
    assert "预留" in state["guidance"] and "繁忙" in state["guidance"]
    busy = await service.image(tool_context, {})
    assert "正在执行" in busy["message"] and not busy["delivery"]
    assert busy["effective_count"] == 0 and not busy["retry_allowed"]
    assert "未发送图片" in busy["guidance"]
    assert "不要重试" in busy["guidance"] and "代为签到" in busy["guidance"]
    sender.assert_not_awaited()
    assert await store.get_balance_snapshot("10001") == (100, 60)
    await store.release_image_hold(user_id="10001", owner=hold.owner)
    assert (await service.image(tool_context, {}))["duplicate_call"]
    sender.assert_not_awaited()
    assert (await service.get_context(tool_context, {}))["affordable_count"] == 5

    store.get_balance_snapshot = AsyncMock(side_effect=AssertionError)
    store.acquire_image_hold = AsyncMock(side_effect=AssertionError)

    async def assert_free(*, checkin_enabled):
        free = await service.get_context(tool_context, {})
        assert free["checkin_enabled"] is checkin_enabled
        assert not free["charging"] and free["unit_cost"] == 0
        assert free["balance"] is free["affordable_count"] is None

    plugin.config["checkin_basic"]["checkin_enabled"] = False
    await assert_free(checkin_enabled=False)
    plugin.config["checkin_basic"]["checkin_enabled"] = True
    plugin.config["pixiv_source"]["p_coin_cost"] = 0
    await assert_free(checkin_enabled=True)
    plugin.config["pixiv_source"]["p_coin_cost"] = 20
    await plugin.safety_service.save_group(
        {
            "name": "关闭签到",
            "sessions": [tool_context.context.event.unified_msg_origin],
            "checkin_enabled": False,
        }
    )
    await assert_free(checkin_enabled=False)
    store.get_balance_snapshot.assert_not_awaited()
    store.acquire_image_hold.assert_not_awaited()


@pytest.mark.asyncio
async def test_unknown_settlement_does_not_retry_or_leak_budget(
    service, store, tool_context, sender
):
    store.settle_image_hold = AsyncMock(side_effect=OSError("unavailable"))
    result = await service.image(tool_context, {})
    assert result["settlement"] == "unknown" and not result["retry_allowed"]
    assert "核对" in result["message"]
    assert (await service.image(tool_context, {}))["duplicate_call"]
    sender.assert_awaited_once()
    store.settle_image_hold.assert_awaited_once()
    assert await store.get_balance_snapshot("10001") == (100, 0)


@pytest.mark.asyncio
async def test_affordable_count_and_notice_are_not_replayed(
    plugin, service, tool_context, store, sender, event_factory
):
    await store.spend_coins(user_id="10001", cost=55)
    result = await service.image(tool_context, {"count": 3})
    repeat = await service.image(tool_context, {"count": 2})
    assert result["effective_count"] == 2 and result["count_limits"] == ["balance"]
    assert result["notice"] and not repeat["notice"] and repeat["duplicate_call"]
    assert "cost" not in result and "balance" not in result
    assert result["settlement"] == "completed" and sender.await_count == 2
    assert (await store.find_profile("10001")).coins == 5
    tool_context.context.event.send.assert_not_awaited()

    # 余额不足与读库失败均不鼓励模型重试或代签，同消息重复调用直接复用拒绝结果。
    low_ctx = type(tool_context)(
        context=type(tool_context.context)(event=event_factory()),
        tool_call_timeout=tool_context.tool_call_timeout,
    )
    denied = await service.image(low_ctx, {"tag": "cat", "count": 1})
    assert denied["effective_count"] == 0 and not denied["retry_allowed"]
    assert "代为签到" in denied["guidance"]
    assert (await service.image(low_ctx, {"tag": "cat", "count": 1}))["duplicate_call"]

    store.acquire_image_hold = AsyncMock(side_effect=OSError("db down"))
    failed = await service.image(low_ctx, {"tag": "dog", "count": 1})
    assert failed["effective_count"] == 0 and not failed["retry_allowed"]
    assert "代为签到" in failed["guidance"]


@pytest.mark.asyncio
async def test_query_deadline_cannot_be_renewed_by_new_tag(plugin, service, tool_context):
    await service.query(tool_context, "artworks", {"mode": "search", "tag": "a"})
    state = EventRequests.for_event(tool_context.context.event, 5, 60)
    state.query_deadline = time.monotonic() - 1
    result = await service.query(tool_context, "artworks", {"mode": "search", "tag": "b"})
    assert result["status"] == "budget_exhausted"
    plugin.client.query_page.assert_awaited_once()


@pytest.mark.asyncio
async def test_public_cursor_buffers_results_and_stats_without_writes(
    plugin, service, tool_context, sender, image_index, store, illust_factory
):
    stats = service.discovery.stats_client
    stats.fetch = AsyncMock(return_value={"total_likes": 12, "total_bookmarks": 30, "total_view": 200})
    query = {"mode": "ranking", "limit": 2}
    plain = await service.query(tool_context, "artworks", query)
    assert "total_likes" not in plain["records"][0]
    stats.fetch.assert_not_awaited()
    plugin.client.query_page.side_effect = [
        PixivPage([illust_factory(i) for i in (1, 2, 3)], {"offset": 3}),
        PixivPage([illust_factory(i) for i in (3, 4)]),
    ]
    result = await service.query(tool_context, "artworks", {**query, "include_stats": True})
    cursor = {"cursor": result["pagination"]["next_cursor"]}
    second = await service.query(tool_context, "artworks", cursor)
    assert [r["id"] for r in result["records"] + second["records"]] == ["1", "2", "3", "4"]
    assert all(r["total_likes"] == 12 for r in second["records"])
    assert await service.query(tool_context, "artworks", cursor) == second
    assert stats.fetch.await_count == 4
    assert (await store.find_profile("10001")).coins == 100
    plugin.downloader.download_for_send.assert_not_awaited()
    sender.assert_not_awaited()
    conn = image_index._get_conn()
    assert conn.execute("SELECT COUNT(*) FROM image_usage").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM source_page_cursor").fetchone()[0] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["session", "account", "policy", "kind", "expired"])
async def test_cursor_bound_to_origin_and_current_rules(plugin, service, tool_context, change):
    first = await service.query(tool_context, "artworks", {"mode": "ranking", "limit": 1})
    token = first["pagination"]["next_cursor"]
    if change == "session":
        tool_context.context.event.unified_msg_origin = "other:GroupMessage:100"
    elif change == "account":
        plugin.config["pixiv_source"]["pixiv_refresh_token"] = "changed"
    elif change == "policy":
        plugin.config["content_dedupe"]["global_safety_terms"] = ["new"]
    elif change == "expired":
        service.discovery.cursors[token].expires = 0
    kind = "users" if change == "kind" else "artworks"
    assert (await service.query(tool_context, kind, {"cursor": token}))["status"] == "cursor_invalid"


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["missing", "filtered", "busy", "bad_page"])
async def test_explicit_target_never_substituted(
    reason, plugin, service, tool_context, sender, image_index, store, illust_factory
):
    args = {"mode": "artwork", "targets": [{"artwork": "1"}]}
    if reason == "missing":
        plugin.client.public_detail = AsyncMock(return_value=None)
    elif reason == "filtered":
        plugin.client.public_detail = AsyncMock(return_value=illust_factory(1, x_restrict=1))
    elif reason == "busy":
        scope = event_scope(tool_context.context.event)
        assert await image_index.claim_usage(scope=scope, illust_id="1", feature="normal_pending")
    else:
        args["targets"][0]["page"] = 2
    result = await service.image(tool_context, args)
    assert not result["delivery"]
    plugin.client.query_page.assert_not_awaited()
    plugin.downloader.download_for_send.assert_not_awaited()
    sender.assert_not_awaited()
    assert (await store.find_profile("10001")).coins == 100


@pytest.mark.asyncio
async def test_recent_reply_checks_policy_and_excludes_checkin_messages(
    plugin, service, tool_context, event_factory
):
    event = tool_context.context.event
    records = [
        {
            "index": i,
            "id": str(i),
            "page": 1,
            "title": "作品",
            "author": {"id": "12", "name": "Alice"},
            "tags": [tag],
            "source": "pixiv",
        }
        for i, tag in enumerate(["safe", "blocked", "safe"], 1)
    ]
    recent = plugin.recent_artworks
    recent.record(
        event.unified_msg_origin,
        records,
        message_ids=("batch",),
        safety_identity=ContentSafetyPolicy().cache_identity(),
    )
    recent.record_excluded_message(event.unified_msg_origin, "card")
    plugin.config["content_dedupe"].update(
        global_blacklisted_illust_ids=["1"], global_safety_terms=["blocked"]
    )

    async def reply(identity, text=""):
        message = type("Reply", (), {"id": identity, "text": text})()
        tool_context.context.event = event_factory(message=[message])
        return await service.query(tool_context, "artworks", {"mode": "recent"})

    result = await reply("batch")
    assert result["matched_by"] == "reply_message_id"
    assert [item["id"] for item in result["artworks"]] == ["3"]
    for identity in ("card", "unrelated"):
        assert (await reply(identity))["status"] == "empty"

    uncached = await reply("old", "🎨 作品12 (ID: 12)")
    assert uncached["matched_by"] == "reply_text_id"
    artwork, = uncached["artworks"]
    assert artwork["id"] == "12" and artwork["author"]["name"] == "Alice"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status,delivery",
    [
        ("completed_with_notice", None),
        ("error", None),
        ("ok", DeliveryStatus.CONFIRMED),
        ("delivery_unknown", DeliveryStatus.UNKNOWN),
        ("delivery_unknown", DeliveryStatus.TIMED_OUT),
    ],
)
async def test_do_checkin_uses_outcome_not_nickname(
    plugin, service, tool_context, store, status, delivery
):
    profile = await store.find_profile("10001")
    outcome = CheckinOutcome(status, "昵称叫签到失败", delivery, profile if status != "error" else None)
    plugin.services.checkin_service.run_checkin = AsyncMock(return_value=outcome)
    result = await service.do_checkin(tool_context, {})
    assert result["status"] == status and result["message"] == outcome.message
    assert result.get("delivery_status") == (delivery.value if delivery else None)
    assert ("summary" in result) == (status != "error")
    assert (await service.do_checkin(tool_context, {}))["status"] == "duplicate_call"
    plugin.services.checkin_service.run_checkin.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("requested,effective", [(1, 1), (5, 2)])
async def test_file_dimensions_and_size_limit_enforced_before_delivery(
    plugin, service, tool_context, image_index, sender, store, requested, effective
):
    plugin.config["pixiv_source"]["auto_downgrade_original_mb"] = 2
    # 上游标注宽 800，实际下载宽 80；两次筛选都必须通过才能计费。
    args = {
        "mode": "artwork",
        "targets": [{"artwork": "1"}],
        "min_width": 100,
        "max_size_mib": requested,
    }
    result = await service.image(tool_context, args)
    assert not result["delivery"]
    options = plugin.downloader.download_for_send.await_args.kwargs
    assert options["size_limit_bytes"] == effective * 1024 * 1024
    assert not options["allow_quality_fallback"]
    assert plugin.config["pixiv_source"]["auto_downgrade_original_mb"] == 2
    assert not await image_index.get_used_illust_ids(event_scope(tool_context.context.event))
    sender.assert_not_awaited()
    assert (await store.find_profile("10001")).coins == 100


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "outcome,expected",
    [
        (
            CalendarOutcome("ok", "2026-06", "已生成并发送签到日历图。"),
            {"status": "ok", "month": "2026-06", "message": "已生成并发送签到日历图。"},
        ),
        (
            CalendarOutcome("invalid_request", "2026-13", "月份格式应为 YYYY-MM"),
            {"status": "error", "message": "月份格式应为 YYYY-MM"},
        ),
        (
            CalendarOutcome("disabled", "", "当前会话未开启签到功能"),
            {"status": "disabled", "enabled": False, "message": "当前会话未开启签到功能"},
        ),
    ],
)
async def test_checkin_calendar_consumes_calendar_outcome(
    plugin, service, tool_context, outcome, expected
):
    assert not hasattr(service, "_extract_result_texts")
    builder = AsyncMock(return_value=outcome)
    plugin.services.checkin_commands.build_and_send_calendar = builder
    month = outcome.month or "2026-06"
    result = await service.checkin_calendar(tool_context, {"month": month})
    assert result == expected
    builder.assert_awaited_once_with(tool_context.context.event, month)
    assert (await service.checkin_calendar(tool_context, {"month": month}))["status"] == "duplicate_call"
