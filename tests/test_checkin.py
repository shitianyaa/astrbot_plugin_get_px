"""每日结算、商店事务与只读查询。"""

import asyncio
import sqlite3
from contextlib import closing
from dataclasses import replace
from unittest.mock import AsyncMock, Mock

import pytest

from astrbot_plugin_get_px.checkin import BOOST_PRODUCTS, CheckinStore
from astrbot_plugin_get_px.checkin.application import CheckinOutcome
from astrbot_plugin_get_px.checkin.rules import CheckinRewardSettings, calculate_checkin_reward
from astrbot_plugin_get_px.checkin.models import CHECKIN_THEMES
from astrbot_plugin_get_px.pixiv.delivery import DeliveryStatus
from astrbot_plugin_get_px.pixiv.safety import event_scope

pytestmark = pytest.mark.asyncio


async def sign(store, user="10001", group="100", **options):
    return await store.checkin(
        user_id=user, username=f"Alice{user}", bot_name="neko", group_id=group, **options
    )


async def test_simultaneous_checkins_award_once_across_connections(store, tmp_path):
    other = CheckinStore(tmp_path)
    other.today_key = store.today_key
    other.now_iso = store.now_iso
    results = await asyncio.gather(*(sign(db) for db in [store, other] * 4))
    assert sum(not r.duplicate for r in results) == 1
    record = results[0].record
    assert all(r.record == record for r in results)
    profile = await store.find_profile("10001")
    assert profile.total_days == profile.streak_days == 1
    assert profile.coins == record.coins_reward > 0
    assert profile.affection == record.affection_reward > 0
    assert await store.list_month_records(user_id="10001", month="2026-06") == [record]


async def test_duplicate_skips_reward_recalculation(store, monkeypatch):
    settings = CheckinRewardSettings(coin_min=88, coin_max=88)
    first = await sign(store, reward_settings=settings)
    assert first.record.coins_reward == 88
    draw = Mock(side_effect=AssertionError("重复签到不应抽取奖励"))
    monkeypatch.setattr("astrbot_plugin_get_px.checkin.records._daily_base_reward", draw)
    repeat = await sign(store, reward_settings=object())
    assert repeat.duplicate and repeat.record == first.record
    assert repeat.profile == first.profile
    draw.assert_not_called()


async def test_invalid_policy_rolls_back_initial_user_and_presence(store):
    with pytest.raises(ValueError, match="reward_settings"):
        await sign(store, reward_settings=object())
    assert await store.find_profile("10001") is None
    assert await store.list_checkin_groups() == []
    assert await store.list_owned_theme_ids("10001") == ()


async def test_streak_continues_across_month_and_resets_on_gap(store):
    progress = []
    for day in ("06-30", "07-01", "07-02", "07-04"):
        store.date_key = f"2026-{day}"
        result = await sign(store)
        progress.append(result.profile.streak_days)
    assert progress == [1, 2, 3, 1]
    assert result.profile.total_days == 4
    july = await store.list_month_records(user_id="10001", month="2026-07")
    assert [r.date_key for r in july] == ["2026-07-01", "2026-07-02", "2026-07-04"]


@pytest.mark.parametrize(
    "affection,steps",
    [(0, 0), (9.99, 0), (10, 1), (29.99, 1), (30, 2), (69.99, 2), (70, 3), (139.99, 3), (140, 4)],
)
async def test_affection_uses_preaward_level_and_streak_subtotal(affection, steps):
    reward = calculate_checkin_reward(
        user_id="u",
        date_key="2026-01-07",
        base_coins=80,
        base_affection=0.5,
        streak_days=7,
        affection=affection,
        boost_active=True,
        reward_settings=CheckinRewardSettings(),
    )
    assert reward.coins_reward == 90 + 90 * steps * 5 // 100
    assert reward.affection_reward == 1.2


async def test_grouped_settings_cap_streak_and_persist_milestone(plugin, event_factory, store):
    plugin.config["checkin_basic"].update(
        checkin_coin_min=80,
        checkin_coin_max=80,
        streak={
            "checkin_streak_step_days": 2,
            "checkin_streak_coin_bonus": 7,
            "checkin_streak_coin_bonus_max": 10,
        },
    )
    rewards = []
    for day in range(21, 25):
        store.date_key = f"2026-06-{day}"
        result = await plugin.services.checkin_service.settle_checkin(event_factory(), "10001", "neko")
        rewards.append(result.record.coins_reward)
    assert rewards == [80, 87, 87, 90]
    assert "连续 4 天" in result.record.note
    plugin.config["checkin_basic"]["streak"].clear()
    assert (await sign(store)).record.note == result.record.note


async def test_spend_and_refund_new_user_also_owns_default_theme(store):
    credit = await store.add_coins(user_id="new", amount=40)
    assert credit.success and credit.profile.coins == 40
    assert await store.list_owned_theme_ids("new") == ("default",)
    spends = await asyncio.gather(*(store.spend_coins(user_id="new", cost=30) for _ in range(2)))
    assert sum(s.success for s in spends) == 1
    assert (await store.find_profile("new")).coins == 10
    refund = await store.add_coins(user_id="new", amount=30)
    assert refund.cost == 30 and refund.profile.coins == 40
    assert await store.list_owned_theme_ids("new") == ("default",)


@pytest.mark.parametrize("amount", [0, -1, True, 1.5])
async def test_invalid_refund_creates_no_profile(store, amount):
    with pytest.raises(ValueError):
        await store.add_coins(user_id="new", amount=amount)
    assert await store.find_profile("new") is None


@pytest.mark.parametrize("days", [1, 3, 7])
@pytest.mark.parametrize("signed", [False, True])
async def test_boost_uses_single_transaction_and_correct_start(store, monkeypatch, days, signed):
    if signed:
        await sign(store)
    before = await store.add_coins(user_id="10001", amount=BOOST_PRODUCTS[days])
    connect = Mock(wraps=store._connect)
    monkeypatch.setattr(store, "_connect", connect)
    purchase = await store.purchase_boost(user_id="10001", days=days)
    connect.assert_called_once_with()
    assert purchase.success and purchase.cost == BOOST_PRODUCTS[days]
    assert purchase.profile.coins == before.profile.coins - purchase.cost
    start = 25 if signed else 24
    assert purchase.profile.boost_start_date == f"2026-06-{start}"
    assert purchase.profile == await store.find_profile("10001")
    if signed:
        record = await store.get_today_record("10001")
        assert record.total_coins_after == purchase.profile.coins and not record.boost_active
    store.date_key = purchase.profile.boost_start_date
    assert (await sign(store)).record.boost_active


async def test_boost_second_write_failure_rolls_back_wallet_and_dates(store):
    await store.add_coins(user_id="10001", amount=BOOST_PRODUCTS[3])
    before = await sign(store)
    with closing(store._connect()) as conn:
        conn.execute("""
            CREATE TRIGGER fail_record BEFORE UPDATE ON checkin_records
            BEGIN SELECT RAISE(ABORT, 'record failure'); END
        """)
        conn.commit()
    with pytest.raises(sqlite3.IntegrityError, match="record failure"):
        await store.purchase_boost(user_id="10001", days=3)
    assert await store.find_profile("10001") == before.profile
    assert await store.get_today_record("10001") == before.record


@pytest.mark.parametrize("price", [0, 1500])
async def test_theme_requires_ownership_even_if_free(store, price):
    await store.add_coins(user_id="10001", amount=1500)
    before = await sign(store)
    with pytest.raises(ValueError):
        await store.select_theme(user_id="10001", theme_id="blue")
    first = await store.purchase_theme(user_id="10001", theme_id="blue", cost=price)
    assert first.success and not first.already_owned
    assert first.profile.coins == before.profile.coins - price
    assert await store.list_owned_theme_ids("10001") == ("default", "blue")
    again = await store.purchase_theme(user_id="10001", theme_id="blue", cost=price)
    assert again.already_owned
    record = await store.get_today_record("10001")
    assert record.total_coins_after == first.profile.coins
    assert record.template_version == CHECKIN_THEMES["blue"].template_version
    assert record.theme_id == "blue"
    assert (await store.find_user_preference("10001")).current_theme_id == "blue"
    assert await store.select_theme(user_id="10001", theme_id="default") == "default"


async def test_titles_require_unlock_and_achievements_are_idempotent(store):
    profile = replace(await store.get_profile("u"), total_days=30, streak_days=7)
    assert await store.unlock_achievements(profile) == ("first_meeting", "streak_7", "total_30")
    assert await store.unlock_achievements(profile) == ()
    assert (await store.get_user_preference("u")).selected_title_id == "total_30"
    assert await store.select_title(user_id="u", title="七日同行") == "streak_7"
    with pytest.raises(ValueError, match="尚未解锁"):
        await store.select_title(user_id="u", title="千日物语")


async def test_manual_birthday_wins_over_late_qq_lookup(store):
    await store.set_birthday(user_id="u", month=2, day=29, source="manual")
    result = await store.set_qq_birthday_if_not_manual(user_id="u", month=8, day=8)
    assert result.birthday_label == "02-29" and result.birthday_source == "manual"
    assert (await store.clear_birthday("u")).birthday_label == ""


async def test_group_presence_is_separate_from_daily_reward(store):
    first = await sign(store, "a", "1")
    second = await sign(store, "a", "2")
    assert second.duplicate and first.profile == second.profile
    await sign(store, "b", "2")
    store.date_key = "2026-06-25"
    await sign(store, "a", "1")
    await sign(store, "c", "2")
    for kind in ["month", "total", "streak"]:
        group = await store.get_group_ranking(group_id="1", ranking_type=kind)
        assert [(e["user_id"], e["value"]) for e in group["entries"]] == [("a", 2)]
    other = await store.get_group_ranking(group_id="2", ranking_type="today")
    assert [e["user_id"] for e in other["entries"]] == ["c"]
    assert (await store.find_profile("a")).total_days == 2


@pytest.mark.parametrize("existing", [True, False])
async def test_queries_use_read_only_database(plugin, event_factory, store, monkeypatch, existing):
    if existing:
        await sign(store)
    connect = store._connect

    def read_only():
        conn = connect()
        conn.execute("PRAGMA query_only = ON")
        return conn

    monkeypatch.setattr(store, "_connect", read_only)
    event = event_factory()
    status = await plugin.services.checkin_queries.get_status_payload(event)
    rank = await plugin.services.checkin_queries.get_ranking_payload(event)
    shop = await plugin.services.checkin_queries.get_shop_catalog_payload(event)
    assert status["profile_exists"] is existing
    assert rank["self_rank"] == (1 if existing else None)
    assert all("user_id" not in entry for entry in rank["entries"])
    current = [theme for theme in shop["themes"] if theme["current"]]
    assert len(current) == 1 and current[0]["owned"] and current[0]["theme_id"] == "default"
    assert (await store.find_profile("10001") is not None) == existing


@pytest.mark.parametrize(
    "delivery,expected",
    [
        (DeliveryStatus.CONFIRMED, "ok"),
        (DeliveryStatus.ACCEPTED, "ok"),
        (DeliveryStatus.UNKNOWN, "delivery_unknown"),
        (DeliveryStatus.TIMED_OUT, "delivery_unknown"),
    ],
)
async def test_full_flow_is_serialized_through_delivery(plugin, event_factory, delivery, expected):
    entered = asyncio.Event()
    resume = asyncio.Event()

    async def prepare(event, card, duplicate, cache, policy):
        card.path = cache.root / "card.jpg"

    async def deliver(*args):
        entered.set()
        await resume.wait()
        return delivery

    checkin_service = plugin.services.checkin_service
    checkin_service.prepare_record_content = AsyncMock(side_effect=lambda event, r, **kw: r)
    checkin_service.prepare_daily_card = prepare
    checkin_service.deliver_daily_card = AsyncMock(side_effect=deliver)
    checkin_service.settle_checkin = AsyncMock(wraps=checkin_service.settle_checkin)
    first = asyncio.create_task(checkin_service.run_checkin(event_factory()))
    await asyncio.wait_for(entered.wait(), timeout=3)
    second = asyncio.create_task(checkin_service.run_checkin(event_factory(group="200")))
    await asyncio.sleep(0)
    try:
        assert checkin_service.settle_checkin.await_count == 1
    finally:
        resume.set()
    for result in await asyncio.gather(first, second):
        assert isinstance(result, CheckinOutcome)
        assert result.status == expected and result.delivery_status is delivery
        assert result.profile.total_days == 1
    assert checkin_service.settle_checkin.await_count == 2


async def test_paid_refresh_is_atomic_with_daily_record(store):
    details = dict(
        user_id="10001",
        cost=10,
        mode="pixiv_daily",
        source="ranking:day",
        illust_id="445566",
        title="Blue Sky",
        author="Alice",
    )
    await store.add_coins(user_id="10001", amount=100)
    before = await store.find_profile("10001")
    assert not (await store.purchase_background_refresh(**details)).success
    assert await store.find_profile("10001") == before
    checked = await sign(store)
    purchase = await store.purchase_background_refresh(**details)
    assert purchase.success and purchase.record == await store.get_today_record("10001")
    assert purchase.profile.coins == checked.profile.coins - 10
    assert purchase.record.total_coins_after == purchase.profile.coins
    assert purchase.record.background_illust_id == "445566"


@pytest.mark.parametrize("source", ["ai", "hitokoto"])
async def test_greeting_can_upgrade_local_once_but_cannot_replace_remote(store, source):
    await sign(store)

    async def update(text, origin):
        return await store.update_record_content(
            user_id="10001",
            date_key=store.date_key,
            event_key="summer",
            event_label="夏天",
            greeting=text,
            greeting_source=origin,
            secondary_note="note",
            template_version="default:1",
        )

    local = await update("本地问候", "local")
    assert await update("第二次本地问候", "local") == local
    remote = await update("远程问候", source)
    assert remote.greeting == "远程问候" and remote.greeting_source == source
    assert await update("重复请求", source) == remote
    assert await update("回退", "local") == remote


async def test_structured_error_and_text_fallback_preserve_award(plugin, event_factory, store):
    event = event_factory()
    plugin.checkin_cache = None
    plugin.services.checkin_service.prepare_record_content = AsyncMock(side_effect=lambda event, r, **kw: r)
    outcome = await plugin.services.checkin_service.run_checkin(event)
    assert outcome.status == "completed_with_notice" and outcome.message
    assert outcome.delivery_status is None
    assert outcome.profile == await store.find_profile("10001")
    plugin.checkin_store = None
    error = await plugin.services.checkin_service.run_checkin(event)
    assert error.status == "error" and error.profile is None
    event.send.assert_not_called()


async def test_refresh_encoding_failure_releases_real_claim_without_charge(
    plugin, store, image_index, event_factory, monkeypatch
):
    await sign(store)
    await store.add_coins(user_id="10001", amount=300)
    before = await store.get_profile("10001")
    event = event_factory()
    claims = []

    def fail_encoding(path):
        claims.extend(tuple(row) for row in image_index._get_conn().execute(
            "SELECT feature, source_key FROM image_usage"
        ))
        return ""

    monkeypatch.setattr("astrbot_plugin_get_px.checkin.shop._file_to_data_url", fail_encoding)
    message = await plugin.services.checkin_shop.run_refresh_background_locked(event, "10001")
    assert message == "新背景无法处理，本次不扣金币，请稍后重试"
    assert len(claims) == 1 and claims[0][0] == "checkin_pending"
    assert claims[0][1].startswith("checkin:inflight:")
    assert not image_index._get_conn().execute("SELECT 1 FROM image_usage").fetchall()
    assert await store.get_profile("10001") == before
    event.send.assert_not_awaited()


async def test_calendar_outcome_and_direct_services(store, image_index, event_factory, tmp_path, monkeypatch):
    from types import SimpleNamespace

    from PIL import Image

    from astrbot_plugin_get_px.checkin.application import CheckinService
    from astrbot_plugin_get_px.checkin.cache import CheckinCardCache
    from astrbot_plugin_get_px.checkin.calendar import CalendarOutcome
    from astrbot_plugin_get_px.checkin.models import CardBackground
    from astrbot_plugin_get_px.checkin.commands import CheckinCommandService
    from astrbot_plugin_get_px.checkin.application import CheckinQueryService
    from astrbot_plugin_get_px.checkin.rules import CheckinRewardSettings
    from astrbot_plugin_get_px.checkin.shop import CheckinShopService
    from astrbot_plugin_get_px.pixiv.safety import ContentSafetyPolicy

    monkeypatch.setattr("astrbot_plugin_get_px.checkin.store.CheckinStore.today_key", store.today_key)
    enabled = True

    async def check_enabled(_event):
        return (enabled, "" if enabled else "签到功能已关闭")

    async def policy(_event=None):
        return ContentSafetyPolicy(
            general_only_enabled=True,
            match_mode="严格",
            custom_terms=(),
            blacklisted_illust_ids=(),
        )

    async def render_jpeg(*_a, **_kw):
        path = tmp_path / "cal.jpg"
        Image.new("RGB", (1600, 900), "navy").save(path)
        return str(path)

    cfg = {
        "checkin_enabled": True,
        "checkin_bot_name": "neko",
        "checkin_greeting_mode": "local",
        "checkin_background_refresh_cost": 100,
        "checkin_theme_cost": 1500,
        "checkin_background_mode": "pixiv_daily",
        "checkin_card_quality_tier": "省流量",
        "checkin_avatar_enabled": False,
    }
    host = SimpleNamespace(
        services=SimpleNamespace(
            checkin_store=store,
            checkin_cache=CheckinCardCache(tmp_path / "cache"),
            image_index=image_index,
            holiday_calendar=None,
            checkin_greeting=None,
            html_render=AsyncMock(side_effect=render_jpeg),
            downloader=SimpleNamespace(download=AsyncMock(), download_for_send=AsyncMock()),
            recent_artworks=None,
        ),
        data_dir=tmp_path,
        _cfg_bool=lambda k, d: bool(cfg.get(k, d)),
        _cfg_str=lambda k, d: str(cfg.get(k, d)),
        _cfg_int=lambda k, d, lo, hi: max(lo, min(hi, int(cfg.get(k, d)))),
        _cfg_float=lambda k, d, lo, hi: max(lo, min(hi, float(cfg.get(k, d)))),
        _cfg_get=lambda k, d=None: cfg.get(k, d),
        reward_settings=lambda: CheckinRewardSettings(),
        checkin_enabled_for=check_enabled,
        safety_policy=policy,
    )

    checkin_service = CheckinService(host)
    query_service = CheckinQueryService(host)
    shop_service = CheckinShopService(host, query_service=query_service, checkin_service=checkin_service)
    cmd_service = CheckinCommandService(host, query_service=query_service, checkin_service=checkin_service)
    cmd_service.renderer.prepare_calendar_background = AsyncMock(return_value=CardBackground(mode="fallback"))

    # Direct CheckinService invocation without a Star plugin (text fallback since no background fetch mock).
    event = event_factory()
    checkin_service.renderer.prepare_background = AsyncMock(return_value=CardBackground(mode="fallback"))
    checkin_service.renderer.render_card_with_fallback = AsyncMock(side_effect=RuntimeError("skip-render"))
    outcome = await checkin_service.run_checkin(event)
    assert outcome.status == "completed_with_notice" and outcome.profile.total_days == 1

    # Direct CheckinShopService invocation without a Star plugin.
    assert "签到商店" in shop_service.build_shop_text()
    assert "金币不足" in await shop_service.buy_boost(event, "1")
    await store.add_coins(user_id="10001", amount=200)
    assert "成功" in await shop_service.buy_boost(event, "1")

    # Shop refresh failure must not release another owner's checkin_pending claim.
    await store.add_coins(user_id="10001", amount=100)
    scope = event_scope(event)
    assert await image_index.claim_usage(
        scope=scope, illust_id="777", feature="checkin_pending", user_id="other", owner="other-owner"
    )
    shop_service.renderer.prepare_background = AsyncMock(
        return_value=CardBackground(
            mode="pixiv_daily",
            source="pixiv:recommended",
            illust_id="777",
            image_path="",
        )
    )
    release = AsyncMock(wraps=shop_service.renderer.release_background_claim)
    monkeypatch.setattr(shop_service.renderer, "release_background_claim", release)
    message = await shop_service.run_refresh_background_locked(event, "10001")
    assert message == "新背景无法处理，本次不扣金币，请稍后重试"
    shop_service.renderer.prepare_background.assert_awaited_once()
    owner = shop_service.renderer.prepare_background.await_args.kwargs["owner"]
    assert owner and owner != "other-owner"
    release.assert_awaited_once_with(
        event, shop_service.renderer.prepare_background.return_value, owner=owner
    )
    assert [tuple(row) for row in image_index._get_conn().execute(
        "SELECT feature, source_key FROM image_usage WHERE illust_id='777'"
    )] == [("checkin_pending", "checkin:inflight:other-owner")]
    assert await image_index.get_used_illust_ids(scope, feature="checkin") == {"777"}

    # Structured CalendarOutcome: ok (miss then hit), invalid_request, disabled, unavailable.
    first = await cmd_service.build_and_send_calendar(event, "2026-06")
    assert isinstance(first, CalendarOutcome)
    assert first.status == "ok" and first.month == "2026-06" and not first.cache_hit
    assert first.record_count == 1 and first.background_mode == "fallback"
    second = await cmd_service.build_and_send_calendar(event, "2026-06")
    assert second.status == "ok" and second.cache_hit is True
    bad = await cmd_service.build_and_send_calendar(event, "2026-13")
    assert bad.status == "invalid_request"
    enabled = False
    disabled = await cmd_service.build_and_send_calendar(event, "2026-06")
    assert disabled.status == "disabled"
    enabled = True
    host.services = SimpleNamespace(**{**host.services.__dict__, "checkin_store": None})
    unavailable = await cmd_service.build_and_send_calendar(event, "2026-06")
    assert unavailable.status == "unavailable"
