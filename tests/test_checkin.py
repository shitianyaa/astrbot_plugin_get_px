"""每日结算、商店事务与只读查询。"""

import asyncio
import sqlite3
import threading
from contextlib import asynccontextmanager, closing
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from PIL import Image

from astrbot_plugin_get_px.checkin import BOOST_PRODUCTS, ActiveCoinHoldError, CheckinStore, records
from astrbot_plugin_get_px.checkin.rules import CheckinRewardSettings, calculate_checkin_reward
from astrbot_plugin_get_px.checkin.models import CHECKIN_THEMES
from astrbot_plugin_get_px.pixiv.client import PixivPage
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


async def test_concurrent_spending_and_credit_preserve_default_theme(store):
    credit = await store.add_coins(user_id="new", amount=40)
    assert credit.success and credit.profile.coins == 40
    assert await store.list_owned_theme_ids("new") == ("default",)
    spends = await asyncio.gather(*(store.spend_coins(user_id="new", cost=30) for _ in range(2)))
    assert sum(s.success for s in spends) == 1
    assert (await store.find_profile("new")).coins == 10
    credit = await store.add_coins(user_id="new", amount=30)
    assert credit.cost == 30 and credit.profile.coins == 40
    assert await store.list_owned_theme_ids("new") == ("default",)


@pytest.mark.parametrize("amount", [0, -1, True, 1.5])
async def test_invalid_credit_creates_no_profile(store, amount):
    with pytest.raises(ValueError):
        await store.add_coins(user_id="new", amount=amount)
    assert await store.find_profile("new") is None


@pytest.mark.parametrize("days", [1, 3, 7])
@pytest.mark.parametrize("signed", [False, True])
async def test_boost_charges_once_and_preserves_daily_record(store, days, signed):
    if signed:
        original = (await sign(store)).record
    before = await store.add_coins(user_id="10001", amount=BOOST_PRODUCTS[days])
    purchase = await store.purchase_boost(user_id="10001", days=days)
    assert purchase.success and purchase.cost == BOOST_PRODUCTS[days]
    assert purchase.profile.coins == before.profile.coins - purchase.cost
    start = 25 if signed else 24
    assert purchase.profile.boost_start_date == f"2026-06-{start}"
    assert purchase.profile == await store.find_profile("10001")
    if signed:
        record = await store.get_today_record("10001")
        assert record == original and not record.boost_active
    store.date_key = purchase.profile.boost_start_date
    assert (await sign(store)).record.boost_active


async def test_theme_grant_failure_rolls_back_wallet_and_ownership(store):
    before = await sign(store)
    with closing(store._connect()) as conn:
        conn.execute("""
            CREATE TRIGGER fail_grant BEFORE INSERT ON checkin_user_themes
            WHEN NEW.theme_id = 'blue'
            BEGIN SELECT RAISE(ABORT, 'grant failure'); END
        """)
        conn.commit()
    with pytest.raises(sqlite3.IntegrityError, match="grant failure"):
        await store.purchase_theme(user_id="10001", theme_id="blue", cost=1)
    assert await store.find_profile("10001") == before.profile
    assert await store.list_owned_theme_ids("10001") == ("default",)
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
    assert record.total_coins_after == before.record.total_coins_after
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


@pytest.mark.parametrize("pending,success", [
    (DeliveryStatus.UNKNOWN, DeliveryStatus.CONFIRMED),
    (DeliveryStatus.TIMED_OUT, DeliveryStatus.ACCEPTED),
])
async def test_checkin_serializes_delivery_and_reuses_unconfirmed_card(
    plugin, daily_event, image_index, monkeypatch, pending, success
):
    entered, resume = asyncio.Event(), asyncio.Event()
    event = daily_event()

    async def submit(target, *args, **kwargs):
        if target is event:
            entered.set()
            await resume.wait()
            return pending
        return success

    send = AsyncMock(side_effect=submit)
    monkeypatch.setattr("astrbot_plugin_get_px.checkin.application.send_once", send)
    service = plugin.services.checkin_service
    service.settle_checkin = AsyncMock(wraps=service.settle_checkin)
    first = asyncio.create_task(service.run_checkin(event))
    await asyncio.wait_for(entered.wait(), timeout=3)
    second = asyncio.create_task(service.run_checkin(daily_event("200")))
    await asyncio.sleep(0)
    try:
        assert service.settle_checkin.await_count == 1
    finally:
        resume.set()
    initial, retry = await asyncio.gather(first, second)
    assert initial.status == "delivery_unknown" and initial.delivery_status is pending
    assert retry.status == "ok" and retry.delivery_status is success
    assert retry.profile.total_days == 1 and retry.profile.coins == initial.profile.coins
    assert service.settle_checkin.await_count == send.await_count == 2
    assert len(await image_index.get_used_illust_ids(event_scope(event), feature="checkin")) == 1
    plugin.html_render.assert_awaited_once()
    plugin.downloader.download_for_send.assert_awaited_once()


async def test_hold_token_bound_to_user_and_order_and_capped_by_reservation(store):
    user = "10001"
    params = dict(user_id=user, unit_cost=20, requested_count=3, allow_partial=True)
    assert (await store.acquire_image_hold(**params)).status == "insufficient"
    assert await store.find_profile(user) is None
    await store.add_coins(user_id=user, amount=45)
    hold = await store.acquire_image_hold(**params)
    assert (hold.reserved_count, hold.reserved_coins, hold.available) == (2, 40, 5)
    assert (await store.acquire_image_hold(**params)).status == "busy"
    for uid, token, cost in [
        ("other", hold.owner, 20), (user, "stale", 20), (user, hold.owner, 41),
        (user, hold.owner, True), (user, hold.owner, -1),
    ]:
        with pytest.raises(ValueError):
            await store.settle_image_hold(user_id=uid, owner=token, actual_cost=cost)
        assert await store.get_balance_snapshot(user) == (45, 40)
    await store.settle_image_hold(user_id=user, owner=hold.owner, actual_cost=20)
    next_hold = await store.acquire_image_hold(**params)
    assert not await store.release_image_hold(user_id=user, owner=hold.owner)
    with pytest.raises(ValueError):
        await store.settle_image_hold(user_id=user, owner=hold.owner, actual_cost=20)
    assert await store.get_balance_snapshot(user) == (25, 20)
    await store.settle_image_hold(user_id=user, owner=next_hold.owner, actual_cost=0)
    assert await store.get_balance_snapshot(user) == (25, 0)


async def test_hold_protects_all_purchases_and_allows_spending_exact_remainder(store):
    checked = await sign(store)
    user = checked.profile.user_id
    await store.add_coins(user_id=user, amount=200)
    params = dict(user_id=user, unit_cost=200, requested_count=1, allow_partial=False)
    hold = await store.acquire_image_hold(**params)
    available = checked.profile.coins
    assert not (await store.purchase_boost(user_id=user, days=1)).success
    assert not (await store.spend_coins(user_id=user, cost=available + 1)).success
    denied = await store.purchase_theme(user_id=user, theme_id="red", cost=available + 1)
    assert not denied.success and "预留" in denied.message
    refresh = await store.purchase_background_refresh(
        user_id=user, cost=available + 1, mode="pixiv_daily", source="day",
        illust_id="42", title="test", author="A",
    )
    assert not refresh.success and refresh.record == checked.record
    assert (await store.purchase_theme(user_id=user, theme_id="blue", cost=available)).success
    assert (await store.purchase_theme(user_id=user, theme_id="blue", cost=999)).already_owned
    assert (await store.purchase_theme(user_id=user, theme_id="red", cost=0)).success
    assert await store.get_balance_snapshot(user) == (200, 200)
    assert (await store.settle_image_hold(user_id=user, owner=hold.owner, actual_cost=200)).success
    assert await store.get_balance_snapshot(user) == (0, 0)
    assert (await store.get_today_record(user)).total_coins_after == available


@asynccontextmanager
async def pause_wallet_io(monkeypatch, operation, request):
    """让真实 SQLite 操作在返回到调用方前暂停，以便安排并发请求。"""
    entered, resume = threading.Event(), threading.Event()
    original = getattr(records, operation)

    def pause(*args, **kwargs):
        result = original(*args, **kwargs)
        entered.set()
        assert resume.wait(5)
        return result

    with monkeypatch.context() as patch:
        patch.setattr(records, operation, pause)
        task = asyncio.create_task(request)
        try:
            assert await asyncio.to_thread(entered.wait, 3)
            yield task
        finally:
            resume.set()


@pytest.mark.parametrize("hold_first", [True, False])
async def test_hold_and_purchase_serialize_across_stores(store, tmp_path, monkeypatch, hold_first):
    other = CheckinStore(tmp_path)
    await store.add_coins(user_id="u", amount=250)

    def reserve():
        return store.acquire_image_hold(
            user_id="u", unit_cost=20, requested_count=3, allow_partial=False
        )

    def purchase():
        return other.purchase_boost(user_id="u", days=1)

    first, second = (reserve, purchase) if hold_first else (purchase, reserve)
    operation = "find_profile" if hold_first else "purchase_boost"
    async with pause_wallet_io(monkeypatch, operation, first()) as task:
        waiting = asyncio.create_task(second())
        await asyncio.sleep(0)
        assert not waiting.done()
    results = await asyncio.wait_for(asyncio.gather(task, waiting), 5)
    hold, bought = results if hold_first else reversed(results)
    if hold_first:
        assert hold.status == "acquired" and not bought.success
        with pytest.raises(ActiveCoinHoldError):
            await other.import_snapshot(await other.export_snapshot())
        await store.settle_image_hold(user_id="u", owner=hold.owner, actual_cost=60)
    else:
        assert bought.success and hold.status == "insufficient"
    assert await other.get_balance_snapshot("u") == (190 if hold_first else 50, 0)


async def test_cancelled_sql_keeps_hold_until_worker_exits(store, monkeypatch):
    await store.add_coins(user_id="u", amount=50)
    hold = await store.acquire_image_hold(
        user_id="u", unit_cost=20, requested_count=2, allow_partial=False
    )
    debit = store.settle_image_hold(user_id="u", owner=hold.owner, actual_cost=20)
    async with pause_wallet_io(monkeypatch, "spend_coins", debit) as task:
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        read = asyncio.create_task(store.get_balance_snapshot("u"))
        await asyncio.sleep(0)
        assert not read.done() and not task.done() and store.has_active_image_hold("u")
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await asyncio.wait_for(read, 3) == (30, 0)


async def test_refresh_rechecks_date_after_lock_wait(store, monkeypatch):
    first = await sign(store)
    store.date_key = "2026-06-25"
    second = await sign(store)
    store.date_key = first.record.date_key
    async with pause_wallet_io(monkeypatch, "find_profile", store.find_profile("10001")) as read:
        refresh = asyncio.create_task(store.purchase_background_refresh(
            user_id="10001", cost=1, mode="pixiv_daily", source="day",
            illust_id="42", title="test", author="A", expected_date_key=first.record.date_key,
        ))
        await asyncio.sleep(0)
        store.date_key = second.record.date_key
    _, result = await asyncio.wait_for(asyncio.gather(read, refresh), 5)
    assert not result.success and "跨天" in result.message
    assert await store.find_profile("10001") == second.profile
    assert await store.get_today_record("10001") == second.record
    store.date_key = first.record.date_key
    assert await store.get_today_record("10001") == first.record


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
    assert f"当前余额 {purchase.profile.coins}" in purchase.message
    assert purchase.record.total_coins_after == checked.record.total_coins_after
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


@pytest.mark.parametrize("cancel_after_commit", [False, True])
async def test_paid_background_survives_theme_change(
    plugin, store, daily_event, illust_factory, monkeypatch, cancel_after_commit
):
    event = daily_event()
    service = plugin.services.checkin_service
    plugin.client.query_page.side_effect = [
        PixivPage([illust_factory(21)]), PixivPage([illust_factory(22)])
    ]
    assert (await service.run_checkin(event)).status == "ok"
    await store.add_coins(user_id="10001", amount=300)
    balance = (await store.find_profile("10001")).coins
    refresh = plugin.services.checkin_shop.refresh_background
    if cancel_after_commit:
        purchase = store.purchase_background_refresh

        async def cancel(**kwargs):
            assert (await purchase(**kwargs)).success
            raise asyncio.CancelledError

        monkeypatch.setattr(store, "purchase_background_refresh", cancel)
        with pytest.raises(asyncio.CancelledError):
            await refresh(event)
        event.send.assert_awaited_once()
    else:
        assert await refresh(event) is None
        assert event.send.await_count == 2

    await store.purchase_theme(user_id="10001", theme_id="red", cost=0)
    result = await service.run_checkin(event)
    assert result.status == "ok" and result.profile.coins == balance - 100
    data = plugin.html_render.await_args.args[1]
    assert data["theme_code"] == "02" and data["artwork_id"] == "22"
    assert data["artwork_url"] != plugin.html_render.await_args_list[0].args[1]["artwork_url"]
    assert plugin.client.query_page.await_count == plugin.downloader.download_for_send.await_count == 2
    plugin.client.illust_detail.assert_not_awaited()


async def test_refresh_rechecks_budget_after_preview(
    plugin, store, event_factory, monkeypatch, image_index
):
    checked = await sign(store)
    await store.add_coins(user_id="10001", amount=150 - checked.profile.coins)
    event = event_factory()
    entered, resume = asyncio.Event(), asyncio.Event()
    purchase = store.purchase_background_refresh

    async def pause_before_write(**kwargs):
        assert kwargs["expected_date_key"] == checked.record.date_key
        entered.set()
        await resume.wait()
        return await purchase(**kwargs)

    monkeypatch.setattr(store, "purchase_background_refresh", pause_before_write)
    refresh = asyncio.create_task(plugin.services.checkin_shop.refresh_background(event))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        hold = await store.acquire_image_hold(
            user_id="10001", unit_cost=20, requested_count=4, allow_partial=False
        )
    finally:
        resume.set()
    assert "当前可用 70" in await refresh
    assert await store.get_today_record("10001") == checked.record
    assert await store.get_balance_snapshot("10001") == (150, 80)
    assert not await image_index.get_used_illust_ids(event_scope(event), feature="checkin")
    event.send.assert_not_awaited()
    await store.release_image_hold(user_id="10001", owner=hold.owner)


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

    monkeypatch.setattr("astrbot_plugin_get_px.checkin.card._file_to_data_url", fail_encoding)
    renderer = plugin.services.checkin_renderer
    release = AsyncMock(wraps=renderer.release_background_claim)
    monkeypatch.setattr(renderer, "release_background_claim", release)
    message = await plugin.services.checkin_shop.run_refresh_background_locked(event, "10001")
    assert message == "新背景无法处理，本次不扣金币，请稍后重试"
    release.assert_awaited_once()
    owner = release.await_args.kwargs["owner"]
    assert owner and claims == [("checkin_pending", f"checkin:inflight:{owner}")]
    assert not image_index._get_conn().execute("SELECT 1 FROM image_usage").fetchall()
    assert await store.get_profile("10001") == before
    event.send.assert_not_awaited()


async def test_calendar_outcome_and_direct_services(store, image_index, event_factory, tmp_path, monkeypatch):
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

    async def render_jpeg(*_a, **_kw):
        path = tmp_path / "cal.jpg"
        Image.new("RGB", (1600, 900), "navy").save(path)
        return str(path)

    cfg = {"checkin_enabled": True, "checkin_greeting_mode": "local", "checkin_avatar_enabled": False}
    host = SimpleNamespace(
        services=SimpleNamespace(
            checkin_store=store,
            checkin_cache=CheckinCardCache(tmp_path / "cache"),
            image_index=image_index,
            html_render=AsyncMock(side_effect=render_jpeg),
        ),
        data_dir=tmp_path,
        _cfg_bool=lambda k, d: bool(cfg.get(k, d)),
        _cfg_str=lambda k, d: str(cfg.get(k, d)),
        _cfg_int=lambda k, d, lo, hi: d,
        _cfg_float=lambda k, d, lo, hi: d,
        _cfg_get=cfg.get,
        reward_settings=CheckinRewardSettings,
        checkin_enabled_for=check_enabled,
        safety_policy=AsyncMock(return_value=ContentSafetyPolicy(match_mode="严格")),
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
