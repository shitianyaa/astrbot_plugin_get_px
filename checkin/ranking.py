from __future__ import annotations

from datetime import date, timedelta
import re
import sqlite3


_MONTH_PATTERN = re.compile(r"\d{4}-\d{2}")
RANKING_TYPES = {"today", "month", "streak", "total"}


def validate_ranking_month(month: str) -> str:
    if not _MONTH_PATTERN.fullmatch(month):
        raise ValueError("month must use YYYY-MM")
    try:
        date.fromisoformat(f"{month}-01")
    except ValueError as exc:
        raise ValueError("month must use YYYY-MM") from exc
    return month


def list_checkin_groups(
    conn: sqlite3.Connection, *, today_key: str
) -> list[dict[str, object]]:
    month = today_key[:7]
    rows = conn.execute(
        """
        SELECT group_id,
               COALESCE(NULLIF(MAX(group_name), ''), group_id) AS group_name,
               MAX(platform) AS platform,
               MAX(last_seen_at) AS last_seen_at,
               COUNT(DISTINCT CASE WHEN date_key = ? THEN user_id END) AS today_count,
               COUNT(DISTINCT CASE WHEN substr(date_key, 1, 7) = ?
                              THEN date_key || ':' || user_id END) AS month_count
        FROM checkin_group_presence
        GROUP BY group_id
        ORDER BY last_seen_at DESC, group_id
        """,
        (today_key, month),
    ).fetchall()
    return [dict(row) for row in rows]


def get_group_ranking(
    conn: sqlite3.Connection,
    *,
    group_id: str,
    ranking_type: str,
    month: str,
    limit: int,
    today_key: str,
) -> dict[str, object]:
    rows = conn.execute(
        """
        SELECT date_key, user_id, username, first_seen_at, last_seen_at
        FROM checkin_group_presence
        WHERE group_id = ?
        ORDER BY date_key, first_seen_at, user_id
        """,
        (group_id,),
    ).fetchall()
    grouped: dict[str, list[dict[str, object]]] = {}
    for row in rows:
        item = dict(row)
        grouped.setdefault(str(item["user_id"]), []).append(item)

    entries: list[dict[str, object]] = []
    for user_id, user_rows in grouped.items():
        latest = max(user_rows, key=lambda item: str(item["last_seen_at"]))
        dates = sorted({str(item["date_key"]) for item in user_rows})
        first_seen = min(str(item["first_seen_at"]) for item in user_rows)
        if ranking_type == "today":
            matching = [item for item in user_rows if item["date_key"] == today_key]
            if not matching:
                continue
            first_seen = min(str(item["first_seen_at"]) for item in matching)
            value: object = first_seen
        elif ranking_type == "month":
            matching_dates = [item for item in dates if item.startswith(month + "-")]
            if not matching_dates:
                continue
            value = len(matching_dates)
            month_rows = [
                item
                for item in user_rows
                if str(item["date_key"]).startswith(month + "-")
            ]
            first_seen = min(str(item["first_seen_at"]) for item in month_rows)
        elif ranking_type == "streak":
            value = _current_streak(dates, today_key)
            if not value:
                continue
        else:
            value = len(dates)
        entries.append(
            {
                "user_id": user_id,
                "username": str(latest["username"] or user_id),
                "value": value,
                "first_seen_at": first_seen,
            }
        )

    if ranking_type == "today":
        entries.sort(key=lambda item: (item["value"], item["user_id"]))
    else:
        entries.sort(
            key=lambda item: (
                -int(item["value"]),
                item["first_seen_at"],
                item["user_id"],
            )
        )
    for rank, entry in enumerate(entries, 1):
        entry["rank"] = rank
    return {
        "group_id": group_id,
        "type": ranking_type,
        "month": month,
        "total": len(entries),
        "entries": entries[:limit],
        "all_entries": entries,
    }


def get_group_trend(
    conn: sqlite3.Connection, *, group_id: str, days: int, today_key: str
) -> list[dict[str, object]]:
    end = date.fromisoformat(today_key)
    start = end - timedelta(days=days - 1)
    rows = conn.execute(
        """
        SELECT date_key, COUNT(DISTINCT user_id) AS count
        FROM checkin_group_presence
        WHERE group_id = ? AND date_key BETWEEN ? AND ?
        GROUP BY date_key
        """,
        (group_id, start.isoformat(), end.isoformat()),
    ).fetchall()
    counts = {str(row["date_key"]): int(row["count"]) for row in rows}
    return [
        {
            "date": (day := (start + timedelta(days=index)).isoformat()),
            "count": counts.get(day, 0),
        }
        for index in range(days)
    ]


def get_checkin_overview(
    conn: sqlite3.Connection, *, today_key: str
) -> dict[str, int]:
    month = today_key[:7]
    row = conn.execute(
        """
        SELECT COUNT(DISTINCT CASE WHEN date_key = ? THEN user_id END) AS today_checkins,
               COUNT(DISTINCT CASE WHEN date_key = ? THEN group_id END) AS active_groups,
               COUNT(DISTINCT CASE WHEN substr(date_key, 1, 7) = ? THEN user_id END) AS month_users
        FROM checkin_group_presence
        """,
        (today_key, today_key, month),
    ).fetchone()
    return {
        "today_checkins": int(row["today_checkins"] or 0),
        "active_groups": int(row["active_groups"] or 0),
        "month_users": int(row["month_users"] or 0),
    }


def _current_streak(date_keys: list[str], today_key: str) -> int:
    if not date_keys:
        return 0
    today = date.fromisoformat(today_key)
    signed = {date.fromisoformat(item) for item in date_keys}
    cursor = today if today in signed else today - timedelta(days=1)
    if cursor not in signed:
        return 0
    streak = 0
    while cursor in signed:
        streak += 1
        cursor -= timedelta(days=1)
    return streak
