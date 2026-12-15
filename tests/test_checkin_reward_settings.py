from __future__ import annotations

from contextlib import closing
import hashlib
import math
import random
import sys
import tempfile
from dataclasses import replace
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from astrbot_plugin_get_px.checkin import CheckinProfile, CheckinStore
from astrbot_plugin_get_px.checkin.rules import (
    BASE_AFFECTION_MAX,
    BASE_AFFECTION_MIN,
    BASE_COIN_MAX,
    BASE_COIN_MIN,
    CheckinRewardSettings,
    calculate_checkin_reward,
    daily_base_reward,
    daily_note,
    normalize_reward_settings,
    recorded_streak_event,
)
from astrbot_plugin_get_px.checkin.content import resolve_checkin_content
from astrbot_plugin_get_px.checkin.card import _default_badges
from astrbot_plugin_get_px.checkin.models import CheckinResult
import astrbot_plugin_get_px.checkin.commands as command_module
import astrbot_plugin_get_px.checkin.record_store as record_store_module
import astrbot_plugin_get_px.main as main_module
from astrbot_plugin_get_px.main import GetPxPlugin


class FrozenStore(CheckinStore):
    date_key = "2026-06-24"

    def today_key(self):
        return self.date_key

    def now_iso(self):
        return f"{self.date_key}T12:00:00+08:00"


class ConfiguredStore(FrozenStore):
    async def checkin(self, **kwargs):
        self.received_reward_settings = kwargs.get("reward_settings")
        return CheckinResult(
            profile=profile(user_id=kwargs["user_id"]), record=None, duplicate=False
        )


class MinimalEvent:
    def get_sender_id(self):
        return "config-user"

    def get_sender_name(self):
        return "tester"

    def get_group_id(self):
        return ""

    def get_platform_name(self):
        return ""

    def plain_result(self, text):
        return text


class ViewModelCacheKey:
    def cache_key(self, *, view_model, **_kwargs):
        return view_model


def profile(
    *,
    user_id: str = "reward-user",
    affection: float = 0,
    streak_days: int = 0,
    total_days: int = 0,
    last_checkin_date: str = "",
    boost: bool = False,
) -> CheckinProfile:
    return CheckinProfile(
        user_id=user_id,
        coins=0,
        affection=affection,
        total_days=total_days,
        streak_days=streak_days,
        last_checkin_date=last_checkin_date,
        boost_start_date="2026-06-24" if boost else "",
        boost_until_date="2026-06-24" if boost else "",
        repeat_penalty_date="",
        repeat_penalty_total=0,
        created_at="2026-01-01T00:00:00+08:00",
        updated_at="2026-06-23T00:00:00+08:00",
    )


def preview(profile_value: CheckinProfile, *, date_key: str, policy=None):
    return GetPxPlugin._build_checkin_preview_record(
        profile=profile_value,
        date_key=date_key,
        now=f"{date_key}T12:00:00+08:00",
        username="tester",
        bot_name="neko",
        reward_settings=policy,
    )


def legacy_draw(user_id: str, date_key: str) -> tuple[int, float]:
    seed_text = f"checkin-reward|{date_key}|{user_id}"
    seed = int.from_bytes(hashlib.sha256(seed_text.encode()).digest()[:8], "big")
    rng = random.Random(seed)
    return rng.randint(BASE_COIN_MIN, BASE_COIN_MAX), round(
        rng.uniform(BASE_AFFECTION_MIN, BASE_AFFECTION_MAX), 2
    )


def test_default_rng_matches_independent_legacy_reference():
    for user_id in (f"user-{i}" for i in range(27)):
        for date_key in ("2026-01-01", "2026-06-24", "2026-12-31"):
            assert daily_base_reward(user_id, date_key) == legacy_draw(
                user_id, date_key
            )


def test_preview_custom_ranges_are_seeded_and_do_not_change_base_affection(
    monkeypatch,
):
    monkeypatch.setattr(command_module, "daily_base_reward", daily_base_reward)
    ranges = (
        (0, 0),
        (17, 17),
        (0, 1),
        (100, 200),
        (0, 10000),
    )
    for coin_min, coin_max in ranges:
        settings = CheckinRewardSettings(
            coin_min=coin_min,
            coin_max=coin_max,
            affection_bonus_enabled=False,
            affection_bonus_step_percent=0,
        )
        for user_id, date_key in (
            ("one", "2026-01-01"),
            ("two", "2026-06-24"),
            ("three", "2026-12-31"),
        ):
            record = preview(
                profile_value=profile(user_id=user_id),
                date_key=date_key,
                policy=settings,
            )
            reference_affection = legacy_draw(user_id, date_key)[1]
            seed = int.from_bytes(
                hashlib.sha256(
                    f"checkin-reward|{date_key}|{user_id}".encode()
                ).digest()[:8],
                "big",
            )
            expected_coins = random.Random(seed).randint(coin_min, coin_max)
            assert record.base_affection == reference_affection
            # A custom range is drawn using the record's user ID, so reproduce with it.
            record_seed = seed
            assert coin_min <= record.base_coins <= coin_max
            assert record.base_coins == random.Random(record_seed).randint(
                coin_min, coin_max
            )
            assert record == preview(
                profile_value=profile(user_id=user_id),
                date_key=date_key,
                policy=settings,
            )
            assert record.base_coins == expected_coins


@pytest.mark.asyncio
async def test_store_and_preview_share_custom_reward_and_duplicate_ignores_policy(
    monkeypatch,
):
    monkeypatch.setattr(
        record_store_module, "_daily_base_reward", lambda _user, _date: (81, 0.55)
    )
    monkeypatch.setattr(
        command_module, "daily_base_reward", lambda _user, _date: (81, 0.55)
    )
    settings = CheckinRewardSettings(
        affection_bonus_enabled=True,
        affection_bonus_step_percent=20,
        coin_min=81,
        coin_max=81,
        streak_step_days=3,
        streak_coin_bonus=7,
        streak_coin_bonus_max=10,
        streak_affection_bonus=0.15,
        streak_affection_bonus_max=0.20,
    )
    with tempfile.TemporaryDirectory() as temp_dir:
        store = FrozenStore(temp_dir)
        store._get_or_create_profile_sync("reward-user")
        with closing(store._connect()) as conn:
            conn.execute(
                "UPDATE checkin_users SET affection=10, total_days=5, "
                "streak_days=5, last_checkin_date='2026-06-23', "
                "boost_start_date='2026-06-24', boost_until_date='2026-06-24' "
                "WHERE user_id='reward-user'"
            )
            conn.commit()
        before = await store.get_profile("reward-user")
        preview_record = preview(
            before, date_key=store.date_key, policy=settings
        )
        stored = await store.checkin(
            user_id="reward-user",
            username="tester",
            bot_name="neko",
            reward_settings=settings,
        )
        assert stored.record == preview_record
        assert stored.record.coins_reward == 109
        assert stored.record.affection_reward == 1.50
        assert stored.record.note == "连续 6 天，奖励加成已生效"
        duplicate = await store.checkin(
            user_id="reward-user",
            username="tester",
            bot_name="neko",
            reward_settings=object(),
        )
        assert duplicate.duplicate and duplicate.record == stored.record


@pytest.mark.asyncio
async def test_default_direct_store_and_preview_callers_keep_legacy_affinity_disabled(
    monkeypatch,
):
    monkeypatch.setattr(
        record_store_module, "_daily_base_reward", lambda _user, _date: (80, 0.5)
    )
    monkeypatch.setattr(
        command_module, "daily_base_reward", lambda _user, _date: (80, 0.5)
    )
    existing = profile(affection=140)
    record = preview(existing, date_key="2026-06-24")
    assert record.coins_reward == 80
    with tempfile.TemporaryDirectory() as temp_dir:
        store = FrozenStore(temp_dir)
        store._get_or_create_profile_sync("reward-user")
        with closing(store._connect()) as conn:
            conn.execute("UPDATE checkin_users SET affection=140 WHERE user_id='reward-user'")
            conn.commit()
        result = await store.checkin(
            user_id="reward-user", username="tester", bot_name="neko"
        )
        assert result.record.coins_reward == 80


def test_direct_policy_strict_validation_and_native_config_normalization():
    invalid = (
        {"coin_min": True},
        {"coin_min": -1},
        {"coin_max": 10001},
        {"coin_min": 101, "coin_max": 100},
        {"affection_bonus_enabled": 1},
        {"affection_bonus_step_percent": True},
        {"affection_bonus_step_percent": 26},
        {"streak_step_days": 0},
        {"streak_affection_bonus": math.nan},
        {"streak_affection_bonus": 0.001},
        {"streak_affection_bonus_max": math.inf},
    )
    for values in invalid:
        with pytest.raises(ValueError):
            CheckinRewardSettings(**values)
    assert CheckinRewardSettings(streak_coin_bonus=1, streak_coin_bonus_max=0)
    assert CheckinRewardSettings(streak_affection_bonus=0, streak_affection_bonus_max=0)
    assert CheckinRewardSettings(coin_min=0, coin_max=0)

    normalized, issues = normalize_reward_settings(
        {
            "coin_min": 101,
            "coin_max": 100,
            "affection_bonus_enabled": 1,
            "affection_bonus_step_percent": 30,
            "streak_step_days": True,
            "streak_affection_bonus": 0.001,
        }
    )
    assert normalized.coin_min == 50 and normalized.coin_max == 100
    assert normalized.affection_bonus_enabled is True
    assert normalized.affection_bonus_step_percent == 5
    assert normalized.streak_step_days == 7
    assert normalized.streak_affection_bonus == 0.10
    assert {issue.split(":", 1)[0] for issue in issues} >= {
        "coin_min/coin_max",
        "affection_bonus_enabled",
        "affection_bonus_step_percent",
        "streak_step_days",
        "streak_affection_bonus",
    }


def test_streak_milestone_requires_real_streak_component_increase():
    base = dict(affection_bonus_enabled=False, affection_bonus_step_percent=0,
                streak_step_days=3, streak_coin_bonus=7, streak_coin_bonus_max=10,
                streak_affection_bonus=0.15, streak_affection_bonus_max=0.20)
    policy = CheckinRewardSettings(**base)
    third_day = calculate_checkin_reward(
        user_id="u", date_key="2026-01-03", base_coins=81, base_affection=.55,
        streak_days=3, affection=20, boost_active=False, reward_settings=policy,
    )
    sixth_day = calculate_checkin_reward(
        user_id="u", date_key="2026-01-06", base_coins=81, base_affection=.55,
        streak_days=6, affection=20, boost_active=False, reward_settings=policy,
    )
    ninth_day = calculate_checkin_reward(
        user_id="u", date_key="2026-01-09", base_coins=81, base_affection=.55,
        streak_days=9, affection=20, boost_active=False, reward_settings=policy,
    )
    assert third_day.streak_milestone and sixth_day.streak_milestone
    assert not ninth_day.streak_milestone
    zero = CheckinRewardSettings(**(base | {
        "streak_coin_bonus": 0,
        "streak_coin_bonus_max": 0,
        "streak_affection_bonus": 0,
        "streak_affection_bonus_max": 0,
    }))
    for streak in (3, 6, 7, 14):
        result = calculate_checkin_reward(
            user_id="u", date_key="2026-01-03", base_coins=81, base_affection=.55,
            streak_days=streak, affection=200, boost_active=False, reward_settings=zero,
        )
        assert not result.streak_milestone
        assert daily_note("u", "2026-01-03", streak, milestone=False) != (
            f"连续 {streak} 天，奖励加成已生效"
        )
    assert daily_note("u", "2026-01-07", 7) == "连续 7 天，奖励加成已生效"


@pytest.mark.parametrize(
    ("affection", "steps"),
    [(-10, 0), (-0.01, 0), (0, 0), (9.99, 0), (10, 1), (29.99, 1),
     (30, 2), (69.99, 2), (70, 3), (139.99, 3), (140, 4), (10000, 4)],
)
def test_affection_coin_bonus_uses_exact_preaward_thresholds(affection, steps):
    policy = CheckinRewardSettings()
    result = calculate_checkin_reward(
        user_id="u", date_key="2026-01-07", base_coins=80,
        base_affection=0.5, streak_days=7, affection=affection,
        boost_active=True, reward_settings=policy,
    )
    expected = 90 + (90 * steps * 5 // 100)
    assert result.coins_reward == expected
    assert result.affection_reward == 1.2
    disabled = calculate_checkin_reward(
        user_id="u", date_key="2026-01-07", base_coins=80,
        base_affection=0.5, streak_days=7, affection=affection,
        boost_active=True,
        reward_settings=CheckinRewardSettings(affection_bonus_enabled=False),
    )
    assert disabled.coins_reward == 90 and disabled.affection_reward == 1.2
    maximum = calculate_checkin_reward(
        user_id="u", date_key="2026-01-07", base_coins=80,
        base_affection=0.5, streak_days=7, affection=140,
        boost_active=False,
        reward_settings=CheckinRewardSettings(affection_bonus_step_percent=25),
    )
    assert maximum.coins_reward == 180 and maximum.affection_reward == 0.6


@pytest.mark.asyncio
async def test_actual_store_uses_preaward_affection_then_next_day_level(monkeypatch):
    monkeypatch.setattr(
        record_store_module, "_daily_base_reward", lambda _user, _date: (80, 0.5)
    )
    with tempfile.TemporaryDirectory() as temp_dir:
        store = FrozenStore(temp_dir)
        store._get_or_create_profile_sync("threshold")
        with closing(store._connect()) as conn:
            conn.execute("UPDATE checkin_users SET affection=9.9 WHERE user_id='threshold'")
            conn.commit()
        first = await store.checkin(
            user_id="threshold", username="tester", bot_name="neko",
            reward_settings=CheckinRewardSettings(),
        )
        assert first.record.coins_reward == 80
        assert first.record.total_affection_after == 10.4
        duplicate = await store.checkin(
            user_id="threshold", username="tester", bot_name="neko",
            reward_settings=CheckinRewardSettings(affection_bonus_step_percent=0),
        )
        assert duplicate.duplicate and duplicate.record == first.record
        store.date_key = "2026-06-25"
        second = await store.checkin(
            user_id="threshold", username="tester", bot_name="neko",
            reward_settings=CheckinRewardSettings(),
        )
        assert second.record.coins_reward == 84


@pytest.mark.asyncio
@pytest.mark.parametrize("config", [
    {},
    {"checkin_affection_bonus_enabled": False,
     "checkin_affection_bonus_step_percent": 12,
     "checkin_coin_min": 8, "checkin_coin_max": 13,
     "checkin_streak_step_days": 3,
     "checkin_streak_coin_bonus": 2,
     "checkin_streak_coin_bonus_max": 9,
     "checkin_streak_affection_bonus": 0.25,
     "checkin_streak_affection_bonus_max": 0.75},
])
async def test_actual_handler_passes_grouped_reward_policy(config):
    plugin = GetPxPlugin.__new__(GetPxPlugin)
    plugin.config = {"checkin_basic": config}
    with tempfile.TemporaryDirectory() as temp_dir:
        plugin.checkin_store = ConfiguredStore(temp_dir)
        plugin._format_checkin_plain_text = lambda _result: "captured"
        output = [
            item async for item in plugin._handle_checkin(
                MinimalEvent(), _flow_locked=True
            )
        ]
        assert output == ["captured"]
        policy = plugin.checkin_store.received_reward_settings
        expected = CheckinRewardSettings(
            affection_bonus_enabled=config.get("checkin_affection_bonus_enabled", True),
            affection_bonus_step_percent=config.get("checkin_affection_bonus_step_percent", 5),
            coin_min=config.get("checkin_coin_min", 50),
            coin_max=config.get("checkin_coin_max", 100),
            streak_step_days=config.get("checkin_streak_step_days", 7),
            streak_coin_bonus=config.get("checkin_streak_coin_bonus", 10),
            streak_coin_bonus_max=config.get("checkin_streak_coin_bonus_max", 50),
            streak_affection_bonus=config.get("checkin_streak_affection_bonus", 0.10),
            streak_affection_bonus_max=config.get("checkin_streak_affection_bonus_max", 0.50),
        )
        assert policy == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("policy", [False, 0, "", {}, [], object()], ids=[
    "false", "zero", "empty-string", "empty-dict", "empty-list", "object"
])
async def test_falsey_direct_policies_reject_and_rollback(policy):
    with tempfile.TemporaryDirectory() as temp_dir:
        store = FrozenStore(temp_dir)
        with pytest.raises(ValueError):
            await store.checkin(
                user_id="invalid", username="bad", bot_name="neko",
                group_id="group", reward_settings=policy,
            )
        assert await store.find_profile("invalid") is None
        with closing(store._connect()) as conn:
            assert conn.execute(
                "SELECT COUNT(*) FROM checkin_group_presence WHERE user_id='invalid'"
            ).fetchone()[0] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("field", "value"),
    [("affection_bonus_enabled", 1), ("affection_bonus_step_percent", -1),
     ("affection_bonus_step_percent", 26), ("affection_bonus_step_percent", 10**5000),
     ("streak_affection_bonus", 10**5000)],
    ids=["bool", "percent-negative", "percent-high", "percent-huge", "affection-huge"],
)
async def test_tampered_frozen_policy_is_revalidated_and_rolled_back(field, value):
    policy = CheckinRewardSettings()
    object.__setattr__(policy, field, value)
    with tempfile.TemporaryDirectory() as temp_dir:
        store = FrozenStore(temp_dir)
        with pytest.raises(ValueError):
            await store.checkin(
                user_id="tampered", username="bad", bot_name="neko",
                group_id="group", reward_settings=policy,
            )
        assert await store.find_profile("tampered") is None
        with closing(store._connect()) as conn:
            assert conn.execute(
                "SELECT COUNT(*) FROM checkin_group_presence WHERE user_id='tampered'"
            ).fetchone()[0] == 0


def test_native_huge_numbers_default_without_mutation_and_warn_once(monkeypatch):
    config = {"checkin_basic": {
        "checkin_coin_min": 10**5000,
        "checkin_streak_affection_bonus": 10**5000,
        "checkin_affection_bonus_step_percent": 0.5,
    }}
    plugin = GetPxPlugin.__new__(GetPxPlugin)
    plugin.config = config
    warnings = []
    monkeypatch.setattr(main_module.logger, "warning", warnings.append)
    first = plugin._checkin_reward_settings()
    second = plugin._checkin_reward_settings()
    assert first == second == CheckinRewardSettings()
    assert config["checkin_basic"]["checkin_coin_min"] == 10**5000
    assert len(warnings) == 1
    assert "coin_min=range" in warnings[0]
    assert "streak_affection_bonus=finite" in warnings[0]
    assert "affection_bonus_step_percent=type" in warnings[0]


@pytest.mark.asyncio
async def test_saved_custom_milestone_survives_policy_refresh_and_snapshot(monkeypatch):
    monkeypatch.setattr(
        record_store_module, "_daily_base_reward", lambda _user, _date: (81, 0.55)
    )
    settings = CheckinRewardSettings(
        affection_bonus_enabled=False, affection_bonus_step_percent=0,
        streak_step_days=3, streak_coin_bonus=7, streak_coin_bonus_max=10,
        streak_affection_bonus=0.15, streak_affection_bonus_max=0.20,
    )
    with tempfile.TemporaryDirectory() as source_dir, tempfile.TemporaryDirectory() as target_dir:
        source = FrozenStore(source_dir)
        source._get_or_create_profile_sync("snapshot-user")
        with closing(source._connect()) as conn:
            conn.execute(
                "UPDATE checkin_users SET total_days=2, streak_days=2, "
                "last_checkin_date='2026-06-23' WHERE user_id='snapshot-user'"
            )
            conn.commit()
        result = await source.checkin(
            user_id="snapshot-user", username="tester", bot_name="neko",
            reward_settings=settings,
        )
        saved = await source.update_record_content(
            user_id="snapshot-user", date_key=source.date_key,
            event_key="streak", event_label="连续签到 3 天", greeting="已保存问候",
            greeting_source="local", secondary_note="", template_version="default:1",
        )
        assert recorded_streak_event(saved)
        plugin = GetPxPlugin.__new__(GetPxPlugin)
        plugin.checkin_store = source
        plugin.config = {"checkin_basic": {"checkin_avatar_enabled": False}}
        plugin.checkin_cache = ViewModelCacheKey()
        assert await plugin._prepare_checkin_record_content(
            None, saved, allow_ai=True
        ) is saved
        profile_value = plugin._checkin_profile_from_record(saved)
        cache_key_before = plugin._checkin_card_cache_key(
            None, profile=profile_value, record=saved, background=None,
            bot_name=saved.bot_name,
        )
        content = resolve_checkin_content(saved, profile_value, birthday_label="生日")
        assert content.event_key == "birthday"
        assert "连续签到 3 天" in content.context.secondary_events
        assert _default_badges(replace(saved, event_key="birthday")) == ("连签3天",)
        assert result.record.note == "连续 3 天，奖励加成已生效"

        exported = await source.export_snapshot()
        target = FrozenStore(target_dir)
        await target.import_snapshot(exported)
        restored = await target.get_today_record("snapshot-user")
        assert restored == saved
        assert restored.note == saved.note and restored.event_key == saved.event_key
        changed_policy = CheckinRewardSettings(
            affection_bonus_enabled=False, affection_bonus_step_percent=0,
            streak_step_days=365, streak_coin_bonus=0, streak_coin_bonus_max=0,
            streak_affection_bonus=0, streak_affection_bonus_max=0,
        )
        assert changed_policy.streak_step_days == 365
        plugin.config["checkin_basic"]["checkin_streak_step_days"] = 365
        cache_key_after = plugin._checkin_card_cache_key(
            None, profile=profile_value, record=saved, background=None,
            bot_name=saved.bot_name,
        )
        assert cache_key_after == cache_key_before
        restored_content = resolve_checkin_content(
            restored, plugin._checkin_profile_from_record(restored), birthday_label="生日"
        )
        assert restored_content.event_key == content.event_key
        assert restored_content.context.secondary_events == content.context.secondary_events


def test_recorded_streak_event_uses_saved_note_and_historical_event_key():
    # Construct a minimal record without depending on current reward configuration.
    from astrbot_plugin_get_px.checkin.models import CheckinRecord

    values = dict(
        date_key="2026-06-24", user_id="u", username="u", bot_name="neko",
        base_coins=50, bonus_coins=10, coins_reward=60, base_affection=.5,
        bonus_affection=.1, affection_reward=.6, boost_active=False,
        boost_multiplier=1, total_coins_after=60, total_affection_after=.6,
        total_days_after=7, streak_days_after=7, note="连续 7 天，奖励加成已生效",
        background_mode="", background_source="", background_illust_id="",
        background_title="", background_author="", created_at="", updated_at="",
    )
    record = CheckinRecord(**values)
    assert recorded_streak_event(record)
    assert recorded_streak_event(record.__class__(**(values | {"note":"", "event_key":"streak"})))
    assert not recorded_streak_event(record.__class__(**(values | {"note":"普通文案"})))


@pytest.mark.asyncio
async def test_invalid_new_policy_rolls_back_provisional_rows_and_presence():
    with tempfile.TemporaryDirectory() as temp_dir:
        store = FrozenStore(temp_dir)
        with pytest.raises(ValueError, match="reward_settings:type"):
            await store.checkin(
                user_id="invalid", username="bad", bot_name="neko",
                group_id="group", reward_settings=object(),
            )
        assert await store.find_profile("invalid") is None
        with closing(store._connect()) as conn:
            assert conn.execute(
                "SELECT COUNT(*) FROM checkin_group_presence WHERE user_id='invalid'"
            ).fetchone()[0] == 0


@pytest.mark.parametrize(("base", "percent", "extra"), [
    (50, 5, 6), (90, 5, 10), (81, 7, 12), (100, 0, 0),
])
def test_level_percent_scales_with_subtotal_not_a_flat_amount(base, percent, extra):
    result = calculate_checkin_reward(
        user_id="u", date_key="2026-01-07", base_coins=base, base_affection=0.5,
        streak_days=7, affection=30, boost_active=False,
        reward_settings=CheckinRewardSettings(affection_bonus_step_percent=percent),
    )
    assert result.streak_coin_bonus == 10
    assert result.affection_coin_bonus == extra
    assert result.coins_reward == base + 10 + extra
