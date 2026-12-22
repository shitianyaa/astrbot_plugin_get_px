import json
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from astrbot_plugin_get_px.checkin.store import CheckinStore  # noqa: E402
from astrbot_plugin_get_px.group_safety import SessionSafetyService  # noqa: E402
from astrbot_plugin_get_px.main import GetPxPlugin  # noqa: E402
from astrbot_plugin_get_px.pixiv.catalog import CandidateStream  # noqa: E402
from astrbot_plugin_get_px.pixiv.client import PixivPage  # noqa: E402
from astrbot_plugin_get_px.pixiv.query import ArtworkQuery  # noqa: E402
from astrbot_plugin_get_px.pixiv.recent import RecentArtworkStore  # noqa: E402
from astrbot_plugin_get_px.pixiv.safety import ContentSafetyPolicy  # noqa: E402
from astrbot_plugin_get_px.plugin_api.settings import load_schema, settings_snapshot  # noqa: E402
from astrbot_plugin_get_px.tools.service import ImageToolService  # noqa: E402


class _Config(dict):
    def save_config(self):
        return None


def _make_plugin(tmp_path, *, checkin_enabled=True, groups=None):
    config = _Config(
        pixiv_source={"p_coin_cost": 20, "max_count": 5, "pixiv_refresh_token": "tok"},
        content_dedupe={
            "filter_manga": True,
            "global_safety_terms": [],
            "keyword_match_mode": "宽松",
            "global_blacklisted_illust_ids": [],
            "safety_groups": groups or [],
            "safety_rules_version": 1,
        },
        checkin_omnidraw={"checkin_omnidraw_link_enabled": False},
        checkin_basic={"checkin_enabled": checkin_enabled, "checkin_bot_name": "neko"},
        checkin_shop={"checkin_background_refresh_cost": 100, "checkin_theme_cost": 1500},
        runtime={"rate_limit_seconds": 0},
    )
    plugin = object.__new__(GetPxPlugin)
    plugin.config = config
    plugin.context = SimpleNamespace(
        add_llm_tools=MagicMock(),
        get_llm_tool_manager=lambda: SimpleNamespace(func_list=[]),
        get_all_providers=lambda: [],
    )
    plugin.safety_service = SessionSafetyService(config)
    plugin.checkin_store = CheckinStore(tmp_path)
    plugin.recent_artworks = RecentArtworkStore()
    plugin.client = None
    plugin.lolicon_client = None
    plugin.image_index = None
    plugin._last_request = {}
    plugin._checkin_flow_locks = {}
    return plugin


def _make_event(*, umo="bot:GroupMessage:100", user_id="u1", group_id="100", message=None):
    extras: dict = {}
    return SimpleNamespace(
        unified_msg_origin=umo,
        get_sender_id=lambda: user_id,
        get_sender_name=lambda: "测试用户",
        get_group_id=lambda: group_id,
        get_self_id=lambda: "999",
        get_platform_name=lambda: "aiocqhttp",
        plain_result=lambda text: SimpleNamespace(chain=[SimpleNamespace(text=text)]),
        chain_result=lambda chain: SimpleNamespace(chain=chain),
        get_extra=lambda key, default=None: extras.get(key, default),
        set_extra=lambda key, value: extras.__setitem__(key, value),
        send=AsyncMock(),
        stop_event=MagicMock(),
        message_obj=SimpleNamespace(message=message or [], group_name="测试群"),
    )


def _ctx(event):
    return SimpleNamespace(context=SimpleNamespace(event=event), tool_call_timeout=60.0)


def test_schema_checkin_default_false_and_conditions():
    schema = load_schema()
    basic = schema["checkin_basic"]["items"]
    assert basic["checkin_enabled"]["default"] is False
    for key in ("checkin_bot_name", "checkin_coin_min", "checkin_coin_max", "affection", "streak", "card", "greeting"):
        assert basic[key]["condition"] == {"checkin_enabled": True}
    omni = schema["checkin_omnidraw"]["items"]
    for key in ("checkin_omnidraw_quota_cost", "checkin_omnidraw_quota_default", "checkin_omnidraw_quota_daily_max"):
        assert omni[key]["condition"] == {"checkin_omnidraw_link_enabled": True}
    group_items = schema["content_dedupe"]["items"]["safety_groups"]["templates"]["safety_group"]["items"]
    assert group_items["checkin_enabled"]["default"] is True


def test_settings_snapshot_propagates_conditions_and_cross_group_conditions(tmp_path):
    plugin = _make_plugin(tmp_path, checkin_enabled=False)
    snap = settings_snapshot(plugin)
    by_group = {group["key"]: group for group in snap["groups"]}
    assert by_group["checkin_shop"]["condition"] == {"checkin_enabled": True}
    assert by_group["checkin_omnidraw"]["condition"] == {"checkin_enabled": True}
    pixiv_fields = {f["key"]: f for f in by_group["pixiv_source"]["fields"]}
    assert pixiv_fields["p_coin_cost"]["condition"] == {"checkin_enabled": True}
    basic_fields = {f["key"]: f for f in by_group["checkin_basic"]["fields"]}
    assert "condition" not in basic_fields["checkin_enabled"]
    assert basic_fields["checkin_bot_name"]["condition"] == {"checkin_enabled": True}
    assert basic_fields["checkin_background_tag"]["condition"] == {
        "checkin_enabled": True,
        "checkin_background_mode": "pixiv_daily",
    }
    assert basic_fields["checkin_ai_greeting_prompt"]["condition"] == {
        "checkin_enabled": True,
        "checkin_greeting_mode": "ai",
    }


@pytest.mark.asyncio
async def test_special_group_checkin_toggle_and_global_override(tmp_path):
    groups = [
        {
            "group_id": "g1",
            "name": "禁签群",
            "sessions": ["bot:GroupMessage:100"],
            "allow_r18": False,
            "checkin_enabled": False,
            "custom_terms": [],
        },
        {
            "group_id": "g2",
            "name": "可签群",
            "sessions": ["bot:GroupMessage:200"],
            "allow_r18": True,
            "checkin_enabled": True,
            "custom_terms": [],
        },
    ]
    plugin = _make_plugin(tmp_path, checkin_enabled=True, groups=groups)
    ev_off = _make_event(umo="bot:GroupMessage:100", group_id="100")
    ev_on = _make_event(umo="bot:GroupMessage:200", group_id="200")
    ev_ungrouped = _make_event(umo="bot:GroupMessage:300", group_id="300")

    assert await plugin._is_checkin_enabled_for_event(ev_off) == (False, "当前会话未开启签到功能")
    assert await plugin._is_checkin_enabled_for_event(ev_on) == (True, "")
    assert await plugin._is_checkin_enabled_for_event(ev_ungrouped) == (True, "")

    # 关闭签到的会话在 get_px_context 中应免扣金币。
    svc = ImageToolService(plugin)
    ctx_off = await svc.get_context(_ctx(ev_off), {})
    assert ctx_off["checkin_enabled"] is False
    assert ctx_off["charging"] is False
    assert ctx_off["balance"] is None

    ctx_on = await svc.get_context(_ctx(ev_on), {})
    assert ctx_on["checkin_enabled"] is True
    assert ctx_on["charging"] is True
    assert ctx_on["unit_cost"] == 20

    # 全局签到关闭时，所有分组（含开启签到的分组）一律关闭。
    plugin.config["checkin_basic"]["checkin_enabled"] = False
    assert await plugin._is_checkin_enabled_for_event(ev_on) == (False, "签到功能已关闭")
    assert await plugin._is_checkin_enabled_for_event(ev_ungrouped) == (False, "签到功能已关闭")


@pytest.mark.asyncio
async def test_checkin_and_shop_tools_readonly_and_disabled_guard(tmp_path):
    # 全局关闭时仅注册 4 个取图/查询工具，不注册签到工具
    plugin_off = _make_plugin(tmp_path, checkin_enabled=False)
    svc_off = ImageToolService(plugin_off)
    svc_off.register()
    assert {tool.name for tool in svc_off.tools} == {
        "get_px_image",
        "get_px_context",
        "get_px_artworks",
        "get_px_users",
    }

    # 全局开启时额外注册 2 个签到工具（共 6 个）
    plugin = _make_plugin(tmp_path, checkin_enabled=True)
    svc = ImageToolService(plugin)
    svc.register()
    assert {tool.name for tool in svc.tools} == {
        "get_px_image",
        "get_px_context",
        "get_px_artworks",
        "get_px_users",
        "get_px_checkin_info",
        "get_px_checkin",
    }

    ev = _make_event(umo="bot:GroupMessage:100", group_id="100")
    status = await svc.checkin_info(_ctx(ev), {"scope": "status"})
    assert status["status"] == "ok"
    assert status["profile_exists"] is False
    assert status["signed_today"] is False
    # 只读查询不自动建档
    assert await plugin.checkin_store.find_profile("u1") is None

    # 非 ranking scope 不接受额外参数
    assert (await svc.checkin_info(_ctx(ev), {"scope": "status", "limit": 5}))["status"] == "invalid_request"
    assert (await svc.checkin_info(_ctx(ev), {"scope": "unknown"}))["status"] == "invalid_request"

    catalog = await svc.checkin_info(_ctx(ev), {"scope": "shop"})
    assert catalog["status"] == "ok"
    assert catalog["theme_cost"] == 1500
    assert any(item["category"] == "theme" for item in catalog["items"])

    ranking = await svc.checkin_info(_ctx(ev), {"scope": "ranking", "ranking_type": "today"})
    assert ranking["status"] == "ok"
    assert ranking["entries"] == []

    # 私聊看排行返回 group_only
    ev_private = _make_event(umo="bot:FriendMessage:u1", group_id="")
    private_rank = await svc.checkin_info(_ctx(ev_private), {"scope": "ranking"})
    assert private_rank["status"] == "group_only"

    # checkin_action 参数校验
    assert (await svc.checkin_action(_ctx(ev), {"action": "checkin", "month": "2026-12"}))["status"] == "invalid_request"
    assert (await svc.checkin_action(_ctx(ev), {"action": "invalid"}))["status"] == "invalid_request"

    # 全局关闭时全部返回 disabled
    plugin.config["checkin_basic"]["checkin_enabled"] = False
    assert (await svc.checkin_info(_ctx(ev), {"scope": "status"}))["status"] == "disabled"
    assert (await svc.checkin_action(_ctx(ev), {}))["status"] == "disabled"
    assert (await svc.checkin_action(_ctx(ev), {"action": "calendar"}))["status"] == "disabled"


@pytest.mark.asyncio
async def test_author_seed_prefers_other_pages_then_similar_tag_artworks(tmp_path):
    plugin = _make_plugin(tmp_path, checkin_enabled=False)
    seed_detail = {
        "id": 153545823,
        "title": "アズサ シャワー室",
        "user": {"id": 574611, "name": "おせろ"},
        "page_count": 3,
        "width": 896,
        "height": 1152,
        "type": "illust",
        "visible": True,
        "restrict": 0,
        "x_restrict": 0,
        "tags": [{"name": "BlueArchive"}, {"name": "白洲アズサ"}, {"name": "R-15"}],
        "meta_pages": [
            {"image_urls": {"original": "https://i.pximg.net/p0.jpg", "large": "https://i.pximg.net/p0_l.jpg"}},
            {"image_urls": {"original": "https://i.pximg.net/p1.jpg", "large": "https://i.pximg.net/p1_l.jpg"}},
            {"image_urls": {"original": "https://i.pximg.net/p2.jpg", "large": "https://i.pximg.net/p2_l.jpg"}},
        ],
    }
    author_items = [
        {
            "id": 153546102,
            "title": "Blue Butterfly",
            "user": {"id": 574611, "name": "おせろ"},
            "page_count": 1,
            "width": 1000,
            "height": 1000,
            "type": "illust",
            "visible": True,
            "restrict": 0,
            "x_restrict": 0,
            "tags": [{"name": "女の子"}, {"name": "エルフ"}],
        },
        seed_detail,
        {
            "id": 153527032,
            "title": "アズサと遊ぼう",
            "user": {"id": 574611, "name": "おせろ"},
            "page_count": 2,
            "width": 896,
            "height": 1152,
            "type": "illust",
            "visible": True,
            "restrict": 0,
            "x_restrict": 0,
            "tags": [{"name": "BlueArchive"}, {"name": "白洲アズサ"}, {"name": "水着"}],
        },
    ]
    plugin.client = SimpleNamespace(
        public_detail=AsyncMock(return_value=seed_detail),
        query_page=AsyncMock(return_value=PixivPage(author_items, None)),
    )
    query = ArtworkQuery.from_args(
        {"mode": "author", "seed_artwork": "153545823", "seed_page": 1}
    )
    stream = CandidateStream(
        plugin=plugin,
        event=_make_event(),
        query=query,
        policy=ContentSafetyPolicy(),
        delivery=True,
    )
    first_batch = await stream.next_batch()
    assert [(item["pid"], item["_page"]) for item in first_batch] == [
        ("153545823", 2),
        ("153545823", 3),
    ]
    second_batch = await stream.next_batch()
    # 排除原作品 153545823，且同角色白洲梓 153527032 排在 Blue Butterfly 153546102 前面
    assert [str(item["id"]) for item in second_batch] == ["153527032", "153546102"]


@pytest.mark.asyncio
async def test_recent_artworks_reply_lookup_and_no_checkin_pollution(tmp_path):
    plugin = _make_plugin(tmp_path, checkin_enabled=False)
    plugin.recent_artworks.record(
        "bot:GroupMessage:100",
        [
            {
                "index": 1,
                "id": "153545823",
                "page": 1,
                "page_count": 3,
                "title": "アズサ シャワー室",
                "author": {"id": "574611", "name": "おせろ"},
                "tags": ["BlueArchive", "白洲アズサ"],
                "source": "pixiv",
            }
        ],
        message_ids=("msg-42",),
    )
    svc = ImageToolService(plugin)
    Reply = type("Reply", (), {})
    reply = Reply()
    reply.id = "msg-42"
    reply.text = "🎨 アズサ シャワー室 (ID: 153545823)"
    ev_reply = _make_event(umo="bot:GroupMessage:100", message=[reply])
    res = await svc.query(_ctx(ev_reply), "artworks", {"mode": "recent"})
    assert res["status"] == "ok"
    assert res["matched_by"] == "reply_message_id"
    assert res["artworks"][0]["author"]["id"] == "574611"

    # mode=recent 不接受无关查询参数
    bad = await svc.query(_ctx(ev_reply), "artworks", {"mode": "recent", "tag": "miku"})
    assert bad["status"] == "invalid_request"

    # 仅文本引用（无缓存 message_id）也能通过 ID 命中并补全
    reply2 = Reply()
    reply2.id = "other-msg"
    reply2.text = "🎨 アズサ シャワー室 (ID: 153545823)"
    ev_text_reply = _make_event(umo="bot:GroupMessage:100", message=[reply2])
    res2 = await svc.recent_artworks(_ctx(ev_text_reply), {})
    assert res2["status"] == "ok"
    assert res2["matched_by"] == "reply_text_id"
    assert res2["artworks"][0]["id"] == "153545823"

    # 未发过图的会话为空
    ev_empty = _make_event(umo="bot:GroupMessage:999")
    res_empty = await svc.recent_artworks(_ctx(ev_empty), {})
    assert res_empty["status"] == "empty"


@pytest.mark.asyncio
async def test_recent_artworks_excludes_checkin_cards_and_aggregates_single_batches(tmp_path):
    plugin = _make_plugin(tmp_path, checkin_enabled=False)
    for idx, (pid, mid) in enumerate((("1001", "m1"), ("1002", "m2"), ("1003", "m3")), start=1):
        plugin.recent_artworks.record(
            "bot:GroupMessage:100",
            [
                {
                    "index": idx,
                    "id": pid,
                    "page": 1,
                    "title": f"图{idx}",
                    "author": {"id": "77", "name": "画师"},
                    "tags": ["BlueArchive"],
                    "source": "pixiv",
                }
            ],
            message_ids=(mid,),
        )
    plugin.recent_artworks.record_excluded_message("bot:GroupMessage:100", "checkin-msg-1")
    svc = ImageToolService(plugin)
    Reply = type("Reply", (), {})

    # 1. 引用签到卡文案不得命中，也不得回落到本会话最近普通发图
    r_checkin_text = Reply()
    r_checkin_text.id = "unknown-checkin-msg"
    r_checkin_text.text = "背景：朝霞 / 某画师 (ID: 999999)"
    res_checkin_text = await svc.recent_artworks(
        _ctx(_make_event(umo="bot:GroupMessage:100", message=[r_checkin_text])), {}
    )
    assert res_checkin_text["status"] == "empty"
    assert res_checkin_text["artworks"] == []

    # 2. 引用已记录的签到卡 message_id 不得回落到普通发图
    r_checkin_id = Reply()
    r_checkin_id.id = "checkin-msg-1"
    r_checkin_id.text = ""
    res_checkin_id = await svc.recent_artworks(
        _ctx(_make_event(umo="bot:GroupMessage:100", message=[r_checkin_id])), {}
    )
    assert res_checkin_id["status"] == "empty"

    # 3. 单张直发 3 张图后未引用直接查 recent_artworks 应聚合 3 张并按 1..3 编号
    res_all = await svc.recent_artworks(
        _ctx(_make_event(umo="bot:GroupMessage:100")), {"limit": 5}
    )
    assert res_all["status"] == "ok"
    assert res_all["matched_by"] == "recent_session"
    assert [(item["index"], item["id"]) for item in res_all["artworks"]] == [
        (1, "1001"),
        (2, "1002"),
        (3, "1003"),
    ]

    # 4. 引用单张（第 3 张）时返回的 index 应归一化为 1
    r_single = Reply()
    r_single.id = "m3"
    r_single.text = ""
    res_single = await svc.recent_artworks(
        _ctx(_make_event(umo="bot:GroupMessage:100", message=[r_single])), {}
    )
    assert res_single["matched_by"] == "reply_message_id"
    assert [(item["index"], item["id"]) for item in res_single["artworks"]] == [(1, "1003")]


@pytest.mark.asyncio
async def test_recent_artworks_detail_lookup_applies_full_visibility_and_type_filter(tmp_path):
    plugin = _make_plugin(tmp_path, checkin_enabled=False)
    plugin.client = SimpleNamespace(
        public_detail=AsyncMock(
            side_effect=[
                {
                    "id": 2001,
                    "title": "动图",
                    "user": {"id": 10, "name": "a"},
                    "type": "ugoira",
                    "visible": True,
                    "restrict": 0,
                    "x_restrict": 0,
                    "tags": [],
                },
                {
                    "id": 2002,
                    "title": "漫画",
                    "user": {"id": 10, "name": "a"},
                    "type": "manga",
                    "visible": True,
                    "restrict": 0,
                    "x_restrict": 0,
                    "tags": [],
                },
                {
                    "id": 2003,
                    "title": "公开插画",
                    "user": {"id": 10, "name": "正常画师"},
                    "type": "illust",
                    "visible": True,
                    "restrict": 0,
                    "x_restrict": 0,
                    "page_count": 2,
                    "tags": [{"name": "BlueArchive"}],
                },
            ]
        )
    )
    svc = ImageToolService(plugin)
    Reply = type("Reply", (), {})
    reply = Reply()
    reply.id = "old-forward"
    reply.text = (
        "🎨 动图 (ID: 2001)\n"
        "🎨 漫画 (ID: 2002)\n"
        "🎨 公开插画 (ID: 2003)"
    )
    res = await svc.recent_artworks(
        _ctx(_make_event(umo="bot:GroupMessage:100", message=[reply])), {}
    )
    assert res["status"] == "ok"
    assert [(item["index"], item["id"], item["author"]["name"]) for item in res["artworks"]] == [
        (1, "2003", "正常画师")
    ]


@pytest.mark.asyncio
async def test_free_special_group_bypasses_paid_concurrency_lock(tmp_path):
    from astrbot_plugin_get_px.pixiv.query import QueryError

    groups = [
        {
            "group_id": "g_off",
            "name": "免签免币群",
            "sessions": ["bot:GroupMessage:100"],
            "allow_r18": False,
            "checkin_enabled": False,
            "custom_terms": [],
        },
        {
            "group_id": "g_on",
            "name": "收费群",
            "sessions": ["bot:GroupMessage:200"],
            "allow_r18": False,
            "checkin_enabled": True,
            "custom_terms": [],
        },
    ]
    plugin = _make_plugin(tmp_path, checkin_enabled=True, groups=groups)
    plugin._paid_image_users = {"u1"}
    ev_free = _make_event(umo="bot:GroupMessage:100", user_id="u1", group_id="100")
    ev_paid = _make_event(umo="bot:GroupMessage:200", user_id="u1", group_id="200")

    assert await plugin._is_charging_for_event(ev_free) is False
    assert await plugin._is_charging_for_event(ev_paid) is True

    # 收费群命中并发锁直接报 busy
    with pytest.raises(QueryError) as exc_info:
        await plugin._execute_search(ev_paid, "tag", "1")
    assert exc_info.value.code == "busy"

    # 免费特别分组不进入并发锁，可正常进入执行流程
    plugin._fetch_source_candidates = AsyncMock(return_value=([], 0, "lolicon:random"))
    result = await plugin._execute_search(ev_free, "tag", "1")
    assert result.message != ""


@pytest.mark.asyncio
async def test_do_checkin_error_semantics_and_calendar_month_dedupe_with_slotted_event(tmp_path):
    from astrbot_plugin_get_px.checkin.store import CheckinStore

    class SlottedEvent:
        __slots__ = ("unified_msg_origin", "_extras", "message_obj")

        def __init__(self):
            self.unified_msg_origin = "bot:GroupMessage:100"
            self._extras = {}
            self.message_obj = SimpleNamespace(message=[], group_name="测试群")

        def get_sender_id(self):
            return "u1"

        def get_sender_name(self):
            return "测试用户"

        def get_group_id(self):
            return "100"

        def get_platform_name(self):
            return "aiocqhttp"

        def get_extra(self, key, default=None):
            return self._extras.get(key, default)

        def set_extra(self, key, value):
            self._extras[key] = value

        def plain_result(self, text):
            return SimpleNamespace(chain=[SimpleNamespace(text=text)])

    plugin = _make_plugin(tmp_path, checkin_enabled=True)
    svc = ImageToolService(plugin)

    # 1. 数据库未初始化时 do_checkin 必须返回 error，而非 completed_with_notice
    plugin.checkin_store = None
    ev_err = SlottedEvent()
    err_res = await svc.do_checkin(_ctx(ev_err), {})
    assert err_res["status"] == "error"
    # 同消息再次调用被拦截（验证 __slots__ 事件用 get_extra/set_extra 正常）
    dup_res = await svc.do_checkin(_ctx(ev_err), {})
    assert dup_res["status"] == "duplicate_call"

    # 2. checkin_calendar 空月份与显式当月视为同月，防重入
    plugin.checkin_store = CheckinStore(tmp_path)

    async def fake_calendar(_event, _month=""):
        if False:
            yield None

    plugin._handle_checkin_calendar = fake_calendar
    ev_cal = SlottedEvent()
    first = await svc.checkin_calendar(_ctx(ev_cal), {})
    assert first["status"] == "ok"
    current_month = CheckinStore.today_key()[:7]
    second = await svc.checkin_calendar(_ctx(ev_cal), {"month": current_month})
    assert second["status"] == "duplicate_call"


def test_candidate_stream_clone_isolates_seed_containers(tmp_path):
    plugin = _make_plugin(tmp_path, checkin_enabled=False)
    stream = CandidateStream(
        plugin=plugin,
        event=_make_event(),
        query=ArtworkQuery.from_args({"mode": "author", "seed_artwork": "153545823"}),
        policy=ContentSafetyPolicy(),
    )
    stream._seed_tags.add("bluearchive")
    stream._seed_other_pages.append({"id": "153545823:1"})

    cloned = stream.clone()
    cloned._seed_tags.clear()
    cloned._seed_other_pages.clear()

    assert stream._seed_tags == {"bluearchive"}
    assert stream._seed_other_pages == [{"id": "153545823:1"}]


@pytest.mark.asyncio
async def test_unmatched_reply_does_not_fallback_to_recent_session(tmp_path):
    plugin = _make_plugin(tmp_path, checkin_enabled=False)
    plugin.recent_artworks.record(
        "bot:GroupMessage:100",
        [
            {
                "index": 1,
                "id": "1001",
                "page": 1,
                "title": "普通图",
                "author": {"id": "77", "name": "画师"},
                "tags": ["BlueArchive"],
                "source": "pixiv",
            }
        ],
        message_ids=("normal-1",),
    )
    svc = ImageToolService(plugin)
    Reply = type("Reply", (), {})
    # 引用未登记的消息（例如签到日历或外部图）时不得回落到普通发图记录
    unmatched_reply = Reply()
    unmatched_reply.id = "calendar-or-external-99"
    unmatched_reply.text = "2026年12月签到日历"
    res = await svc.query(
        _ctx(_make_event(umo="bot:GroupMessage:100", message=[unmatched_reply])),
        "artworks",
        {"mode": "recent"},
    )
    assert res["status"] == "empty"
    assert res["matched_by"] == "none"
    assert res["artworks"] == []


@pytest.mark.asyncio
async def test_recent_artworks_revalidates_cached_summaries_against_current_policy(tmp_path):
    plugin = _make_plugin(tmp_path, checkin_enabled=False)
    old_identity = ContentSafetyPolicy().cache_identity()
    plugin.recent_artworks.record(
        "bot:GroupMessage:100",
        [
            {
                "index": 1,
                "id": "3001",
                "page": 1,
                "title": "将被拉黑作品",
                "author": {"id": "10", "name": "a"},
                "tags": ["Safe"],
                "source": "pixiv",
            },
            {
                "index": 2,
                "id": "3002",
                "page": 1,
                "title": "将被屏蔽词命中",
                "author": {"id": "10", "name": "a"},
                "tags": ["ForbiddenTag"],
                "source": "pixiv",
            },
            {
                "index": 3,
                "id": "3003",
                "page": 1,
                "title": "正常作品",
                "author": {"id": "10", "name": "a"},
                "tags": ["BlueArchive"],
                "source": "pixiv",
            },
        ],
        message_ids=("batch-1",),
        safety_identity=old_identity,
    )
    # 管理员新增作品黑名单和屏蔽词
    plugin.config["content_dedupe"]["global_blacklisted_illust_ids"] = ["3001"]
    plugin.config["content_dedupe"]["global_safety_terms"] = ["ForbiddenTag"]
    # 3003 因策略变化需重验；返回安全插画
    plugin.client = SimpleNamespace(
        public_detail=AsyncMock(
            return_value={
                "id": 3003,
                "title": "正常作品",
                "user": {"id": 10, "name": "a"},
                "type": "illust",
                "visible": True,
                "restrict": 0,
                "x_restrict": 0,
                "tags": [{"name": "BlueArchive"}],
            }
        )
    )
    svc = ImageToolService(plugin)
    res = await svc.query(_ctx(_make_event(umo="bot:GroupMessage:100")), "artworks", {"mode": "recent"})
    assert res["status"] == "ok"
    assert [(item["index"], item["id"]) for item in res["artworks"]] == [(1, "3003")]


@pytest.mark.asyncio
async def test_recent_mode_enforces_rate_limit_only_for_upstream_detail_and_respects_deadline(tmp_path):
    import asyncio

    plugin = _make_plugin(tmp_path, checkin_enabled=False)
    plugin.config["runtime"]["rate_limit_seconds"] = 30
    plugin.recent_artworks.record(
        "bot:GroupMessage:100",
        [
            {
                "index": 1,
                "id": "4001",
                "page": 1,
                "title": "缓存作品",
                "author": {"id": "1", "name": "a"},
                "tags": ["Safe"],
                "source": "pixiv",
            }
        ],
        message_ids=("cached-1",),
    )
    plugin.client = SimpleNamespace(
        public_detail=AsyncMock(
            return_value={
                "id": 4002,
                "title": "新作品",
                "user": {"id": 1, "name": "a"},
                "type": "illust",
                "visible": True,
                "restrict": 0,
                "x_restrict": 0,
                "tags": [{"name": "Safe"}],
            }
        )
    )
    svc = ImageToolService(plugin)
    # 1. 纯本地缓存命中不触发限频，连续两次都返回 ok
    assert (await svc.query(_ctx(_make_event(umo="bot:GroupMessage:100")), "artworks", {"mode": "recent"}))["status"] == "ok"
    assert (await svc.query(_ctx(_make_event(umo="bot:GroupMessage:100")), "artworks", {"mode": "recent"}))["status"] == "ok"

    # 2. 需要联网补查详情时走公开查询限频：首次通过，第二次被 rate_limited 拦截
    Reply = type("Reply", (), {})
    r1 = Reply()
    r1.id = "u-1"
    r1.text = "🎨 新作品 (ID: 4002)"
    first = await svc.query(_ctx(_make_event(umo="bot:GroupMessage:100", message=[r1])), "artworks", {"mode": "recent"})
    assert first["status"] == "ok"
    second = await svc.query(_ctx(_make_event(umo="bot:GroupMessage:100", message=[r1])), "artworks", {"mode": "recent"})
    assert second["status"] == "rate_limited"

    # 3. 超出查询截止时间返回 budget_exhausted
    plugin.config["runtime"]["rate_limit_seconds"] = 0

    async def slow_detail(_pid):
        await asyncio.sleep(0.2)
        return None

    plugin.client.public_detail = slow_detail
    timeout_ctx = SimpleNamespace(
        context=SimpleNamespace(event=_make_event(umo="bot:GroupMessage:100", user_id="u2", message=[r1])),
        tool_call_timeout=0.02,
    )
    timed_out = await svc.query(timeout_ctx, "artworks", {"mode": "recent"})
    assert timed_out["status"] == "budget_exhausted"


@pytest.mark.asyncio
async def test_do_checkin_exact_error_match_and_delivery_unknown_reporting(tmp_path):
    plugin = _make_plugin(tmp_path, checkin_enabled=True)
    svc = ImageToolService(plugin)
    plugin._get_checkin_status_payload = AsyncMock(
        return_value={
            "status": "ok",
            "signed_today": True,
            "total_days": 1,
            "streak_days": 1,
            "coins": 50,
            "relationship_level": "陌生",
        }
    )

    # 1. 昵称包含“签到失败”的纯文本回退不能误判为 error
    async def nickname_fallback(_event):
        yield _event.plain_result("我叫签到失败 签到成功\n日期: 2026-12-22")

    plugin._handle_checkin = nickname_fallback
    ev_fb = _make_event()
    res_fb = await svc.do_checkin(_ctx(ev_fb), {})
    assert res_fb["status"] == "completed_with_notice"

    # 2. 送达状态 unknown/timed_out 且无文本输出时不得声称卡片已发送
    async def unknown_send(event):
        event.set_extra("get_px_checkin_delivery", "unknown")
        if False:
            yield None

    plugin._handle_checkin = unknown_send
    ev_unk = _make_event()
    res_unk = await svc.do_checkin(_ctx(ev_unk), {})
    assert res_unk["status"] == "delivery_unknown"
    assert res_unk["delivery_status"] == "unknown"
    assert "未确认" in res_unk["message"]

    # 3. 明确 confirmed 才返回已发送卡片
    async def confirmed_send(event):
        event.set_extra("get_px_checkin_delivery", "confirmed")
        if False:
            yield None

    plugin._handle_checkin = confirmed_send
    ev_ok = _make_event()
    res_ok = await svc.do_checkin(_ctx(ev_ok), {})
    assert res_ok["status"] == "ok"
    assert res_ok["delivery_status"] == "confirmed"
    assert "发送签到卡" in res_ok["message"]

    # 4. 真实错误文案仍精确判定为 error
    async def init_error(event):
        yield event.plain_result("签到数据尚未初始化，请稍后再试")

    plugin._handle_checkin = init_error
    plugin._get_checkin_status_payload = AsyncMock(return_value={"status": "error", "signed_today": False})
    ev_err = _make_event()
    res_err = await svc.do_checkin(_ctx(ev_err), {})
    assert res_err["status"] == "error"
