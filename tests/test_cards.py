"""卡片资源、背景占用、渲染缓存和日历。"""

import asyncio
import base64
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
import os
from pathlib import Path
import re
import threading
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
from astrbot_plugin_get_px.checkin.card import get_checkin_card_template
from astrbot_plugin_get_px.checkin.models import CardBackground
from astrbot_plugin_get_px.checkin.content import GreetingContext
from astrbot_plugin_get_px.checkin.greeting import (
    CheckinGreetingGenerator,
    DEFAULT_CHECKIN_GREETING_PROMPT,
)
from astrbot_plugin_get_px.checkin.calendar import HolidayCalendar
from astrbot_plugin_get_px.checkin.models import CHECKIN_THEMES, resolve_checkin_theme
from astrbot_plugin_get_px.pixiv.client import PixivPage
from astrbot_plugin_get_px.pixiv.safety import event_scope
from astrbot_plugin_get_px.pixiv.downloader import ImageDownloader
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
        assert "签到时金币" in html and "{{ coins_total }}" in html
        assert CHECKIN_THEMES[theme].preview_path(ROOT).is_file()
    assert "<style" in html and "@font-face" in html
    assert not re.search(r"https?://|@import|__CHECKIN_.*?__", html)
    fonts = re.findall(r"data:font/woff2;base64,([\w+/=]+)", html)
    assert fonts
    for encoded in fonts:
        font = base64.b64decode(encoded, validate=True)
        assert font.startswith(b"wOF2") and int.from_bytes(font[8:12], "big") == len(font)


@pytest.mark.asyncio
async def test_daily_card_and_text_keep_reward_snapshot_after_spending(
    plugin, store, daily_event
):
    service = plugin.services.checkin_service
    initial = await service.run_checkin(daily_event())
    balance = initial.profile.coins
    assert plugin.html_render.await_args.args[1]["coins_total"] == balance
    await store.spend_coins(user_id="10001", cost=10)
    repeated = await service.run_checkin(daily_event())
    assert repeated.profile.coins == balance - 10
    plugin.html_render.assert_awaited_once()
    await store.purchase_theme(user_id="10001", theme_id="red", cost=1)
    redrawn = await service.run_checkin(daily_event())
    assert redrawn.profile.coins == balance - 11
    assert plugin.html_render.await_count == 2
    assert plugin.html_render.await_args.args[1]["coins_total"] == balance
    plugin.checkin_cache = None
    plugin.wire_services()
    text = await service.run_checkin(daily_event())
    assert f"签到时金币: {balance}，" in text.message
    assert text.profile.coins == balance - 11


def test_theme_aliases_and_shared_template_layout(monkeypatch, tmp_path):
    assert resolve_checkin_theme("蓝晒").theme_id == "blue"
    assert resolve_checkin_theme("浅蓝").theme_id == "blue"
    assert resolve_checkin_theme("墨鲤").theme_id == "yellow"
    assert resolve_checkin_theme("黄黑").theme_id == "yellow"
    assert resolve_checkin_theme("双鲤").theme_id == "yellow"
    assert not (ROOT / "templates/checkin_themes/blue/index.html").exists()
    assert not (ROOT / "templates/checkin_themes/yellow/index.html").exists()
    # 通用底座下省略 artwork.svg 也应可正常加载，不残留占位注释。
    bare = tmp_path / "bare"
    bare.mkdir()
    (bare / "style.css").write_text(":root { --ink: #111; }", encoding="utf-8")
    monkeypatch.setattr(
        "astrbot_plugin_get_px.checkin.card.get_checkin_theme",
        lambda _id: SimpleNamespace(theme_id="bare", template_dir=lambda _root: bare),
    )
    get_checkin_card_template.cache_clear()
    try:
        rendered = get_checkin_card_template("bare")
        assert "--ink: #111;" in rendered and "__CHECKIN_CARD_ARTWORK__" not in rendered
    finally:
        get_checkin_card_template.cache_clear()


def test_help_asset_decodes():
    path = ROOT / "assets/checkin_help.png"
    assert path.is_file()
    with Image.open(path) as image:
        image.load()
        assert image.format == "PNG" and image.width == 1120 and image.mode == "RGB"


@pytest.mark.asyncio
async def test_render_tiers_reuse_one_inlined_avatar(plugin, event_factory, signed, tmp_path):
    target = jpeg(tmp_path / "final.jpg")
    invalid = jpeg(tmp_path / "invalid.jpg", (100, 100))
    plugin.html_render.side_effect = [TimeoutError(), str(invalid), str(target)]
    path, tier = await plugin.services.checkin_renderer.render_card_with_fallback(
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
    scope = event_scope(event)
    plugin.client.query_page.side_effect = [
        PixivPage([illust_factory(1, width=1600, height=900)], {"offset": 30}),
        PixivPage([illust_factory(2)]),
    ]
    bg = await plugin.services.checkin_renderer.prepare_background(
        event, signed.record, owner="owner-bg"
    )
    assert bg.illust_id == "2" and plugin.client.query_page.await_count == 2
    renderer = plugin.services.checkin_renderer
    await renderer.release_background_claim(event, bg, owner="other")
    await renderer.release_background_claim(event, bg)
    assert await image_index.get_used_illust_ids(scope, feature="checkin") == {"2"}
    assert not await image_index.get_used_illust_ids(scope)
    await renderer.release_background_claim(event, bg, owner="owner-bg")
    assert not await image_index.get_used_illust_ids(scope, feature="checkin")


@pytest.mark.asyncio
@pytest.mark.parametrize("already_claimed", [False, True])
async def test_cancel_during_claim_waits_for_sql_and_discards_only_own_claim(
    plugin, image_index, event_factory, monkeypatch, already_claimed
):
    event = event_factory()
    renderer = plugin.services.checkin_renderer
    if already_claimed:
        assert await renderer.claim_background_usage(event, "101", owner="other")
    entered, resume = threading.Event(), threading.Event()
    claim = image_index._claim_usage_sync

    def blocked(*args):
        entered.set()
        assert resume.wait(5)
        return claim(*args)

    monkeypatch.setattr(image_index, "_claim_usage_sync", blocked)
    release_started, allow_release = asyncio.Event(), asyncio.Event()
    release_usage = image_index.release_usage

    async def delayed_release(**kwargs):
        release_started.set()
        await allow_release.wait()
        await release_usage(**kwargs)

    release = AsyncMock(side_effect=delayed_release)
    monkeypatch.setattr(image_index, "release_usage", release)
    task = asyncio.create_task(renderer.claim_background_usage(event, "101", owner="mine"))
    try:
        assert await asyncio.to_thread(entered.wait, 3)
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        await asyncio.sleep(0)
        assert image_index._lock.locked() and not task.done()
    finally:
        resume.set()
    if not already_claimed:
        try:
            await asyncio.wait_for(release_started.wait(), timeout=3)
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done()
        finally:
            allow_release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    rows = image_index._get_conn().execute("SELECT feature, source_key FROM image_usage")
    assert [tuple(row) for row in rows] == (
        [("checkin_pending", "checkin:inflight:other")] if already_claimed else []
    )
    assert release.await_count == int(not already_claimed)


@pytest.mark.asyncio
async def test_cancelled_background_download_releases_page(plugin, event_factory, signed, image_index):
    event = event_factory()
    plugin.downloader.download_for_send.side_effect = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await plugin.services.checkin_renderer.prepare_background(event, signed.record)
    plugin.downloader.download_for_send.assert_awaited_once()
    assert not await image_index.get_used_illust_ids(event_scope(event), feature="checkin")


@pytest.mark.asyncio
async def test_preview_exclusions_normalize_first_page_without_consuming_cursor(
    plugin, event_factory, illust_factory, image_index, signed
):
    assert usage_id("123:0") == "123"
    event = event_factory()
    plugin.client.query_page.return_value = PixivPage([illust_factory("123:0", pid="123")])

    async def preview(record):
        return await plugin.services.checkin_renderer.prepare_background(
            event, record, claim_usage=False, refresh_preview=True
        )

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
    scope = event_scope(event)
    await image_index.record_usage(scope=scope, illust_id="123", feature="checkin")
    items = [illust_factory(i, width=1600, height=900) for i in ("123:0", "124")]
    plugin.services.pixiv_search.fetch_source_candidates = AsyncMock(return_value=(items, 2, "lolicon"))
    bg = await plugin.services.checkin_renderer.prepare_calendar_background(event, user_id="10001")
    assert bg.illust_id == "124"
    assert await image_index.get_used_illust_ids(scope, feature="checkin") == {"123"}


@pytest.mark.asyncio
async def test_reselected_background_is_scoped_by_policy_and_survives_theme_change(
    plugin, store, daily_event, illust_factory
):
    run = plugin.services.checkin_service.run_checkin
    group = await plugin.safety_service.save_group({
        "name": "分组", "sessions": ["bot:GroupMessage:100"], "allow_r18": True,
    })
    plugin.client.query_page.side_effect = [
        PixivPage([illust_factory(47, x_restrict=1, title="旧作品", user={"name": "旧作者"})]),
        PixivPage([illust_factory(82, title="", user={})]),
        PixivPage([illust_factory(83)]),
    ]

    async def render(group_id, expected):
        assert (await run(daily_event(group_id))).status == "ok"
        data = plugin.html_render.await_args.args[1]
        assert data["artwork_id"] == expected
        return data

    original = await render("100", "47")
    selected = await render("200", "82")
    assert selected["artwork_url"] != original["artwork_url"]
    assert not selected["artwork_title"] and not selected["artwork_author"]
    assert (await store.get_today_record("10001")).background_illust_id == "47"
    await store.purchase_theme(user_id="10001", theme_id="blue", cost=0)
    assert (await render("200", "82"))["artwork_url"] == selected["artwork_url"]
    assert (await render("100", "47"))["artwork_url"] == original["artwork_url"]
    assert plugin.client.query_page.await_count == 2
    await plugin.safety_service.remove_group(group["group_id"])
    assert (await run(daily_event("100"))).status == "ok"
    assert plugin.html_render.await_count == 4
    assert plugin.checkin_cache.clear()[1] > 0
    assert not list(plugin.checkin_cache.root.rglob("*.bg"))
    await render("100", "83")
    assert plugin.client.query_page.await_count == 3
    plugin.client.illust_detail.assert_not_awaited()


@pytest.mark.asyncio
async def test_blacklisted_page_reselects_without_reading_or_leaking_old_artwork(
    plugin, daily_event, illust_factory, monkeypatch
):
    plugin.client.query_page.return_value = PixivPage([illust_factory("47:2")])
    run = plugin.services.checkin_service.run_checkin
    assert (await run(daily_event())).status == "ok"
    await plugin.safety_service.update_global({"global_blacklisted_illust_ids": ["47"]})
    read = Mock(wraps=plugin.checkin_cache.get_background_image)
    monkeypatch.setattr(plugin.checkin_cache, "get_background_image", read)
    event = daily_event()
    assert (await run(event)).status == "ok"
    read.assert_not_called()
    assert plugin.client.query_page.await_count == 2
    data = plugin.html_render.await_args.args[1]
    assert not data["artwork_url"] and not data["artwork_id"]
    assert len(event.send.await_args.args[0].chain) == 1


@pytest.mark.asyncio
async def test_concurrent_cache_miss_and_corruption_rebuild(tmp_path):
    cache = CheckinCardCache(tmp_path / "cards")
    day = CheckinStore.today_key()
    key = cache.cache_key(date_key=day, user_id="1", template_version="v1", view_model={"a": 1, "b": 2})
    assert key == cache.cache_key(date_key=day, user_id="1", template_version="v1", view_model={"b": 2, "a": 1})
    render = AsyncMock(return_value=jpeg(tmp_path / "source.jpg"))
    paths = await asyncio.gather(*(cache.store(day, key, render) for _ in range(6)))
    render.assert_awaited_once()
    assert len(set(paths)) == 1 and paths[0] == cache.get(day, key)
    paths[0].write_bytes(b"bad")
    assert cache.get(day, key) is None
    jpeg(paths[0], (12, 12))
    rebuilt = await cache.store(day, key, render)
    assert render.await_count == 2 and cache.get(day, key) == rebuilt
    with Image.open(rebuilt) as image:
        assert image.size == (960, 540)


@pytest.mark.asyncio
async def test_clear_skips_active_background_and_expiry_removes_it(plugin, daily_event, monkeypatch):
    cache = plugin.checkin_cache
    publish = os.replace
    cleared = []

    def clear_during_publish(source, target):
        if Path(target).suffix == ".json" and Path(target).parent.parent == cache.root:
            # 已经发布 .bg，摘要仍是 .tmp。两者都要保留，旧成卡应被清理。
            cleared.append(cache.clear())
        return publish(source, target)

    monkeypatch.setattr(os, "replace", clear_during_publish)
    assert (await plugin.services.checkin_service.run_checkin(daily_event())).status == "ok"
    assert len(cleared) == 1 and cleared[0][0] > 0 and cleared[0][1:] == (1, 2)
    assert {p.suffix for p in cache.root.rglob("*") if p.is_file()} == {".json", ".bg"}
    tomorrow = date.fromisoformat(CheckinStore.today_key()) + timedelta(days=1)
    assert cache.cleanup_expired(today=tomorrow) == 1
    assert not list(cache.root.iterdir())


@pytest.mark.asyncio
async def test_lolicon_card_and_local_redraw_preserve_another_claim(
    plugin, store, image_index, daily_event, illust_factory, tmp_path
):
    plugin.config["pixiv_source"].update(pixiv_refresh_token="", preferred_image_source="Lolicon")
    pixiv, plugin.client = plugin.client, None
    plugin.lolicon_client = SimpleNamespace(
        available=True, random=AsyncMock(return_value=[illust_factory("47:2", pid="47")])
    )
    plugin.wire_services()
    service = plugin.services.checkin_service
    assert (await service.run_checkin(daily_event())).status == "ok"
    artwork = plugin.html_render.await_args.args[1]["artwork_url"]
    background, = plugin.checkin_cache.root.rglob("*.bg")
    assert not (tmp_path / "download-47.png").exists()
    target = daily_event("200")
    assert await service.renderer.claim_background_usage(target, "47:2", owner="B")

    def rows():
        return {tuple(row) for row in image_index._get_conn().execute(
            "SELECT feature, source_key FROM image_usage WHERE scope=? AND illust_id=?",
            (event_scope(target), "47:2"),
        )}

    expected = {("checkin", "checkin"), ("checkin_pending", "checkin:inflight:B")}
    assert (await service.run_checkin(target)).status == "ok"
    plugin.html_render.assert_awaited_once()
    assert rows() == expected

    # 重复签到沿用数据库中的画质，切换持久化档位并更换主题以触发重绘。
    await store.purchase_theme(user_id="10001", theme_id="blue", cost=0)
    await store.update_record_render_tier(user_id="10001", date_key=store.date_key, render_tier="清晰")
    plugin.html_render.side_effect = lambda *a, **kw: str(jpeg(tmp_path / "high.jpg", (1248, 702)))
    assert (await service.run_checkin(target)).status == "ok"
    call = plugin.html_render.await_args
    assert call.kwargs["options"]["device_scale_factor_level"] == "high"
    assert call.args[1]["theme_code"] == "01" and call.args[1]["artwork_url"] == artwork
    assert background.read_bytes() == base64.b64decode(artwork.split(",")[1])
    plugin.lolicon_client.random.assert_awaited_once()
    plugin.downloader.download_for_send.assert_awaited_once()
    pixiv.illust_detail.assert_not_awaited()
    assert rows() == expected
    await service.renderer.release_background_usage(target, "47:2", owner="B")
    assert rows() == {("checkin", "checkin")}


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
    plugin.services.checkin_renderer.prepare_calendar_background = AsyncMock(return_value=CardBackground(mode="fallback"))
    plugin.html_render.side_effect = lambda *a, **kw: str(jpeg(tmp_path / "calendar.jpg", (1600, 900)))

    async def show(expected):
        assert not [r async for r in plugin.services.checkin_commands.handle_calendar(event, "2026-06")]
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
    monkeypatch.setattr("astrbot_plugin_get_px.checkin.calendar.create_http_session", factory)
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


def _qq_official_event(event_factory, *, user="123456789012345", sender_avatar=None):
    event = event_factory(user=user)
    event.get_platform_name = lambda: "qq_official"
    if sender_avatar is not None:
        event.set_extra("sender_avatar", sender_avatar)
    return event


@pytest.mark.asyncio
async def test_qq_avatar_failure_retries_then_reuses_healthy_card(
    plugin, store, event_factory
):
    store.date_key = CheckinStore.today_key()
    plugin.config["checkin_basic"]["checkin_greeting_mode"] = "local"
    service = plugin.services.checkin_service
    source = "https://thirdqq.qlogo.cn/qqapp/12345/temporary/100"
    download = plugin.downloader.download
    download.side_effect = [TimeoutError(), download.return_value]
    for i in range(3):
        event = _qq_official_event(event_factory, sender_avatar=source)
        event.get_extra = Mock(wraps=event.get_extra)
        result = await service.run_checkin(event)
        assert result.status == "ok" and result.profile.total_days == 1
        event.send.assert_awaited_once()
        reads = [c for c in event.get_extra.call_args_list if c.args[0] == "sender_avatar"]
        assert len(reads) == 1
        assert download.await_count == plugin.html_render.await_count == min(i + 1, 2)
    placeholder, recovered = plugin.html_render.await_args_list
    assert placeholder.args[1]["avatar_url"] == ""
    assert recovered.args[1]["avatar_url"].startswith("data:image/")
    assert all(c.args[0] == source for c in download.await_args_list)
    plugin.downloader.download_for_send.assert_awaited_once()
    assert len(list(plugin.checkin_cache.root.rglob("*.jpg"))) == 2


@pytest.mark.asyncio
async def test_avatar_cache_key_and_render_share_inputs_across_config_change(
    plugin, store, event_factory, monkeypatch
):
    store.date_key = CheckinStore.today_key()
    # 越界回退到 100，下一次请求才使用合法上限 300。
    plugin.config["checkin_shop"]["checkin_background_refresh_cost"] = 500
    plugin.config["checkin_basic"]["checkin_greeting_mode"] = "local"
    service = plugin.services.checkin_service
    source = "https://q.qlogo.cn/qqapp/12345/initial/100"
    event = _qq_official_event(event_factory, sender_avatar=source)
    lookup = service.renderer.get_cached_card

    async def change_after_lookup(*args, **kwargs):
        found = await lookup(*args, **kwargs)
        plugin.config["checkin_shop"]["checkin_background_refresh_cost"] = 300
        plugin.config["checkin_basic"]["checkin_avatar_enabled"] = False
        event.set_extra("sender_avatar", "https://q.qlogo.cn/qqapp/12345/changed/100")
        return found

    monkeypatch.setattr(service.renderer, "get_cached_card", change_after_lookup)
    assert (await service.run_checkin(event)).status == "ok"
    assert plugin.downloader.download.await_args.args[0] == source
    assert plugin.html_render.await_args.args[1]["background_refresh_cost"] == 100
    assert (await service.run_checkin(event)).status == "ok"
    assert plugin.html_render.await_args.args[1]["background_refresh_cost"] == 300
    assert plugin.html_render.await_args.args[1]["avatar_url"] == ""
    plugin.downloader.download.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "avatar_url",
    [
        "https://thirdqq.qlogo.cn/qqapp/12345/abcdef/100",
        "https://q.qlogo.cn/qqapp/12345/abcdef/100",
        "https://q1.qlogo.cn:443/g?b=qq&nk=10001&s=640",
    ],
)
async def test_qq_official_valid_sender_avatar_downloads_inlines_and_cleans_up(
    plugin, event_factory, signed, tmp_path, avatar_url
):
    temp_avatar = jpeg(tmp_path / "qq-avatar.jpg", (64, 64))
    plugin.downloader.download = AsyncMock(
        return_value=(str(temp_avatar), Path(temp_avatar).stat().st_size)
    )
    event = _qq_official_event(event_factory, sender_avatar=avatar_url)

    data = await plugin.services.checkin_renderer.prepare_card_data(
        event,
        profile=signed.profile,
        record=signed.record,
        background=None,
        bot_name="neko",
    )

    assert data["avatar_url"].startswith("data:image/")
    plugin.downloader.download.assert_awaited_once()
    call = plugin.downloader.download.await_args
    assert call.args[0] == avatar_url
    assert call.kwargs["allow_redirects"] is False
    assert not Path(temp_avatar).exists()

    no_avatar_event = _qq_official_event(event_factory)
    assert plugin.services.checkin_renderer.card_cache_key(
        event, profile=signed.profile, record=signed.record, background=None, bot_name="neko"
    ) != plugin.services.checkin_renderer.card_cache_key(
        no_avatar_event, profile=signed.profile, record=signed.record, background=None, bot_name="neko"
    )


@pytest.mark.asyncio
async def test_avatar_disabled_skips_sender_avatar_read_and_download(
    plugin, event_factory, signed
):
    plugin.config["checkin_basic"]["checkin_avatar_enabled"] = False
    event = _qq_official_event(
        event_factory,
        sender_avatar="https://thirdqq.qlogo.cn/qqapp/12345/abcdef/100",
    )
    get_extra = Mock(return_value="https://thirdqq.qlogo.cn/qqapp/12345/abcdef/100")
    event.get_extra = get_extra

    data = await plugin.services.checkin_renderer.prepare_card_data(
        event,
        profile=signed.profile,
        record=signed.record,
        background=None,
        bot_name="neko",
    )
    cache_key = plugin.services.checkin_renderer.card_cache_key(
        event,
        profile=signed.profile,
        record=signed.record,
        background=None,
        bot_name="neko",
    )

    assert data["avatar_url"] == ""
    assert cache_key
    get_extra.assert_not_called()
    plugin.downloader.download.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "setup_mode",
    ["missing_extra", "non_callable_extra", "raising_extra", "empty_str", "non_str"],
)
async def test_qq_official_all_digit_openid_never_builds_qlogo_url(
    plugin, event_factory, signed, setup_mode
):
    event = _qq_official_event(event_factory, user="123456789012345")
    if setup_mode == "missing_extra":
        delattr(event, "get_extra")
    elif setup_mode == "non_callable_extra":
        event.get_extra = "not-callable"
    elif setup_mode == "raising_extra":
        event.get_extra = Mock(side_effect=RuntimeError("boom"))
    elif setup_mode == "empty_str":
        event.set_extra("sender_avatar", "")
    elif setup_mode == "non_str":
        event.set_extra("sender_avatar", ["https://thirdqq.qlogo.cn/a.jpg"])

    data = await plugin.services.checkin_renderer.prepare_card_data(
        event,
        profile=signed.profile,
        record=signed.record,
        background=None,
        bot_name="neko",
    )
    assert data["avatar_url"] == ""
    plugin.downloader.download.assert_not_awaited()


def test_avatar_source_keeps_aiocqhttp_and_skips_other_platforms(plugin, event_factory):
    aiocq = event_factory(user="10001")
    assert plugin.services.checkin_renderer.avatar_url(aiocq) == "https://q1.qlogo.cn/g?b=qq&nk=10001&s=640"
    non_digit = event_factory(user="alice")
    assert plugin.services.checkin_renderer.avatar_url(non_digit) == ""
    other = event_factory(user="10001")
    other.get_platform_name = lambda: "telegram"
    other.set_extra("sender_avatar", "https://thirdqq.qlogo.cn/a.jpg")
    assert plugin.services.checkin_renderer.avatar_url(other) == ""
    webhook = event_factory(user="123456789012345")
    webhook.get_platform_name = lambda: "qq_official_webhook"
    assert plugin.services.checkin_renderer.avatar_url(webhook) == ""
    webhook.set_extra("sender_avatar", "https://thirdqq.qlogo.cn/qqapp/1/2/100")
    assert plugin.services.checkin_renderer.avatar_url(webhook) == "https://thirdqq.qlogo.cn/qqapp/1/2/100"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_url",
    [
        "http://thirdqq.qlogo.cn/a.jpg",
        "https://thirdqq.qlogo.cn:8443/a.jpg",
        "https://thirdqq.qlogo.cn:/a.jpg",
        "https://evil.example.com/a.jpg?token=secret",
        "https://evil-thirdqq.qlogo.cn/a.jpg",
        "https://thirdqq.qlogo.cn.evil.com/a.jpg",
        "https://thirdqq.qlogo.cn./a.jpg",
        "https://user:secret@thirdqq.qlogo.cn/a.jpg",
        "https://@thirdqq.qlogo.cn/a.jpg",
        "https://thirdqq.qlogo.cn/a.jpg#frag",
        "https://thirdqq.qlogo.cn/a.jpg#",
        "https://thirdqq.qlogo.cn\\@evil.com/a.jpg",
        "https://thirdqq.qlogo.cn/a.jpg\n",
        " https://thirdqq.qlogo.cn/a.jpg",
        "https://127.0.0.1/a.jpg",
        "https://[::1]/a.jpg",
    ],
)
async def test_qq_official_invalid_sender_avatar_rejected_without_logging_url(
    plugin, event_factory, signed, monkeypatch, bad_url
):
    logged: list[str] = []
    monkeypatch.setattr(
        "astrbot_plugin_get_px.checkin.card.logger.debug",
        lambda msg, *a, **kw: logged.append(str(msg)),
    )
    monkeypatch.setattr(
        "astrbot_plugin_get_px.checkin.card.logger.warning",
        lambda msg, *a, **kw: logged.append(str(msg)),
    )
    event = _qq_official_event(event_factory, sender_avatar=bad_url)
    empty_event = _qq_official_event(event_factory)

    data = await plugin.services.checkin_renderer.prepare_card_data(
        event,
        profile=signed.profile,
        record=signed.record,
        background=None,
        bot_name="neko",
    )
    assert data["avatar_url"] == ""
    plugin.downloader.download.assert_not_awaited()
    assert plugin.services.checkin_renderer.card_cache_key(
        event, profile=signed.profile, record=signed.record, background=None, bot_name="neko"
    ) == plugin.services.checkin_renderer.card_cache_key(
        empty_event, profile=signed.profile, record=signed.record, background=None, bot_name="neko"
    )
    assert logged
    assert all(bad_url not in msg and "secret" not in msg for msg in logged)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_mode", ["redirect", "invalid_image"])
async def test_qq_official_avatar_download_or_verify_failure_falls_back_cleanly(
    plugin, event_factory, signed, tmp_path, monkeypatch, failure_mode
):
    avatar_url = "https://thirdqq.qlogo.cn/qqapp/999/secret-avatar/100"
    logged: list[str] = []
    monkeypatch.setattr(
        "astrbot_plugin_get_px.checkin.card.logger.warning",
        lambda msg, *a, **kw: logged.append(str(msg)),
    )

    dl_dir = tmp_path / "dl"
    downloader = ImageDownloader(temp_dir=dl_dir)
    session = MagicMock(closed=False)
    if failure_mode == "redirect":
        response = SimpleNamespace(
            status=302,
            headers={"Location": "https://evil.example/redirect.jpg"},
            content_length=0,
        )
    else:
        async def chunks(_size):
            yield b"not-a-valid-image"

        response = SimpleNamespace(
            status=200,
            content_length=17,
            content=SimpleNamespace(iter_chunked=chunks),
        )
    session.get.return_value.__aenter__.return_value = response
    downloader._ensure_session = Mock(return_value=session)
    plugin.downloader = downloader

    event = _qq_official_event(event_factory, sender_avatar=avatar_url)
    data = await plugin.services.checkin_renderer.prepare_card_data(
        event,
        profile=signed.profile,
        record=signed.record,
        background=None,
        bot_name="neko",
    )

    assert data["avatar_url"] == ""
    assert session.get.call_count == 1
    assert session.get.call_args.kwargs["allow_redirects"] is False
    assert "Referer" not in session.get.call_args.kwargs["headers"]
    assert not list(dl_dir.iterdir())
    assert logged and all(avatar_url not in msg and "secret-avatar" not in msg for msg in logged)


@pytest.mark.parametrize(
    "source_url,expected_fallback",
    [
        (
            "https://q1.qlogo.cn/g?b=qq&nk=10001&s=640",
            "https://q1.qlogo.cn/g?b=qq&nk=10001&s=100",
        ),
        (
            "https://q1.qlogo.cn:443/g?b=qq&nk=10001&s=140",
            "https://q1.qlogo.cn:443/g?b=qq&nk=10001&s=100",
        ),
        (
            "https://q.qlogo.cn/qqapp/12345/openid-abc/640",
            "https://q.qlogo.cn/qqapp/12345/openid-abc/100",
        ),
        (
            "https://thirdqq.qlogo.cn/ek_qqapp/12345/openid-abc/0?t=9",
            "https://thirdqq.qlogo.cn/ek_qqapp/12345/openid-abc/100?t=9",
        ),
        (
            "https://thirdqq.qlogo.cn/bqqthird?key=abc%2Bdef==&s=640",
            "https://thirdqq.qlogo.cn/bqqthird?key=abc%2Bdef==&s=100",
        ),
        (
            "https://q.qlogo.cn/headimg_dl?dst_uin=10001&spec=640",
            "https://q.qlogo.cn/headimg_dl?dst_uin=10001&spec=100",
        ),
        (
            "https://thirdqq.qlogo.cn/ek_qqapp/token/40?t=9",
            "https://thirdqq.qlogo.cn/ek_qqapp/token/100?t=9",
        ),
        ("https://thirdqq.qlogo.cn/ek_qqapp/token/100", ""),
        ("https://q.qlogo.cn/qqapp/123//openid/640", ""),
        ("https://q.qlogo.cn/qqapp/token/640", ""),
        ("https://q1.qlogo.cn/g?s=640&%73=140", ""),
        ("https://q1.qlogo.cn/g?s&s=640", ""),
        ("https://q1.qlogo.cn/g?b=qq&nk=10001&s=100", ""),
        ("https://thirdqq.qlogo.cn/qqapp/12345/openid-abc/100", ""),
        ("https://thirdqq.qlogo.cn/qqapp/12345/openid-abc/640/", ""),
        ("https://q1.qlogo.cn/g?b=qq&nk=10001&s=640&s=140", ""),
        ("https://thirdqq.qlogo.cn/custom/avatar.jpg", ""),
        ("https://evil.example.com/qqapp/12345/openid-abc/640", ""),
    ],
)
def test_qq_avatar_fallback_100_url_rewrites_only_supported_non_100_urls(
    source_url, expected_fallback
):
    from astrbot_plugin_get_px.checkin.avatar import qq_avatar_fallback_url

    assert qq_avatar_fallback_url(source_url) == expected_fallback


# 腾讯 q1.qlogo.cn/g?b=qq&nk=0 的 s=640 与 s=100 原始响应，不含用户头像。
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "platform,first,second",
    [
        ("aiocqhttp", "custom", None),
        ("aiocqhttp", "40", "custom"),
        ("qq_official", "40", "100"),
        ("qq_official", "100", None),
        ("qq_official_webhook", "40", "timeout"),
        ("qq_official_webhook", "png", "custom"),
    ],
)
async def test_qq_avatar_fallback_and_card_cache(
    plugin, event_factory, signed, tmp_path, monkeypatch, platform, first, second
):
    from astrbot_plugin_get_px.checkin import card

    renderer = plugin.services.checkin_renderer
    event = event_factory(user="10001")
    source = "https://q1.qlogo.cn/g?b=qq&nk=10001&s=640"
    if platform != "aiocqhttp":
        size = "100" if first == "100" else "40"
        source = f"https://thirdqq.qlogo.cn/ek_qqapp/secret-token/{size}"
        event.get_platform_name = lambda: platform
        event.set_extra("sender_avatar", source)

    def response(sample, edge):
        if sample == "timeout":
            return TimeoutError(source)
        path = tmp_path / f"avatar-{edge}.png"
        if sample == "custom":
            Image.new("RGB", (edge, edge), "crimson").save(path)
        else:
            fixture = ROOT / "tests" / "fixtures" / f"qq-default-{edge}.jpg"
            if sample == "png":
                with Image.open(fixture) as image:
                    image.save(path)
            else:
                path.write_bytes(fixture.read_bytes())
        return str(path), path.stat().st_size

    responses = [response(first, 100 if first == "100" else 40)]
    expected_urls = [source]
    if second:
        responses.append(response(second, 100))
        expected_urls.append(source.replace("s=640", "s=100").replace("/40", "/100"))
    download = plugin.downloader.download = AsyncMock(side_effect=responses)
    plugin.html_render = AsyncMock(return_value=str(jpeg(tmp_path / "rendered.jpg")))
    logs = []
    for level in ("info", "warning"):
        monkeypatch.setattr(card.logger, level, lambda msg, *a, **kw: logs.append(str(msg)))
    args = dict(profile=signed.profile, record=signed.record, background=None, bot_name="neko")
    await renderer.render_card_with_fallback(
        event, **args, preferred_tier="省流量", cache=plugin.checkin_cache
    )
    assert [c.args[0] for c in download.await_args_list] == expected_urls
    assert all(c.kwargs["allow_redirects"] is False for c in download.await_args_list)
    assert not list(tmp_path.glob("avatar-*"))
    assert logs and all("secret-token" not in msg for msg in logs)
    recovered = "custom" in (first, second)
    data = plugin.html_render.await_args.args[1]
    if recovered:
        assert data["avatar_url"].startswith("data:image/png;base64,")
    else:
        assert data["avatar_url"] == "" and data["avatar_initial"] == "A"
    for source_event, hit in [(event, recovered), (_qq_official_event(event_factory), not recovered)]:
        key = renderer.card_cache_key(source_event, **args, render_tier="省流量")
        assert (plugin.checkin_cache.get(signed.record.date_key, key) is not None) == hit


@pytest.mark.asyncio
async def test_avatar_cancellation_waits_for_reader_before_cleanup(
    plugin, event_factory, signed, tmp_path, monkeypatch
):
    path = jpeg(tmp_path / "avatar.jpg", (40, 40))
    plugin.downloader.download = AsyncMock(return_value=(str(path), path.stat().st_size))
    started, release = threading.Event(), threading.Event()
    read_bytes = Path.read_bytes
    observed = []

    def read(self):
        if self == path:
            started.set()
            release.wait(5)
            observed.append(self.exists())
        return read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", read)
    task = asyncio.create_task(plugin.services.checkin_renderer.prepare_card_data(
        event_factory(user="10001"), profile=signed.profile,
        record=signed.record, background=None, bot_name="neko",
    ))
    try:
        assert await asyncio.to_thread(started.wait, 3)
        task.cancel()
        await asyncio.sleep(0)
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert observed == [True] and not path.exists()
