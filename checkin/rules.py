from __future__ import annotations

from dataclasses import dataclass, fields
from datetime import date, datetime, timedelta
import hashlib
import math
import random
import re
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


LEGACY_REWARD_SETTINGS = CheckinRewardSettings(affection_bonus_step_percent=0)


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


def boost_period(profile: CheckinProfile, date_key: str, days: int) -> tuple[date, date]:
    """当天已签到则从明天起算；已有加持未结束时续期。"""
    today = date.fromisoformat(date_key)
    signed_today = profile.last_checkin_date == date_key
    requested_start = today + timedelta(days=1 if signed_today else 0)
    current_until = parse_date(profile.boost_until_date)
    current_start = parse_date(profile.boost_start_date)
    if current_until is not None and current_until >= requested_start:
        start_date = current_start or requested_start
        until_date = current_until + timedelta(days=days)
    else:
        start_date = requested_start
        until_date = requested_start + timedelta(days=days - 1)
    return start_date, until_date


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
    level_percent = level_steps * settings.affection_bonus_step_percent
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


def build_daily_record(
    *,
    profile: CheckinProfile,
    date_key: str,
    now: str,
    username: str,
    bot_name: str,
    base_reward: tuple[int, float],
    reward_settings: CheckinRewardSettings | None = None,
) -> CheckinRecord:
    today = date.fromisoformat(date_key)
    previous_date = parse_date(profile.last_checkin_date)
    streak_days = (
        profile.streak_days + 1 if previous_date == today - timedelta(days=1) else 1
    )
    base_coins, base_affection = base_reward
    boost_active = is_boost_active(profile, date_key)
    policy = (
        LEGACY_REWARD_SETTINGS
        if reward_settings is None
        else reward_settings
    )
    reward = calculate_checkin_reward(
        user_id=profile.user_id,
        date_key=date_key,
        base_coins=base_coins,
        base_affection=base_affection,
        streak_days=streak_days,
        affection=profile.affection,
        boost_active=boost_active,
        reward_settings=policy,
    )
    return CheckinRecord(
        date_key=date_key,
        user_id=profile.user_id,
        username=username,
        bot_name=bot_name,
        base_coins=reward.base_coins,
        bonus_coins=reward.bonus_coins,
        coins_reward=reward.coins_reward,
        base_affection=reward.base_affection,
        bonus_affection=reward.bonus_affection,
        affection_reward=reward.affection_reward,
        boost_active=boost_active,
        boost_multiplier=BOOST_MULTIPLIER if boost_active else 1.0,
        total_coins_after=profile.coins + reward.coins_reward,
        total_affection_after=round(profile.affection + reward.affection_reward, 2),
        total_days_after=profile.total_days + 1,
        streak_days_after=streak_days,
        note=daily_note(
            profile.user_id,
            date_key,
            streak_days,
            milestone=reward.streak_milestone,
        ),
        background_mode="",
        background_source="",
        background_illust_id="",
        background_title="",
        background_author="",
        created_at=now,
        updated_at=now,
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


# ── 生日解析与匹配 ────────────────────────────────────────────────────

def parse_month_day(value: object) -> tuple[int, int] | None:
    if isinstance(value, Mapping):
        month = value.get("month") or value.get("birthday_month")
        day = value.get("day") or value.get("birthday_day")
        parsed = _valid_pair(month, day)
        if parsed:
            return parsed
        return None
    numeric_text = ""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        numeric_text = str(int(value))
        if len(numeric_text) == 8:
            try:
                parsed_date = date.fromisoformat(
                    f"{numeric_text[:4]}-{numeric_text[4:6]}-{numeric_text[6:]}"
                )
                return parsed_date.month, parsed_date.day
            except ValueError:
                pass
        if len(numeric_text) == 4:
            parsed = _valid_pair(numeric_text[:2], numeric_text[2:])
            if parsed:
                return parsed
    if (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and len(numeric_text) in {9, 10}
    ):
        try:
            converted = datetime.fromtimestamp(int(value))
            return converted.month, converted.day
        except (OSError, OverflowError, ValueError):
            return None
    text = str(value or "").strip()
    matches = re.findall(r"\d+", text)
    if len(matches) >= 3:
        return _valid_pair(matches[-2], matches[-1])
    if len(matches) == 2:
        return _valid_pair(matches[0], matches[1])
    if len(matches) == 1 and len(matches[0]) in {4, 8}:
        digits = matches[0]
        return _valid_pair(digits[-4:-2], digits[-2:])
    return None

def parse_qq_birthday(payload: object) -> tuple[int, int] | None:
    if not isinstance(payload, Mapping):
        return None
    pair = _valid_pair(payload.get("birthday_month"), payload.get("birthday_day"))
    if pair:
        return pair
    for key in ("birthday", "birth", "birthday_info", "profile"):
        pair = parse_month_day(payload.get(key))
        if pair:
            return pair
    for key in ("data", "baseInfo", "base_info", "simpleInfo", "detail"):
        nested = payload.get(key)
        pair = parse_qq_birthday(nested)
        if pair:
            return pair
    return None

def birthday_matches(date_key: str, month: int, day: int) -> bool:
    current = date.fromisoformat(date_key)
    return current.month == month and current.day == day

def _valid_pair(month: object, day: object) -> tuple[int, int] | None:
    try:
        parsed_month, parsed_day = int(month), int(day)
        date(2000, parsed_month, parsed_day)
        return parsed_month, parsed_day
    except (TypeError, ValueError):
        return None
