"""卡片资源、背景占用、渲染缓存和日历。"""

import asyncio
import base64
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

from PIL import Image
import pytest
import pytest_asyncio

from astrbot_plugin_get_px.checkin import CheckinStore
from astrbot_plugin_get_px.checkin.cache import CheckinCardCache
from astrbot_plugin_get_px.checkin.calendar import (
    build_checkin_calendar_data,
    get_checkin_calendar_template,
)
from astrbot_plugin_get_px.checkin.card import CardBackground, get_checkin_card_template
from astrbot_plugin_get_px.checkin.content import GreetingContext
from astrbot_plugin_get_px.checkin.greeting import (
    CheckinGreetingGenerator,
    DEFAULT_CHECKIN_GREETING_PROMPT,
)
from astrbot_plugin_get_px.checkin.holiday import HolidayCalendar
from astrbot_plugin_get_px.checkin.themes import CHECKIN_THEMES
from astrbot_plugin_get_px.pixiv.client import PixivPage
from astrbot_plugin_get_px.pixiv.delivery import DeliveryStatus
from astrbot_plugin_get_px.pixiv.usage import usage_id

ROOT = Path(__file__).resolve().parents[1]


def jpeg(path, size=(960, 540)):
    Image.new("RGB", size, "navy").save(path)
    return path


@pytest_asyncio.fixture
async def signed(store):
    return await store.checkin(user_id="10001", username="Alice", bot_name="neko")


@pytest.mark.parametrize("theme", [*CHECKIN_THEMES, "calendar"])
def test_self_contained_css_and_woff2(theme):
    if theme == "calendar":
        html = get_checkin_calendar_template()
    else:
        html = get_checkin_card_template(theme)
        assert CHECKIN_THEMES[theme].preview_path(ROOT).is_file()
    assert "<style" in html and "@font-face" in html
    assert not re.search(r"https?://|@import|__CHECKIN_.*?__", html)
    fonts = re.findall(r"data:font/woff2;base64,([\w+/=]+)", html)
    assert fonts
    for encoded in fonts:
        font = base64.b64decode(encoded, validate=True)
        assert font.startswith(b"wOF2") and int.from_bytes(font[8:12], "big") == len(font)


def test_help_asset_decodes():
    path = ROOT / "assets/checkin_help_v4.1.png"
    assert path.is_file()
    with Image.open(path) as image:
        image.load()
        assert image.format == "PNG" and image.width == 1440 and image.mode == "RGB"


@pytest.mark.asyncio
async def test_render_tiers_reuse_one_inlined_avatar(plugin, event_factory, signed, tmp_path):
    target = jpeg(tmp_path / "final.jpg")
    invalid = jpeg(tmp_path / "invalid.jpg", (100, 100))
    plugin.html_render.side_effect = [TimeoutError(), str(invalid), str(target)]
    path, tier = await plugin._render_checkin_card_with_fallback(
        event_factory(),
        profile=signed.profile,
        record=signed.record,
        background=None,
        bot_name="neko",
        preferred_tier="极致",
    )
    assert path == target and tier == "省流量"
    assert not invalid.exists()
    calls = plugin.html_render.await_args_list
    assert [c.kwargs["options"].get("device_scale_factor_level") for c in calls] == [
        "ultra",
        "high",
        None,
    ]
    assert all(c.args[1]["avatar_url"].startswith("data:image/") for c in calls)
    plugin.downloader.download.assert_awaited_once()
    assert not Path(plugin.downloader.download.return_value[0]).exists()


@pytest.mark.asyncio
async def test_background_skips_landscape_and_releases_claim(
    plugin, event_factory, illust_factory, image_index, signed
):
    event = event_factory()
    scope = plugin._event_scope(event)
    plugin.client.query_page.side_effect = [
        PixivPage([illust_factory(1, width=1600, height=900)], {"offset": 30}),
        PixivPage([illust_factory(2)]),
    ]
    bg = await plugin._prepare_checkin_background(event, signed.record)
    assert bg.illust_id == "2" and plugin.client.query_page.await_count == 2
    assert await image_index.get_used_illust_ids(scope, feature="checkin") == {"2"}
    assert not await image_index.get_used_illust_ids(scope)
    await plugin._release_checkin_background_claim(event, bg)
    assert not await image_index.get_used_illust_ids(scope, feature="checkin")


@pytest.mark.asyncio
async def test_cancelled_background_download_releases_page(plugin, event_factory, signed, image_index):
    event = event_factory()
    plugin.downloader.download_for_send.side_effect = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await plugin._prepare_checkin_background(event, signed.record)
    plugin.downloader.download_for_send.assert_awaited_once()
    assert not await image_index.get_used_illust_ids(plugin._event_scope(event), feature="checkin")


@pytest.mark.asyncio
async def test_preview_exclusions_normalize_first_page_without_consuming_cursor(
    plugin, event_factory, illust_factory, image_index, signed
):
    assert usage_id("123:0") == "123"
    event = event_factory()
    plugin.client.query_page.return_value = PixivPage([illust_factory("123:0", pid="123")])

    async def preview(record):
        return await plugin._prepare_checkin_background(event, record, claim_usage=False, refresh_preview=True)

    assert (await preview(signed.record)).illust_id == "123:0"
    plugin.client.query_page.return_value = PixivPage([illust_factory(123)])
    assert (await preview(signed.record)).mode == "fallback"
    assert (await preview(replace(signed.record, user_id="other"))).illust_id == "123"
    conn = image_index._get_conn()
    assert conn.execute("SELECT COUNT(*) FROM image_usage").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM source_page_cursor").fetchone()[0] == 0


@pytest.mark.asyncio
async def test_calendar_prefers_fresh_landscape_across_sources(plugin, event_factory, illust_factory, image_index):
    event = event_factory()
    scope = plugin._event_scope(event)
    await image_index.record_usage(scope=scope, illust_id="123", feature="checkin")
    items = [illust_factory(i, width=1600, height=900) for i in ("123:0", "124")]
    plugin._fetch_source_candidates = AsyncMock(return_value=(items, 2, "lolicon"))
    bg = await plugin._prepare_checkin_calendar_background(event, user_id="10001")
    assert bg.illust_id == "124"
    assert await image_index.get_used_illust_ids(scope, feature="checkin") == {"123"}


@pytest.mark.asyncio
async def test_daily_card_identity_uses_effective_rules_across_groups(plugin, event_factory, signed):
    async def key(group, tier="清晰"):
        event = event_factory(group=group)
        policy = await plugin._content_safety_policy(event)
        return plugin._checkin_card_cache_key(
            event,
            profile=signed.profile,
            record=signed.record,
            background=None,
            bot_name="neko",
            policy=policy,
            render_tier=tier,
        )

    standard = await key("100")
    assert await key("200") == standard
    assert await key("100", "极致") != standard
    group = await plugin.safety_service.save_group(
        {
            "name": "分组",
            "sessions": ["bot:GroupMessage:200"],
            "allow_r18": True,
        }
    )
    relaxed = await key("200")
    assert relaxed != standard == await key("100")
    await plugin.safety_service.remove_group(group["group_id"])
    assert await key("200") == standard
    await plugin.safety_service.update_global({"global_blacklisted_illust_ids": ["8"]})
    assert await key("100") not in {standard, relaxed}


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", ["truncated", "wrong_size"])
async def test_concurrent_cache_miss_and_corruption_rebuild(tmp_path, damage):
    cache = CheckinCardCache(tmp_path / "cards")
    day = CheckinStore.today_key()
    key = cache.cache_key(date_key=day, user_id="1", template_version="v1", view_model={"a": 1, "b": 2})
    assert key == cache.cache_key(date_key=day, user_id="1", template_version="v1", view_model={"b": 2, "a": 1})
    render = AsyncMock(return_value=jpeg(tmp_path / "source.jpg"))
    paths = await asyncio.gather(*(cache.store(day, key, render) for _ in range(6)))
    render.assert_awaited_once()
    assert len(set(paths)) == 1 and paths[0] == cache.get(day, key)
    if damage == "truncated":
        paths[0].write_bytes(b"bad")
    else:
        jpeg(paths[0], (12, 12))
    assert cache.get(day, key) is None
    rebuilt = await cache.store(day, key, render)
    assert render.await_count == 2 and cache.get(day, key) == rebuilt
    with Image.open(rebuilt) as image:
        assert image.size == (960, 540)


@pytest.mark.asyncio
async def test_clear_skips_active_background_and_removes_idle_cards(tmp_path):
    cache = CheckinCardCache(tmp_path / "cards")
    day, key = CheckinStore.today_key(), "b" * 64
    source = jpeg(tmp_path / "source.jpg")
    cache.store_background(day, key, CardBackground(title="active"))
    idle = await cache.store(day, "a" * 64, lambda: source)
    size = idle.stat().st_size

    async def render():
        assert await asyncio.to_thread(cache.clear) == (size, 1, 1)
        assert not idle.exists()
        return source

    card = await cache.store(day, key, render)
    assert card.is_file() and cache.get_background(day, key).title == "active"
    assert cache.clear()[1:] == (2, 0)


@pytest.mark.asyncio
async def test_unknown_submission_keeps_background_and_retry_uses_cache(
    plugin, store, image_index, event_factory, monkeypatch
):
    store.date_key = CheckinStore.today_key()
    event = event_factory()
    plugin._prepare_checkin_record_content = AsyncMock(side_effect=lambda event, r, **kw: r)
    send = AsyncMock(side_effect=[DeliveryStatus.UNKNOWN, DeliveryStatus.CONFIRMED])
    monkeypatch.setattr("astrbot_plugin_get_px.checkin.application.send_once", send)
    result = await plugin._run_checkin(event)
    assert result.status == "delivery_unknown" and send.await_count == 1
    assert len(await image_index.get_used_illust_ids(plugin._event_scope(event), feature="checkin")) == 1
    again = await plugin._run_checkin(event_factory())
    assert again.status == "ok" and again.profile.coins == result.profile.coins
    assert (await store.find_profile("10001")).total_days == 1
    plugin.html_render.assert_awaited_once()
    plugin.downloader.download_for_send.assert_awaited_once()


@pytest.mark.asyncio
async def test_calendar_grid_leap_day_and_month_boundaries(store):
    store.date_key = "2024-02-15"
    checked = await store.checkin(user_id="u", username="Alice", bot_name="neko")
    data = build_checkin_calendar_data(month="2024-02", today_key=store.date_key, records=[checked.record])
    assert len(data["weeks"]) == 6 and all(len(week) == 7 for week in data["weeks"])
    cells = {day["date_key"]: day for week in data["weeks"] for day in week if day["date_key"]}
    assert len(cells) == 29 and cells["2024-02-29"]["state"] == "future"
    assert cells["2024-02-15"]["state"] == "checked" and cells["2024-02-14"]["state"] == "missed"
    assert data["checked_days"] == 1 and data["coins_earned"] == checked.record.coins_reward
    for month in ("2024-13", "2024-03", "24-2"):
        with pytest.raises(ValueError):
            await store.list_month_records(user_id="u", month=month)


@pytest.mark.asyncio
async def test_calendar_cache_tracks_records_events_holidays_and_safety(
    plugin, store, event_factory, tmp_path, monkeypatch
):
    monkeypatch.setattr("astrbot_plugin_get_px.checkin.store.CheckinStore.today_key", store.today_key)
    event = event_factory()
    plugin.holiday_calendar = HolidayCalendar(tmp_path, plugin_version="test")
    plugin._prepare_checkin_calendar_background = AsyncMock(return_value=CardBackground(mode="fallback"))
    plugin.html_render.side_effect = lambda *a, **kw: str(jpeg(tmp_path / "calendar.jpg", (1600, 900)))

    async def show(expected):
        assert not [r async for r in plugin._handle_checkin_calendar(event, "2026-06")]
        assert plugin.html_render.await_count == expected

    await show(1)
    await show(1)
    await store.checkin(user_id="10001", username="Alice", bot_name="neko")
    await show(2)
    await store.add_global_event(event_type="annual", date_value="06-26", name="纪念日", created_by="u")
    await show(3)
    plugin.holiday_calendar._state["days"] = {"2026-06-27": {"name": "新假日", "is_off_day": True}}
    await show(4)
    await plugin.safety_service.update_global({"global_safety_terms": ["new"]})
    await show(5)
    await show(5)
    assert event.send.await_count == 7


@pytest.fixture
def greeting():
    return GreetingContext(
        bot_name="neko",
        username="Alice",
        user_id_hint="anon-deadbeef",
        date_label="2026-07-11",
        event_label="普通签到",
        relationship_stage="mid",
        streak_days=3,
        total_days=12,
        coins_reward=90,
        affection_reward=0.9,
        milestone="",
        boost_status="",
        local_greeting="本地问候。",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [None, TimeoutError(), ""])
async def test_model_greeting_or_local_fallback(event_factory, greeting, failure):
    response = SimpleNamespace(
        completion_text="今天也很高兴见到你。" if failure is None else "",
        role="assistant",
        tools_call_name="",
    )
    context = SimpleNamespace(llm_generate=AsyncMock(return_value=response))
    if isinstance(failure, Exception):
        context.llm_generate.side_effect = failure
    result = await CheckinGreetingGenerator(context).generate(
        event_factory(),
        greeting,
        enabled=True,
        provider_id="model",
        prompt=DEFAULT_CHECKIN_GREETING_PROMPT,
        timeout=2,
    )
    assert result == (("今天也很高兴见到你。", "ai") if failure is None else ("本地问候。", "local"))


@pytest.mark.asyncio
async def test_hitokoto_categories_attribution_and_invalid_payload(greeting):
    session = MagicMock()
    response = session.get.return_value.__aenter__.return_value = MagicMock()
    response.json = AsyncMock(
        side_effect=[
            {"hitokoto": "今日也要好好生活。", "from_who": "作者", "from": "作品"},
            {"hitokoto": "<script>"},
        ]
    )
    generator = CheckinGreetingGenerator(SimpleNamespace())
    generator._ensure_session = Mock(return_value=session)
    value = await generator.generate_hitokoto(
        greeting, timeout=5, categories=["动画", "游戏", "动画"]
    )
    assert value == ("今日也要好好生活。", "hitokoto", "作者 · 作品")
    assert [v for k, v in session.get.call_args.kwargs["params"] if k == "c"] == ["a", "c"]
    assert await generator.generate_hitokoto(greeting, timeout=5) == ("本地问候。", "local", "")


@pytest.mark.asyncio
async def test_holiday_refresh_retains_cache_after_failure(tmp_path, monkeypatch):
    year = date.today().year
    day = f"{year}-01-01"
    calendar = HolidayCalendar(tmp_path, plugin_version="v1")
    session = MagicMock()
    response = session.get.return_value.__aenter__.return_value = MagicMock()
    response.json = AsyncMock(
        side_effect=[{"days": [{"name": "元旦", "date": day, "isOffDay": True}]}, TimeoutError()]
    )
    factory = MagicMock()
    factory.return_value.__aenter__.return_value = session
    monkeypatch.setattr("astrbot_plugin_get_px.checkin.holiday.create_http_session", factory)
    assert await calendar.refresh_if_due()
    assert calendar.lookup(day).is_off_day
    now = datetime.now(timezone.utc)
    calendar._state["last_attempt_at"] = (now - timedelta(days=2)).isoformat()
    calendar._state["last_success_at"] = (now - timedelta(days=179)).isoformat()
    assert not calendar.should_refresh(now=now)
    calendar._state["last_success_at"] = (now - timedelta(days=180)).isoformat()
    assert calendar.should_refresh(now=now)
    factory.side_effect = TimeoutError()
    assert not await calendar.refresh_if_due()
    loaded = HolidayCalendar(tmp_path, plugin_version="v2")
    assert loaded.lookup(day).name == "元旦"
    assert not loaded.should_refresh(now=now + timedelta(hours=1))
    assert loaded.should_refresh(now=now + timedelta(hours=25))
