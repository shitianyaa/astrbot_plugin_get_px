from __future__ import annotations

from dataclasses import dataclass, fields
from datetime import date, datetime
import hashlib
import math
import random
from typing import Any, Mapping

from .models import (
    BASE_AFFECTION_MAX,
    BASE_AFFECTION_MIN,
    BASE_COIN_MAX,
    BASE_COIN_MIN,
    BOOST_MULTIPLIER,
    MIN_AFFECTION,
    SHANGHAI_TZ,
    STREAK_AFFECTION_BONUS,
    STREAK_AFFECTION_BONUS_MAX,
    STREAK_COIN_BONUS,
    STREAK_COIN_BONUS_MAX,
    STREAK_STEP_DAYS,
    CheckinProfile,
    CheckinRecord,
)


@dataclass(frozen=True)
class CheckinRewardSettings:
    affection_bonus_enabled: bool = True
    affection_bonus_step_percent: int = 5
    coin_min: int = BASE_COIN_MIN
    coin_max: int = BASE_COIN_MAX
    streak_step_days: int = STREAK_STEP_DAYS
    streak_coin_bonus: int = STREAK_COIN_BONUS
    streak_coin_bonus_max: int = STREAK_COIN_BONUS_MAX
    streak_affection_bonus: float = STREAK_AFFECTION_BONUS
    streak_affection_bonus_max: float = STREAK_AFFECTION_BONUS_MAX

    def __post_init__(self) -> None:
        _validate_reward_values(
            {item.name: getattr(self, item.name) for item in fields(self)}
        )


@dataclass(frozen=True)
class CheckinRewardCalculation:
    base_coins: int
    base_affection: float
    streak_coin_bonus: int
    affection_coin_bonus: int
    bonus_coins: int
    bonus_affection: float
    coins_reward: int
    affection_reward: float
    streak_milestone: bool


_REWARD_FIELD_RULES = {
    "affection_bonus_enabled": ("bool", 0, 1, None),
    "affection_bonus_step_percent": ("int", 0, 25, None),
    "coin_min": ("int", 0, 10000, None),
    "coin_max": ("int", 0, 10000, None),
    "streak_step_days": ("int", 1, 365, None),
    "streak_coin_bonus": ("int", 0, 10000, None),
    "streak_coin_bonus_max": ("int", 0, 100000, None),
    "streak_affection_bonus": ("float", 0, 100, 0.01),
    "streak_affection_bonus_max": ("float", 0, 1000, 0.01),
}
_REWARD_DEFAULTS = {
    "affection_bonus_enabled": True,
    "affection_bonus_step_percent": 5,
    "coin_min": BASE_COIN_MIN,
    "coin_max": BASE_COIN_MAX,
    "streak_step_days": STREAK_STEP_DAYS,
    "streak_coin_bonus": STREAK_COIN_BONUS,
    "streak_coin_bonus_max": STREAK_COIN_BONUS_MAX,
    "streak_affection_bonus": STREAK_AFFECTION_BONUS,
    "streak_affection_bonus_max": STREAK_AFFECTION_BONUS_MAX,
}


def _field_error(name: str, value: object) -> str | None:
    kind, minimum, maximum, step = _REWARD_FIELD_RULES[name]
    if kind == "bool":
        return None if type(value) is bool else "type"
    if kind == "int":
        if type(value) is not int:
            return "type"
        if not minimum <= value <= maximum:
            return "range"
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return "type"
    try:
        numeric = float(value)
    except OverflowError:
        return "finite"
    if not math.isfinite(numeric):
        return "finite"
    if not minimum <= numeric <= maximum:
        return "range"
    if step is not None and not math.isclose(
        numeric / step, round(numeric / step), rel_tol=1e-9, abs_tol=1e-9
    ):
        return "step"
    return None


def _validate_reward_values(values: Mapping[str, object]) -> None:
    for name in _REWARD_FIELD_RULES:
        error = _field_error(name, values.get(name))
        if error:
            raise ValueError(f"{name}:{error}")
    if values["coin_min"] > values["coin_max"]:
        raise ValueError("coin_min/coin_max:reversed")


def validate_reward_settings(settings: object) -> CheckinRewardSettings:
    if not isinstance(settings, CheckinRewardSettings):
        raise ValueError("reward_settings:type")
    _validate_reward_values(
        {item.name: getattr(settings, item.name, None) for item in fields(CheckinRewardSettings)}
    )
    return settings


def normalize_reward_settings(
    raw: Mapping[str, object],
) -> tuple[CheckinRewardSettings, tuple[str, ...]]:
    values: dict[str, object] = {}
    issues: list[str] = []
    for name in _REWARD_FIELD_RULES:
        value = raw.get(name, _REWARD_DEFAULTS[name])
        reason = _field_error(name, value)
        if reason:
            issues.append(f"{name}:{reason}")
            value = _REWARD_DEFAULTS[name]
        elif _REWARD_FIELD_RULES[name][0] == "float":
            value = float(value)
        values[name] = value
    if values["coin_min"] > values["coin_max"]:
        issues.append("coin_min/coin_max:reversed")
        values["coin_min"] = BASE_COIN_MIN
        values["coin_max"] = BASE_COIN_MAX
    return CheckinRewardSettings(**values), tuple(issues)


LEGACY_REWARD_SETTINGS = CheckinRewardSettings(
    affection_bonus_enabled=False,
    affection_bonus_step_percent=0,
)


def affection_level(value: float) -> dict[str, Any]:
    levels = [
        (MIN_AFFECTION, 0.0, "排斥"),
        (0.0, 10.0, "陌生"),
        (10.0, 30.0, "熟悉"),
        (30.0, 70.0, "亲近"),
        (70.0, 140.0, "信赖"),
        (140.0, None, "挚友"),
    ]
    for lower, upper, name in levels:
        if upper is None or value < upper:
            if upper is None:
                progress = 100
                next_value = None
            else:
                span = upper - lower
                progress = int(max(0, min(100, ((value - lower) / span) * 100)))
                next_value = upper
            return {
                "name": name,
                "lower": lower,
                "upper": upper,
                "next": next_value,
                "progress": progress,
            }
    return {
        "name": "挚友",
        "lower": 140.0,
        "upper": None,
        "next": None,
        "progress": 100,
    }


def _today_key() -> str:
    return datetime.now(SHANGHAI_TZ).date().isoformat()


def is_boost_active(profile: CheckinProfile, date_key: str | None = None) -> bool:
    today = date.fromisoformat(date_key or _today_key())
    start = parse_date(profile.boost_start_date)
    until = parse_date(profile.boost_until_date)
    return bool(start and until and start <= today <= until)


def boost_remaining_days(profile: CheckinProfile, date_key: str | None = None) -> int:
    today = date.fromisoformat(date_key or _today_key())
    until = parse_date(profile.boost_until_date)
    if until is None or until < today:
        return 0
    return (until - today).days + 1


def boost_status_text(profile: CheckinProfile, date_key: str | None = None) -> str:
    today = date.fromisoformat(date_key or _today_key())
    start = parse_date(profile.boost_start_date)
    until = parse_date(profile.boost_until_date)
    if start is None or until is None or until < today:
        return "无加持"
    remaining = (until - max(today, start)).days + 1
    if start > today:
        return f"{start.isoformat()} 生效，剩余 {remaining} 天"
    return f"生效中，剩余 {remaining} 天"


def daily_base_reward(user_id: str, date_key: str) -> tuple[int, float]:
    seed = _reward_seed(user_id, date_key)
    rng = random.Random(seed)
    coins = rng.randint(BASE_COIN_MIN, BASE_COIN_MAX)
    affection = round(rng.uniform(BASE_AFFECTION_MIN, BASE_AFFECTION_MAX), 2)
    return coins, affection


def _reward_seed(user_id: str, date_key: str) -> int:
    seed_text = f"checkin-reward|{date_key}|{user_id}"
    return int.from_bytes(hashlib.sha256(seed_text.encode("utf-8")).digest()[:8], "big")


def _streak_components(
    streak_days: int, settings: CheckinRewardSettings
) -> tuple[int, float]:
    steps = streak_days // settings.streak_step_days
    coins = min(steps * settings.streak_coin_bonus, settings.streak_coin_bonus_max)
    affection = min(
        steps * settings.streak_affection_bonus,
        settings.streak_affection_bonus_max,
    )
    return coins, affection


def calculate_checkin_reward(
    *,
    user_id: str,
    date_key: str,
    base_coins: int,
    base_affection: float,
    streak_days: int,
    affection: float,
    boost_active: bool,
    reward_settings: CheckinRewardSettings,
) -> CheckinRewardCalculation:
    settings = validate_reward_settings(reward_settings)
    if (settings.coin_min, settings.coin_max) != (BASE_COIN_MIN, BASE_COIN_MAX):
        seed = _reward_seed(user_id, date_key)
        base_coins = random.Random(seed).randint(settings.coin_min, settings.coin_max)

    streak_coins, streak_affection = _streak_components(streak_days, settings)
    level_steps = {
        "排斥": 0,
        "陌生": 0,
        "熟悉": 1,
        "亲近": 2,
        "信赖": 3,
        "挚友": 4,
    }.get(affection_level(affection)["name"], 0)
    # 等级只决定百分比；对基础与连签金币之和一次取整，不叠加固定等级奖金。
    level_percent = (
        level_steps * settings.affection_bonus_step_percent
        if settings.affection_bonus_enabled
        else 0
    )
    subtotal = base_coins + streak_coins
    affection_coins = subtotal * level_percent // 100
    coins_reward = subtotal + affection_coins
    affection_reward = round(base_affection + streak_affection, 2)
    if boost_active:
        affection_reward = round(affection_reward * BOOST_MULTIPLIER, 2)

    previous_streak_coins, previous_streak_affection = _streak_components(
        max(0, streak_days - 1), settings
    )
    streak_milestone = bool(
        streak_days > 0
        and streak_days % settings.streak_step_days == 0
        and (
            streak_coins > previous_streak_coins
            or round(streak_affection, 2) > round(previous_streak_affection, 2)
        )
    )
    return CheckinRewardCalculation(
        base_coins=base_coins,
        base_affection=base_affection,
        streak_coin_bonus=streak_coins,
        affection_coin_bonus=affection_coins,
        bonus_coins=streak_coins + affection_coins,
        bonus_affection=streak_affection,
        coins_reward=coins_reward,
        affection_reward=affection_reward,
        streak_milestone=streak_milestone,
    )


def recorded_streak_event(record: CheckinRecord) -> bool:
    return bool(
        record.streak_days_after > 0
        and record.note
        == f"连续 {record.streak_days_after} 天，奖励加成已生效"
    ) or record.event_key == "streak"


def daily_note(
    user_id: str,
    date_key: str,
    streak_days: int,
    *,
    milestone: bool | None = None,
) -> str:
    notes = [
        "明天也要来哦",
        "今天也有好好见面",
        "脚步很轻，但确实在靠近",
        "连续记录被认真收好了",
        "今天的心情也闪了一下",
    ]
    is_milestone = bool(streak_days and streak_days % STREAK_STEP_DAYS == 0)
    if milestone is not None:
        is_milestone = milestone
    if is_milestone and streak_days:
        return f"连续 {streak_days} 天，奖励加成已生效"
    seed_text = f"checkin-note|{date_key}|{user_id}"
    seed = int.from_bytes(hashlib.sha256(seed_text.encode("utf-8")).digest()[:8], "big")
    return notes[seed % len(notes)]


def parse_date(value: str) -> date | None:
    value = str(value or "").strip()
    if not value:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None
