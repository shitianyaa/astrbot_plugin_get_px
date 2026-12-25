from __future__ import annotations

import sqlite3

from .models import (
    ACHIEVEMENTS,
    CheckinGlobalEvent,
    CheckinProfile,
    CheckinUserPreference,
    ThemePurchaseResult,
)
from .records import ensure_user, fetch_user_row, row_to_profile


def find_user_preference(
    conn: sqlite3.Connection, user_id: str
) -> CheckinUserPreference | None:
    row = fetch_user_row(conn, user_id)
    return _row_to_preference(row) if row is not None else None


def get_or_create_preference(
    conn: sqlite3.Connection, user_id: str, *, now: str
) -> CheckinUserPreference:
    ensure_user(conn, user_id, now)
    return _row_to_preference(fetch_user_row(conn, user_id))


def set_birthday(
    conn: sqlite3.Connection,
    *,
    user_id: str,
    month: int,
    day: int,
    source: str,
    now: str,
) -> CheckinUserPreference:
    ensure_user(conn, user_id, now)
    conn.execute(
        """
        UPDATE checkin_users
        SET birthday_month = ?, birthday_day = ?, birthday_source = ?,
            qq_birthday_checked = 1, updated_at = ?
        WHERE user_id = ?
        """,
        (month, day, source, now, user_id),
    )
    return _row_to_preference(fetch_user_row(conn, user_id))


def set_qq_birthday_if_not_manual(
    conn: sqlite3.Connection,
    *,
    user_id: str,
    month: int,
    day: int,
    now: str,
) -> CheckinUserPreference:
    ensure_user(conn, user_id, now)
    conn.execute(
        """
        UPDATE checkin_users
        SET birthday_month = ?, birthday_day = ?, birthday_source = 'qq',
            qq_birthday_checked = 1, updated_at = ?
        WHERE user_id = ? AND birthday_source != 'manual'
        """,
        (month, day, now, user_id),
    )
    return _row_to_preference(fetch_user_row(conn, user_id))


def clear_birthday(
    conn: sqlite3.Connection, user_id: str, *, now: str
) -> CheckinUserPreference:
    ensure_user(conn, user_id, now)
    conn.execute(
        """
        UPDATE checkin_users
        SET birthday_month = 0, birthday_day = 0, birthday_source = '',
            qq_birthday_checked = 0, updated_at = ?
        WHERE user_id = ?
        """,
        (now, user_id),
    )
    return _row_to_preference(fetch_user_row(conn, user_id))


def mark_qq_birthday_checked(
    conn: sqlite3.Connection, user_id: str, *, now: str
) -> None:
    ensure_user(conn, user_id, now)
    conn.execute(
        "UPDATE checkin_users SET qq_birthday_checked = 1, updated_at = ? "
        "WHERE user_id = ?",
        (now, user_id),
    )


def unlock_achievements(
    conn: sqlite3.Connection, profile: CheckinProfile, *, now: str
) -> tuple[str, ...]:
    unlocked: list[str] = []
    ensure_user(conn, profile.user_id, now)
    for achievement_id, definition in ACHIEVEMENTS.items():
        value = (
            profile.total_days
            if definition["kind"] == "total"
            else profile.streak_days
        )
        if value < int(definition["threshold"]):
            continue
        changed = conn.execute(
            "INSERT OR IGNORE INTO checkin_achievements "
            "(user_id, achievement_id, unlocked_at) VALUES (?, ?, ?)",
            (profile.user_id, achievement_id, now),
        ).rowcount
        if changed:
            unlocked.append(achievement_id)
    preference = conn.execute(
        "SELECT selected_title_id FROM checkin_users WHERE user_id = ?",
        (profile.user_id,),
    ).fetchone()
    selected = str(preference["selected_title_id"] or "")
    unlocked_rows = conn.execute(
        "SELECT achievement_id FROM checkin_achievements WHERE user_id = ?",
        (profile.user_id,),
    ).fetchall()
    unlocked_ids = {str(row["achievement_id"]) for row in unlocked_rows}
    auto_title_id = next(
        (
            achievement_id
            for achievement_id in reversed(tuple(ACHIEVEMENTS))
            if achievement_id in unlocked_ids
        ),
        "",
    )
    if not selected and auto_title_id:
        conn.execute(
            "UPDATE checkin_users SET selected_title_id = ?, updated_at = ? "
            "WHERE user_id = ?",
            (auto_title_id, now, profile.user_id),
        )
    return tuple(unlocked)


def list_achievements(conn: sqlite3.Connection, user_id: str) -> tuple[str, ...]:
    rows = conn.execute(
        "SELECT achievement_id FROM checkin_achievements "
        "WHERE user_id = ? ORDER BY unlocked_at, achievement_id",
        (user_id,),
    ).fetchall()
    return tuple(str(row["achievement_id"]) for row in rows)


def select_title(
    conn: sqlite3.Connection, *, user_id: str, title: str, now: str
) -> str:
    title_id = (
        title
        if title in ACHIEVEMENTS
        else next(
            (key for key, value in ACHIEVEMENTS.items() if value["title"] == title),
            "",
        )
    )
    if not title_id:
        raise ValueError("未知称号")
    if title_id not in list_achievements(conn, user_id):
        raise ValueError("该称号尚未解锁")
    ensure_user(conn, user_id, now)
    conn.execute(
        "UPDATE checkin_users SET selected_title_id = ?, updated_at = ? "
        "WHERE user_id = ?",
        (title_id, now, user_id),
    )
    return title_id


def list_owned_theme_ids(conn: sqlite3.Connection, user_id: str) -> tuple[str, ...]:
    rows = conn.execute(
        """
        SELECT owned.theme_id
        FROM checkin_user_themes AS owned
        JOIN checkin_themes AS theme ON theme.theme_id = owned.theme_id
        WHERE owned.user_id = ? AND theme.enabled = 1
        ORDER BY theme.sort_order, owned.acquired_at
        """,
        (user_id,),
    ).fetchall()
    return tuple(str(row["theme_id"]) for row in rows)


def _apply_selected_theme(
    conn: sqlite3.Connection,
    *,
    user_id: str,
    theme_id: str,
    template_version: str,
    date_key: str,
    now: str,
    total_coins_after: int | None = None,
) -> None:
    conn.execute(
        "UPDATE checkin_users SET current_theme_id = ?, updated_at = ? "
        "WHERE user_id = ?",
        (theme_id, now, user_id),
    )
    if total_coins_after is None:
        conn.execute(
            """
            UPDATE checkin_records
            SET theme_id = ?, template_version = ?, updated_at = ?
            WHERE date_key = ? AND user_id = ?
            """,
            (theme_id, template_version, now, date_key, user_id),
        )
    else:
        conn.execute(
            """
            UPDATE checkin_records
            SET theme_id = ?, template_version = ?,
                total_coins_after = ?, updated_at = ?
            WHERE date_key = ? AND user_id = ?
            """,
            (theme_id, template_version, total_coins_after, now, date_key, user_id),
        )


def purchase_theme(
    conn: sqlite3.Connection,
    *,
    user_id: str,
    theme_id: str,
    configured_cost: int | None,
    date_key: str,
    now: str,
) -> ThemePurchaseResult:
    ensure_user(conn, user_id, now)
    theme_row = conn.execute(
        "SELECT price, version FROM checkin_themes WHERE theme_id = ? AND enabled = 1",
        (theme_id,),
    ).fetchone()
    if theme_row is None:
        raise ValueError("未知或已停用的主题")
    cost = int(theme_row["price"] or 0) if configured_cost is None else configured_cost
    template_version = f"{theme_id}:{int(theme_row['version'] or 1)}"
    profile_row = fetch_user_row(conn, user_id)
    existing = conn.execute(
        "SELECT 1 FROM checkin_user_themes WHERE user_id = ? AND theme_id = ?",
        (user_id, theme_id),
    ).fetchone()
    if existing is not None:
        _apply_selected_theme(
            conn,
            user_id=user_id,
            theme_id=theme_id,
            template_version=template_version,
            date_key=date_key,
            now=now,
        )
        return ThemePurchaseResult(
            True,
            row_to_profile(profile_row),
            theme_id,
            0,
            True,
            "该主题已经购买，已为你切换。",
        )
    coins = int(profile_row["coins"] or 0)
    if coins < cost:
        return ThemePurchaseResult(
            False,
            row_to_profile(profile_row),
            theme_id,
            cost,
            False,
            f"金币不足，需要 {cost}，当前只有 {coins}。",
        )
    remaining = coins - cost
    conn.execute(
        "UPDATE checkin_users SET coins = ?, updated_at = ? WHERE user_id = ?",
        (remaining, now, user_id),
    )
    conn.execute(
        "INSERT INTO checkin_user_themes (user_id, theme_id, price_paid, acquired_at) "
        "VALUES (?, ?, ?, ?)",
        (user_id, theme_id, cost, now),
    )
    _apply_selected_theme(
        conn,
        user_id=user_id,
        theme_id=theme_id,
        template_version=template_version,
        date_key=date_key,
        now=now,
        total_coins_after=remaining,
    )
    return ThemePurchaseResult(
        True,
        row_to_profile(fetch_user_row(conn, user_id)),
        theme_id,
        cost,
        False,
        f"购买成功，消耗 {cost} 金币并已切换主题。",
    )


def select_theme(
    conn: sqlite3.Connection,
    *,
    user_id: str,
    theme_id: str,
    date_key: str,
    now: str,
) -> str:
    ensure_user(conn, user_id, now)
    theme_row = conn.execute(
        "SELECT version FROM checkin_themes WHERE theme_id = ? AND enabled = 1",
        (theme_id,),
    ).fetchone()
    if theme_row is None:
        raise ValueError("未知或已停用的主题")
    owned = conn.execute(
        "SELECT 1 FROM checkin_user_themes WHERE user_id = ? AND theme_id = ?",
        (user_id, theme_id),
    ).fetchone()
    if owned is None:
        raise ValueError("该主题尚未购买")
    _apply_selected_theme(
        conn,
        user_id=user_id,
        theme_id=theme_id,
        template_version=f"{theme_id}:{int(theme_row['version'] or 1)}",
        date_key=date_key,
        now=now,
    )
    return theme_id


def add_global_event(
    conn: sqlite3.Connection,
    *,
    event_type: str,
    date_value: str,
    name: str,
    created_by: str,
    now: str,
) -> CheckinGlobalEvent:
    try:
        cursor = conn.execute(
            """
            INSERT INTO checkin_global_events
            (event_type, date_value, name, created_by, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (event_type, date_value, name, created_by, now, now),
        )
    except sqlite3.IntegrityError as exc:
        raise ValueError("该日期已存在同类型事件") from exc
    row = conn.execute(
        "SELECT * FROM checkin_global_events WHERE event_id = ?",
        (cursor.lastrowid,),
    ).fetchone()
    return _row_to_global_event(row)


def list_global_events(conn: sqlite3.Connection) -> tuple[CheckinGlobalEvent, ...]:
    rows = conn.execute(
        "SELECT * FROM checkin_global_events "
        "ORDER BY event_type, date_value, event_id"
    ).fetchall()
    return tuple(_row_to_global_event(row) for row in rows)


def delete_global_event(conn: sqlite3.Connection, event_id: int) -> bool:
    changed = conn.execute(
        "DELETE FROM checkin_global_events WHERE event_id = ?",
        (event_id,),
    ).rowcount
    return bool(changed)


def events_for_date(
    conn: sqlite3.Connection, *, exact_date: str, annual_date: str
) -> tuple[CheckinGlobalEvent, ...]:
    rows = conn.execute(
        """
        SELECT * FROM checkin_global_events
        WHERE (event_type = 'once' AND date_value = ?)
           OR (event_type = 'annual' AND date_value = ?)
        ORDER BY CASE event_type WHEN 'once' THEN 0 ELSE 1 END, event_id
        """,
        (exact_date, annual_date),
    ).fetchall()
    return tuple(_row_to_global_event(row) for row in rows)


def _row_to_preference(row: sqlite3.Row) -> CheckinUserPreference:
    return CheckinUserPreference(
        user_id=str(row["user_id"]),
        birthday_month=int(row["birthday_month"] or 0),
        birthday_day=int(row["birthday_day"] or 0),
        birthday_source=str(row["birthday_source"] or ""),
        qq_birthday_checked=bool(row["qq_birthday_checked"]),
        selected_title_id=str(row["selected_title_id"] or ""),
        created_at=str(row["created_at"] or ""),
        updated_at=str(row["updated_at"] or ""),
        current_theme_id=str(row["current_theme_id"] or "default"),
    )


def _row_to_global_event(row: sqlite3.Row) -> CheckinGlobalEvent:
    return CheckinGlobalEvent(
        event_id=int(row["event_id"]),
        event_type=str(row["event_type"]),
        date_value=str(row["date_value"]),
        name=str(row["name"]),
        created_by=str(row["created_by"] or ""),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
    )
