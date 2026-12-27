from __future__ import annotations

from dataclasses import replace
from datetime import date
import math
import re
import sqlite3

from .models import (
    BOOST_PRODUCTS,
    BackgroundRefreshResult,
    BoostPurchaseResult,
    CheckinProfile,
    CheckinRecord,
    CheckinResult,
    CoinSpendResult,
)
from .rules import (
    CheckinRewardSettings,
    boost_period,
    boost_remaining_days,
    boost_status_text,
    build_daily_record,
    daily_base_reward as _daily_base_reward,
    is_boost_active,
)


_MAX_PROFILE_INTEGER = 2_147_483_647
_MIN_PROFILE_AFFECTION = -10.0
_MAX_PROFILE_AFFECTION = 1_000_000.0
_BOOST_ACTIONS = {"keep", "clear", "add_1", "add_3", "add_7"}
_MEMBER_SELECT = """
    SELECT p.*,
        COALESCE(
            NULLIF((
                SELECT recent_name.username
                FROM (
                    SELECT r.username, r.updated_at AS seen_at, 0 AS source_priority
                    FROM checkin_records AS r
                    WHERE r.user_id = p.user_id AND TRIM(r.username) != ''
                    UNION ALL
                    SELECT g.username, g.last_seen_at AS seen_at, 1 AS source_priority
                    FROM checkin_group_presence AS g
                    WHERE g.user_id = p.user_id AND TRIM(g.username) != ''
                ) AS recent_name
                ORDER BY recent_name.seen_at DESC, recent_name.source_priority DESC
                LIMIT 1
            ), ''),
            p.user_id
        ) AS username
    FROM checkin_users AS p
"""


def month_bounds(month: str, *, current_month: str) -> tuple[str, str]:
    """把 YYYY-MM 校验为目标月首日到下月首日的半开区间；非法或未来月报错。"""
    if not isinstance(month, str) or re.fullmatch(r"\d{4}-\d{2}", month) is None:
        raise ValueError("month must use YYYY-MM")
    try:
        start = date.fromisoformat(f"{month}-01")
    except ValueError as exc:
        raise ValueError("month must use YYYY-MM") from exc
    if month > current_month:
        raise ValueError("month must not be in the future")
    end = date(start.year + (start.month == 12), start.month % 12 + 1, 1)
    return start.isoformat(), end.isoformat()


def validate_member_update(
    *,
    user_id: str,
    coins: int,
    affection: float,
    total_days: int,
    streak_days: int,
    boost_action: str,
) -> tuple[str, float]:
    clean_user_id = str(user_id or "").strip()
    if not clean_user_id:
        raise ValueError("缺少用户 ID")
    if len(clean_user_id) > 128:
        raise ValueError("用户 ID 不能超过 128 个字符")
    if boost_action not in _BOOST_ACTIONS:
        raise ValueError(f"不支持的加持操作: {boost_action}")
    for label, value in (
        ("金币", coins),
        ("累计签到", total_days),
        ("连续签到", streak_days),
    ):
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(f"{label}必须是整数")
        if not 0 <= value <= _MAX_PROFILE_INTEGER:
            raise ValueError(f"{label}必须在 0 至 {_MAX_PROFILE_INTEGER} 之间")
    if isinstance(affection, bool) or not isinstance(affection, (int, float)):
        raise ValueError("好感度必须是数字")
    normalized_affection = float(affection)
    if not math.isfinite(normalized_affection):
        raise ValueError("好感度必须是有限数字")
    if not _MIN_PROFILE_AFFECTION <= normalized_affection <= _MAX_PROFILE_AFFECTION:
        raise ValueError(
            f"好感度必须在 {_MIN_PROFILE_AFFECTION:g} 至 "
            f"{_MAX_PROFILE_AFFECTION:g} 之间"
        )
    if streak_days > total_days:
        raise ValueError("连续签到不能大于累计签到")
    return clean_user_id, round(normalized_affection, 2)


def ensure_user(conn: sqlite3.Connection, user_id: str, now: str) -> None:
    """在调用方事务内同时保证用户档案和默认主题所有权。"""
    conn.execute(
        "INSERT OR IGNORE INTO checkin_users (user_id, created_at, updated_at) "
        "VALUES (?, ?, ?)",
        (user_id, now, now),
    )
    conn.execute(
        "INSERT OR IGNORE INTO checkin_user_themes "
        "(user_id, theme_id, price_paid, acquired_at) VALUES (?, 'default', 0, ?)",
        (user_id, now),
    )


def fetch_user_row(conn: sqlite3.Connection, user_id: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM checkin_users WHERE user_id = ?",
        (user_id,),
    ).fetchone()


def fetch_record_row(
    conn: sqlite3.Connection, date_key: str, user_id: str
) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM checkin_records WHERE date_key = ? AND user_id = ?",
        (date_key, user_id),
    ).fetchone()


def list_month_records(
    conn: sqlite3.Connection, user_id: str, start: str, end: str
) -> list[CheckinRecord]:
    rows = conn.execute(
        """
        SELECT * FROM checkin_records
        WHERE user_id = ? AND date_key >= ? AND date_key < ?
        ORDER BY date_key ASC
        """,
        (user_id, start, end),
    ).fetchall()
    return [row_to_record(row) for row in rows]


def find_profile(conn: sqlite3.Connection, user_id: str) -> CheckinProfile | None:
    row = fetch_user_row(conn, user_id)
    return row_to_profile(row) if row is not None else None


def get_or_create_profile(
    conn: sqlite3.Connection, user_id: str, *, now: str
) -> CheckinProfile:
    row = fetch_user_row(conn, user_id)
    if row is None:
        ensure_user(conn, user_id, now)
        row = fetch_user_row(conn, user_id)
    return row_to_profile(row)


def list_checkin_members(
    conn: sqlite3.Connection,
    *,
    query: str,
    limit: int,
    offset: int,
    today_key: str,
) -> dict[str, object]:
    escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    pattern = f"%{escaped}%"
    where_sql = """
        WHERE ? = ''
            OR p.user_id LIKE ? ESCAPE '\\'
            OR EXISTS (
                SELECT 1 FROM checkin_records AS r
                WHERE r.user_id = p.user_id
                    AND r.username LIKE ? ESCAPE '\\'
            )
            OR EXISTS (
                SELECT 1 FROM checkin_group_presence AS g
                WHERE g.user_id = p.user_id
                    AND g.username LIKE ? ESCAPE '\\'
            )
    """
    params = (query, pattern, pattern, pattern)
    total_row = conn.execute(
        f"SELECT COUNT(*) AS count FROM checkin_users AS p {where_sql}",
        params,
    ).fetchone()
    rows = conn.execute(
        f"""
        {_MEMBER_SELECT}
        {where_sql}
        ORDER BY p.updated_at DESC, p.user_id ASC
        LIMIT ? OFFSET ?
        """,
        (*params, limit, offset),
    ).fetchall()
    return {
        "total": int(total_row["count"] or 0),
        "members": [row_to_member(row, today_key) for row in rows],
    }


def update_checkin_member(
    conn: sqlite3.Connection,
    *,
    user_id: str,
    coins: int,
    affection: float,
    total_days: int,
    streak_days: int,
    boost_action: str,
    today_key: str,
    now: str,
) -> dict[str, dict[str, object]]:
    before_row = conn.execute(
        f"{_MEMBER_SELECT} WHERE p.user_id = ?", (user_id,)
    ).fetchone()
    if before_row is None:
        raise LookupError("指定成员不存在")

    before_profile = row_to_profile(before_row)
    boost_start = str(before_row["boost_start_date"] or "")
    boost_until = str(before_row["boost_until_date"] or "")
    if boost_action == "clear":
        boost_start = ""
        boost_until = ""
    elif boost_action in ("add_1", "add_3", "add_7"):
        days = int(boost_action.split("_")[1])
        start_date, until_date = boost_period(before_profile, today_key, days)
        boost_start = start_date.isoformat()
        boost_until = until_date.isoformat()
    elif boost_action != "keep":
        raise ValueError(f"不支持的加持操作: {boost_action}")

    conn.execute(
        """
        UPDATE checkin_users
        SET coins = ?, affection = ?, total_days = ?, streak_days = ?,
            boost_start_date = ?, boost_until_date = ?, updated_at = ?
        WHERE user_id = ?
        """,
        (
            coins,
            affection,
            total_days,
            streak_days,
            boost_start,
            boost_until,
            now,
            user_id,
        ),
    )
    after_row = conn.execute(
        f"{_MEMBER_SELECT} WHERE p.user_id = ?", (user_id,)
    ).fetchone()
    return {
        "before": row_to_member(before_row, today_key),
        "member": row_to_member(after_row, today_key),
    }


def get_record(
    conn: sqlite3.Connection, *, date_key: str, user_id: str
) -> CheckinRecord | None:
    row = fetch_record_row(conn, date_key, user_id)
    return row_to_record(row) if row is not None else None


def checkin(
    conn: sqlite3.Connection,
    *,
    date_key: str,
    now: str,
    user_id: str,
    username: str,
    bot_name: str,
    theme_id: str,
    template_version: str,
    group_id: str,
    group_name: str,
    platform: str,
    reward_settings: CheckinRewardSettings | None,
) -> CheckinResult:
    ensure_user(conn, user_id, now)
    profile = row_to_profile(fetch_user_row(conn, user_id))
    record_row = fetch_record_row(conn, date_key, user_id)
    if group_id:
        conn.execute(
            """
            INSERT INTO checkin_group_presence (
                date_key, group_id, group_name, platform, user_id,
                username, first_seen_at, last_seen_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(date_key, group_id, user_id) DO UPDATE SET
                group_name = CASE WHEN excluded.group_name != ''
                    THEN excluded.group_name
                    ELSE checkin_group_presence.group_name END,
                platform = CASE WHEN excluded.platform != ''
                    THEN excluded.platform
                    ELSE checkin_group_presence.platform END,
                username = excluded.username,
                last_seen_at = excluded.last_seen_at
            """,
            (date_key, group_id, group_name, platform, user_id, username, now, now),
        )
    if record_row is not None:
        return CheckinResult(
            profile=profile,
            record=row_to_record(record_row),
            duplicate=True,
        )

    record = build_daily_record(
        profile=profile,
        date_key=date_key,
        now=now,
        username=username,
        bot_name=bot_name,
        reward_settings=reward_settings,
        base_reward=_daily_base_reward(user_id, date_key),
    )
    conn.execute(
        """
        UPDATE checkin_users
        SET coins = ?, affection = ?, total_days = ?, streak_days = ?,
            last_checkin_date = ?, updated_at = ?
        WHERE user_id = ?
        """,
        (
            record.total_coins_after,
            record.total_affection_after,
            record.total_days_after,
            record.streak_days_after,
            date_key,
            now,
            user_id,
        ),
    )
    conn.execute(
        """
        INSERT INTO checkin_records (
            date_key, user_id, username, bot_name,
            base_coins, bonus_coins, coins_reward,
            base_affection, bonus_affection, affection_reward,
            boost_active, boost_multiplier,
            total_coins_after, total_affection_after,
            total_days_after, streak_days_after,
            note, theme_id, template_version, created_at, updated_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            date_key,
            user_id,
            username,
            bot_name,
            record.base_coins,
            record.bonus_coins,
            record.coins_reward,
            record.base_affection,
            record.bonus_affection,
            record.affection_reward,
            int(record.boost_active),
            record.boost_multiplier,
            record.total_coins_after,
            record.total_affection_after,
            record.total_days_after,
            record.streak_days_after,
            record.note,
            theme_id,
            template_version,
            now,
            now,
        ),
    )
    return CheckinResult(
        profile=row_to_profile(fetch_user_row(conn, user_id)),
        record=row_to_record(fetch_record_row(conn, date_key, user_id)),
        duplicate=False,
    )


def insufficient_coins_message(coins: int, cost: int, reserved_coins: int) -> str:
    if reserved_coins > 0:
        return (
            f"可用金币不足，需要 {cost}，当前可用 {max(0, coins - reserved_coins)}"
            f"（账面 {coins}，取图预留 {reserved_coins}）。"
        )
    return f"金币不足，需要 {cost}，当前只有 {coins}。"


def purchase_boost(
    conn: sqlite3.Connection,
    *,
    date_key: str,
    now: str,
    user_id: str,
    days: int,
    reserved_coins: int = 0,
) -> BoostPurchaseResult:
    ensure_user(conn, user_id, now)
    profile = row_to_profile(fetch_user_row(conn, user_id))
    if days not in BOOST_PRODUCTS:
        return BoostPurchaseResult(
            False, profile, days, 0, "可购买的加持天数只有 1、3、7 天。"
        )
    cost = BOOST_PRODUCTS[days]
    available = max(0, profile.coins - reserved_coins)
    if available < cost:
        return BoostPurchaseResult(
            success=False,
            profile=profile,
            days=days,
            cost=cost,
            message=insufficient_coins_message(profile.coins, cost, reserved_coins),
        )

    start_date, until_date = boost_period(profile, date_key, days)
    remaining = profile.coins - cost
    conn.execute(
        """
        UPDATE checkin_users
        SET coins = ?, boost_start_date = ?, boost_until_date = ?,
            updated_at = ?
        WHERE user_id = ?
        """,
        (remaining, start_date.isoformat(), until_date.isoformat(), now, user_id),
    )
    updated = replace(
        profile,
        coins=remaining,
        boost_start_date=start_date.isoformat(),
        boost_until_date=until_date.isoformat(),
        updated_at=now,
    )
    start_label = "今天" if start_date.isoformat() == date_key else start_date.isoformat()
    message = (
        f"购买成功，消耗 {cost} 金币。好感度双倍加持从 {start_label} "
        f"生效，到 {until_date.isoformat()} 结束。"
    )
    return BoostPurchaseResult(True, updated, days, cost, message)


def spend_coins(
    conn: sqlite3.Connection,
    *,
    user_id: str,
    cost: int,
    now: str,
    reserved_coins: int = 0,
) -> CoinSpendResult:
    ensure_user(conn, user_id, now)
    profile = row_to_profile(fetch_user_row(conn, user_id))
    available = max(0, profile.coins - reserved_coins)
    if available < cost:
        return CoinSpendResult(
            success=False,
            profile=profile,
            cost=cost,
            message=insufficient_coins_message(profile.coins, cost, reserved_coins),
        )
    remaining = profile.coins - cost
    conn.execute(
        "UPDATE checkin_users SET coins = ?, updated_at = ? WHERE user_id = ?",
        (remaining, now, user_id),
    )
    # 不回读档案：调用方依靠返回值判断扣费是否成功，避免提交后回读失败误报未扣费。
    updated_profile = replace(profile, coins=remaining)
    return CoinSpendResult(
        success=True, profile=updated_profile, cost=cost, message="扣费成功"
    )


def add_coins(
    conn: sqlite3.Connection, *, user_id: str, amount: int, now: str
) -> CoinSpendResult:
    ensure_user(conn, user_id, now)
    conn.execute(
        "UPDATE checkin_users SET coins = coins + ?, updated_at = ? WHERE user_id = ?",
        (amount, now, user_id),
    )
    return CoinSpendResult(
        success=True,
        profile=row_to_profile(fetch_user_row(conn, user_id)),
        cost=amount,
        message="金币已入账",
    )


def purchase_background_refresh(
    conn: sqlite3.Connection,
    *,
    user_id: str,
    cost: int,
    mode: str,
    source: str,
    illust_id: str,
    title: str,
    author: str,
    quality: str,
    date_key: str,
    now: str,
    expected_date_key: str = "",
    reserved_coins: int = 0,
) -> BackgroundRefreshResult:
    profile_row = fetch_user_row(conn, user_id)
    crossed_midnight = expected_date_key and expected_date_key != date_key
    record_row = fetch_record_row(conn, date_key, user_id)
    if crossed_midnight or profile_row is None or record_row is None:
        profile = (
            row_to_profile(profile_row)
            if profile_row is not None
            else get_or_create_profile(conn, user_id, now=now)
        )
        return BackgroundRefreshResult(
            False, profile, None, cost,
            "已跨天，请确认今天的签到记录后重新刷新背景。" if crossed_midnight
            else "请先完成今天的签到。",
        )
    profile = row_to_profile(profile_row)
    available = max(0, profile.coins - reserved_coins)
    if available < cost:
        return BackgroundRefreshResult(
            False,
            profile,
            row_to_record(record_row),
            cost,
            insufficient_coins_message(profile.coins, cost, reserved_coins),
        )
    remaining = profile.coins - cost
    conn.execute(
        "UPDATE checkin_users SET coins = ?, updated_at = ? WHERE user_id = ?",
        (remaining, now, user_id),
    )
    conn.execute(
        """
        UPDATE checkin_records
        SET background_mode = ?, background_source = ?,
            background_illust_id = ?, background_title = ?,
            background_author = ?, background_quality = ?,
            updated_at = ?
        WHERE date_key = ? AND user_id = ?
        """,
        (
            mode,
            source,
            illust_id,
            title,
            author,
            quality,
            now,
            date_key,
            user_id,
        ),
    )
    return BackgroundRefreshResult(
        True,
        row_to_profile(fetch_user_row(conn, user_id)),
        row_to_record(fetch_record_row(conn, date_key, user_id)),
        cost,
        f"背景已更新，消耗 {cost} 金币，当前余额 {remaining}。",
    )


def update_record_background(
    conn: sqlite3.Connection,
    *,
    user_id: str,
    date_key: str,
    mode: str,
    source: str,
    illust_id: str,
    title: str,
    author: str,
    quality: str,
    now: str,
) -> None:
    conn.execute(
        """
        UPDATE checkin_records
        SET background_mode = ?, background_source = ?,
            background_illust_id = ?, background_title = ?,
            background_author = ?, background_quality = ?, updated_at = ?
        WHERE user_id = ? AND date_key = ?
        """,
        (mode, source, illust_id, title, author, quality, now, user_id, date_key),
    )


def update_record_render_tier(
    conn: sqlite3.Connection,
    *,
    user_id: str,
    date_key: str,
    render_tier: str,
    now: str,
) -> CheckinRecord:
    conn.execute(
        """
        UPDATE checkin_records
        SET render_tier = ?, updated_at = ?
        WHERE user_id = ? AND date_key = ?
        """,
        (render_tier, now, user_id, date_key),
    )
    updated_row = fetch_record_row(conn, date_key, user_id)
    if updated_row is None:
        raise ValueError("check-in record not found")
    return row_to_record(updated_row)


def update_record_content(
    conn: sqlite3.Connection,
    *,
    user_id: str,
    date_key: str,
    event_key: str,
    event_label: str,
    greeting: str,
    greeting_source: str,
    secondary_note: str,
    template_version: str,
    greeting_attribution: str,
    now: str,
) -> CheckinRecord:
    conn.execute(
        """
        UPDATE checkin_records
        SET event_key = ?, event_label = ?, greeting = ?,
            greeting_source = ?, greeting_attribution = ?,
            secondary_note = ?,
            template_version = ?, updated_at = ?
        WHERE user_id = ? AND date_key = ?
          AND NOT (? = '' AND ? = '' AND ? = '' AND ? = '')
          AND (
            (
                ? = 'local'
                AND greeting = ''
                AND (
                    (
                        greeting_source = 'local'
                        AND event_key = '' AND event_label = ''
                        AND secondary_note = ''
                    )
                    OR greeting_source IN ('ai', 'hitokoto')
                )
            )
            OR
            (
                ? IN ('ai', 'hitokoto') AND greeting_source = 'local'
                AND NOT (
                    event_key = '' AND event_label = ''
                    AND greeting = '' AND secondary_note = ''
                )
            )
          )
        """,
        (
            event_key,
            event_label,
            greeting,
            greeting_source,
            greeting_attribution,
            secondary_note,
            template_version,
            now,
            user_id,
            date_key,
            event_key,
            event_label,
            greeting,
            secondary_note,
            greeting_source,
            greeting_source,
        ),
    )
    updated_row = fetch_record_row(conn, date_key, user_id)
    if updated_row is None:
        raise ValueError("check-in record not found")
    return row_to_record(updated_row)


def refresh_record_greeting(
    conn: sqlite3.Connection,
    *,
    user_id: str,
    date_key: str,
    greeting: str,
    greeting_source: str,
    greeting_attribution: str,
    now: str,
) -> CheckinRecord:
    conn.execute(
        """
        UPDATE checkin_records
        SET greeting = ?, greeting_source = ?,
            greeting_attribution = ?, updated_at = ?
        WHERE user_id = ? AND date_key = ?
          AND greeting_source IN ('local', 'ai', 'hitokoto')
        """,
        (greeting, greeting_source, greeting_attribution, now, user_id, date_key),
    )
    updated_row = fetch_record_row(conn, date_key, user_id)
    if updated_row is None:
        raise ValueError("check-in record not found")
    return row_to_record(updated_row)


def row_to_profile(row: sqlite3.Row) -> CheckinProfile:
    return CheckinProfile(
        user_id=str(row["user_id"]),
        coins=int(row["coins"] or 0),
        affection=round(float(row["affection"] or 0), 2),
        total_days=int(row["total_days"] or 0),
        streak_days=int(row["streak_days"] or 0),
        last_checkin_date=str(row["last_checkin_date"] or ""),
        boost_start_date=str(row["boost_start_date"] or ""),
        boost_until_date=str(row["boost_until_date"] or ""),
        repeat_penalty_date=str(row["repeat_penalty_date"] or ""),
        repeat_penalty_total=round(float(row["repeat_penalty_total"] or 0), 2),
        created_at=str(row["created_at"] or ""),
        updated_at=str(row["updated_at"] or ""),
    )


def row_to_member(row: sqlite3.Row, today_key: str) -> dict[str, object]:
    profile = row_to_profile(row)
    return {
        "user_id": str(row["user_id"]),
        "username": str(row["username"] or row["user_id"]),
        "coins": profile.coins,
        "affection": profile.affection,
        "total_days": profile.total_days,
        "streak_days": profile.streak_days,
        "last_checkin_date": profile.last_checkin_date,
        "boost_start_date": profile.boost_start_date,
        "boost_until_date": profile.boost_until_date,
        "boost_status": boost_status_text(profile, today_key),
        "boost_active": is_boost_active(profile, today_key),
        "boost_remaining_days": boost_remaining_days(profile, today_key),
        "updated_at": profile.updated_at,
    }


def row_to_record(row: sqlite3.Row) -> CheckinRecord:
    return CheckinRecord(
        date_key=str(row["date_key"]),
        user_id=str(row["user_id"]),
        username=str(row["username"] or ""),
        bot_name=str(row["bot_name"] or ""),
        base_coins=int(row["base_coins"] or 0),
        bonus_coins=int(row["bonus_coins"] or 0),
        coins_reward=int(row["coins_reward"] or 0),
        base_affection=round(float(row["base_affection"] or 0), 2),
        bonus_affection=round(float(row["bonus_affection"] or 0), 2),
        affection_reward=round(float(row["affection_reward"] or 0), 2),
        boost_active=bool(row["boost_active"]),
        boost_multiplier=round(float(row["boost_multiplier"] or 1), 2),
        total_coins_after=int(row["total_coins_after"] or 0),
        total_affection_after=round(float(row["total_affection_after"] or 0), 2),
        total_days_after=int(row["total_days_after"] or 0),
        streak_days_after=int(row["streak_days_after"] or 0),
        note=str(row["note"] or ""),
        background_mode=str(row["background_mode"] or ""),
        background_source=str(row["background_source"] or ""),
        background_illust_id=str(row["background_illust_id"] or ""),
        background_title=str(row["background_title"] or ""),
        background_author=str(row["background_author"] or ""),
        background_quality=str(row["background_quality"] or ""),
        created_at=str(row["created_at"] or ""),
        updated_at=str(row["updated_at"] or ""),
        event_key=str(row["event_key"] or ""),
        event_label=str(row["event_label"] or ""),
        greeting=str(row["greeting"] or ""),
        greeting_source=str(row["greeting_source"] or "local"),
        greeting_attribution=str(row["greeting_attribution"] or ""),
        secondary_note=str(row["secondary_note"] or ""),
        template_version=str(row["template_version"] or "default:1"),
        theme_id=str(row["theme_id"] or "default"),
        render_tier=str(row["render_tier"] or "省流量"),
    )
