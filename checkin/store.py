from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import closing
from datetime import date, datetime
from pathlib import Path
import sqlite3
from typing import Any, TypeVar

from ..async_utils import run_locked_io
from . import features, ranking, records, schema, snapshot as backup_store
from .models import (
    SHANGHAI_TZ,
    BackgroundRefreshResult,
    BoostPurchaseResult,
    CheckinGlobalEvent,
    CheckinProfile,
    CheckinRecord,
    CheckinResult,
    CheckinUserPreference,
    CoinSpendResult,
    ThemePurchaseResult,
    validate_checkin_render_tier,
)
from .rules import CheckinRewardSettings
from .snapshot import (
    clean_event_name,
    validate_checkin_snapshot,
    validate_global_event_date,
    validate_greeting_source,
    validate_month_day,
)


_T = TypeVar("_T")


class CheckinStore:
    def __init__(self, data_dir: Path | str):
        self._db_path = Path(data_dir) / "checkin.sqlite3"
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = asyncio.Lock()
        self._init_db()

    @staticmethod
    def today_key() -> str:
        return datetime.now(SHANGHAI_TZ).date().isoformat()

    @staticmethod
    def now_iso() -> str:
        return datetime.now(SHANGHAI_TZ).isoformat(timespec="seconds")

    def _connect(self) -> sqlite3.Connection:
        return schema.connect_checkin_db(self._db_path)

    def _init_db(self) -> None:
        with closing(self._connect()) as conn:
            schema.init_checkin_db(conn, self._db_path)

    def _run_sync_read(
        self, fn: Callable[..., _T], /, *args: Any, **kwargs: Any
    ) -> _T:
        with closing(self._connect()) as conn:
            return fn(conn, *args, **kwargs)

    def _run_sync_write(
        self,
        fn: Callable[..., _T],
        /,
        *args: Any,
        immediate: bool = True,
        **kwargs: Any,
    ) -> _T:
        with closing(self._connect()) as conn:
            if immediate:
                conn.execute("BEGIN IMMEDIATE")
            try:
                result = fn(conn, *args, **kwargs)
                if conn.in_transaction:
                    conn.commit()
                return result
            except Exception:
                if conn.in_transaction:
                    conn.rollback()
                raise

    async def _run_read(
        self, fn: Callable[..., _T], /, *args: Any, **kwargs: Any
    ) -> _T:
        async with self._lock:
            return await run_locked_io(self._run_sync_read, fn, *args, **kwargs)

    async def _run_write(
        self,
        fn: Callable[..., _T],
        /,
        *args: Any,
        immediate: bool = True,
        **kwargs: Any,
    ) -> _T:
        async with self._lock:
            return await run_locked_io(
                self._run_sync_write,
                fn,
                *args,
                immediate=immediate,
                **kwargs,
            )

    def converge_legacy_group_policy_schema(self) -> dict[str, object]:
        with closing(self._connect()) as conn:
            return schema.converge_legacy_group_policy_schema(conn, self._db_path)

    async def list_group_content_safety_records(self) -> list[dict[str, object]]:
        return await self._run_read(
            schema.list_group_content_safety_records
        )

    async def list_month_records(
        self, *, user_id: str, month: str
    ) -> list[CheckinRecord]:
        """只返回目标月内的签到记录，按日期升序；空用户不建档。"""
        user_id = str(user_id or "")
        start, end = records.month_bounds(
            str(month or ""), current_month=self.today_key()[:7]
        )
        if not user_id:
            return []
        return await self._run_read(records.list_month_records, user_id, start, end)

    async def find_profile(self, user_id: str) -> CheckinProfile | None:
        user_id = str(user_id or "")
        if not user_id:
            return None
        return await self._run_read(records.find_profile, user_id)

    async def get_profile(self, user_id: str) -> CheckinProfile:
        user_id = str(user_id or "")
        return await self._run_write(
            records.get_or_create_profile,
            user_id,
            immediate=False,
            now=self.now_iso(),
        )

    async def list_checkin_members(
        self,
        *,
        query: str = "",
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, object]:
        query = str(query or "").strip()
        if len(query) > 64:
            raise ValueError("搜索内容不能超过 64 个字符")
        if not 1 <= limit <= 100:
            raise ValueError("limit must be between 1 and 100")
        if not 0 <= offset <= 1_000_000:
            raise ValueError("offset must be between 0 and 1000000")
        return await self._run_read(
            records.list_checkin_members,
            query=query,
            limit=int(limit),
            offset=int(offset),
            today_key=self.today_key(),
        )

    async def update_checkin_member(
        self,
        *,
        user_id: str,
        coins: int,
        affection: float,
        total_days: int,
        streak_days: int,
        boost_action: str = "keep",
    ) -> dict[str, dict[str, object]]:
        clean_user_id, normalized_affection = records.validate_member_update(
            user_id=user_id,
            coins=coins,
            affection=affection,
            total_days=total_days,
            streak_days=streak_days,
            boost_action=boost_action,
        )
        return await self._run_write(
            records.update_checkin_member,
            user_id=clean_user_id,
            coins=coins,
            affection=normalized_affection,
            total_days=total_days,
            streak_days=streak_days,
            boost_action=boost_action,
            today_key=self.today_key(),
            now=self.now_iso(),
        )

    async def get_today_record(self, user_id: str) -> CheckinRecord | None:
        return await self._run_read(
            records.get_record,
            date_key=self.today_key(),
            user_id=str(user_id or ""),
        )

    async def checkin(
        self,
        *,
        user_id: str,
        username: str,
        bot_name: str,
        theme_id: str = "default",
        template_version: str = "default:1",
        group_id: str = "",
        group_name: str = "",
        platform: str = "",
        reward_settings: CheckinRewardSettings | None = None,
    ) -> CheckinResult:
        user_id = str(user_id or "")
        if not user_id:
            raise ValueError("user_id is required")
        return await self._run_write(
            records.checkin,
            date_key=self.today_key(),
            now=self.now_iso(),
            user_id=user_id,
            username=str(username or user_id),
            bot_name=str(bot_name or "neko"),
            theme_id=str(theme_id or "default"),
            template_version=str(template_version or "default:1"),
            group_id=str(group_id or ""),
            group_name=str(group_name or ""),
            platform=str(platform or ""),
            reward_settings=reward_settings,
        )

    async def purchase_boost(self, *, user_id: str, days: int) -> BoostPurchaseResult:
        return await self._run_write(
            records.purchase_boost,
            date_key=self.today_key(),
            now=self.now_iso(),
            user_id=str(user_id or ""),
            days=days,
        )

    async def update_record_background(
        self,
        *,
        user_id: str,
        date_key: str,
        mode: str,
        source: str = "",
        illust_id: str = "",
        title: str = "",
        author: str = "",
        quality: str = "",
    ) -> None:
        user_id = str(user_id or "")
        date_key = str(date_key or "")
        if not user_id or not date_key:
            return
        await self._run_write(
            records.update_record_background,
            user_id=user_id,
            date_key=date_key,
            mode=str(mode or ""),
            source=str(source or ""),
            illust_id=str(illust_id or ""),
            title=str(title or ""),
            author=str(author or ""),
            quality=str(quality or ""),
            now=self.now_iso(),
        )

    async def update_record_render_tier(
        self,
        *,
        user_id: str,
        date_key: str,
        render_tier: str,
    ) -> CheckinRecord:
        validated_tier = validate_checkin_render_tier(render_tier)
        user_id = str(user_id or "")
        date_key = str(date_key or "")
        if not user_id or not date_key:
            raise ValueError("user_id and date_key are required")
        return await self._run_write(
            records.update_record_render_tier,
            user_id=user_id,
            date_key=date_key,
            render_tier=validated_tier,
            now=self.now_iso(),
        )

    async def purchase_background_refresh(
        self,
        *,
        user_id: str,
        cost: int,
        mode: str,
        source: str,
        illust_id: str,
        title: str,
        author: str,
        quality: str = "",
    ) -> BackgroundRefreshResult:
        user_id = str(user_id or "")
        if not user_id:
            raise ValueError("user_id is required")
        return await self._run_write(
            records.purchase_background_refresh,
            user_id=user_id,
            cost=max(0, int(cost)),
            mode=str(mode or ""),
            source=str(source or ""),
            illust_id=str(illust_id or ""),
            title=str(title or ""),
            author=str(author or ""),
            quality=str(quality or ""),
            date_key=self.today_key(),
            now=self.now_iso(),
        )

    async def spend_coins(self, *, user_id: str, cost: int) -> CoinSpendResult:
        if isinstance(cost, bool) or not isinstance(cost, int) or cost < 0:
            raise ValueError("coin cost must be a non-negative integer")
        user_id = str(user_id or "")
        if not user_id:
            raise ValueError("user_id is required")
        return await self._run_write(
            records.spend_coins,
            user_id=user_id,
            cost=int(cost),
            now=self.now_iso(),
        )

    async def add_coins(self, *, user_id: str, amount: int) -> CoinSpendResult:
        """退回金币，用于跨插件发放失败后的补偿。"""
        if isinstance(amount, bool) or not isinstance(amount, int) or amount <= 0:
            raise ValueError("coin amount must be a positive integer")
        user_id = str(user_id or "")
        if not user_id:
            raise ValueError("user_id is required")
        return await self._run_write(
            records.add_coins,
            user_id=user_id,
            amount=int(amount),
            now=self.now_iso(),
        )

    async def update_record_content(
        self,
        *,
        user_id: str,
        date_key: str,
        event_key: str,
        event_label: str,
        greeting: str,
        greeting_source: str,
        secondary_note: str,
        template_version: str,
        greeting_attribution: str = "",
    ) -> CheckinRecord:
        """Persist local content once and permit only one remote-source upgrade."""
        validated_source = validate_greeting_source(greeting_source, "greeting_source")
        user_id = str(user_id or "")
        date_key = str(date_key or "")
        if not user_id or not date_key:
            raise ValueError("user_id and date_key are required")
        return await self._run_write(
            records.update_record_content,
            user_id=user_id,
            date_key=date_key,
            event_key=str(event_key or ""),
            event_label=str(event_label or ""),
            greeting=str(greeting or ""),
            greeting_source=validated_source,
            secondary_note=str(secondary_note or ""),
            template_version=str(template_version or "default:1"),
            greeting_attribution=str(greeting_attribution or ""),
            now=self.now_iso(),
        )

    async def refresh_record_greeting(
        self,
        *,
        user_id: str,
        date_key: str,
        greeting: str,
        greeting_source: str,
        greeting_attribution: str = "",
    ) -> CheckinRecord:
        """Refresh an already remote-generated greeting without reopening content upgrades."""
        validated_source = validate_greeting_source(greeting_source, "greeting_source")
        if validated_source not in {"ai", "hitokoto"}:
            raise ValueError("greeting_source must be ai or hitokoto")
        user_id = str(user_id or "")
        date_key = str(date_key or "")
        if not user_id or not date_key:
            raise ValueError("user_id and date_key are required")
        return await self._run_write(
            records.refresh_record_greeting,
            user_id=user_id,
            date_key=date_key,
            greeting=str(greeting or ""),
            greeting_source=validated_source,
            greeting_attribution=str(greeting_attribution or ""),
            now=self.now_iso(),
        )

    async def list_checkin_groups(self) -> list[dict[str, object]]:
        return await self._run_read(
            ranking.list_checkin_groups, today_key=self.today_key()
        )

    async def get_group_ranking(
        self,
        *,
        group_id: str,
        ranking_type: str = "today",
        month: str = "",
        limit: int = 10,
    ) -> dict[str, object]:
        group_id = str(group_id or "").strip()
        if not group_id:
            raise ValueError("group_id is required")
        ranking_type = str(ranking_type or "today").strip().lower()
        if ranking_type not in ranking.RANKING_TYPES:
            raise ValueError("ranking type must be today, month, streak or total")
        today_key = self.today_key()
        month = ranking.validate_ranking_month(
            str(month or today_key[:7]).strip()
        )
        limit = max(1, min(int(limit), 100))
        return await self._run_read(
            ranking.get_group_ranking,
            group_id=group_id,
            ranking_type=ranking_type,
            month=month,
            limit=limit,
            today_key=today_key,
        )

    async def get_group_trend(
        self, *, group_id: str, days: int = 7
    ) -> list[dict[str, object]]:
        group_id = str(group_id or "").strip()
        if not group_id:
            raise ValueError("group_id is required")
        days = 30 if int(days) == 30 else 7
        return await self._run_read(
            ranking.get_group_trend,
            group_id=group_id,
            days=days,
            today_key=self.today_key(),
        )

    async def get_checkin_overview(self) -> dict[str, int]:
        return await self._run_read(
            ranking.get_checkin_overview, today_key=self.today_key()
        )

    async def find_user_preference(self, user_id: str) -> CheckinUserPreference | None:
        user_id = str(user_id or "")
        if not user_id:
            return None
        return await self._run_read(features.find_user_preference, user_id)

    async def get_user_preference(self, user_id: str) -> CheckinUserPreference:
        user_id = str(user_id or "")
        if not user_id:
            raise ValueError("user_id is required")
        return await self._run_write(
            features.get_or_create_preference,
            user_id,
            immediate=False,
            now=self.now_iso(),
        )

    async def set_birthday(
        self, *, user_id: str, month: int, day: int, source: str
    ) -> CheckinUserPreference:
        validate_month_day(month, day)
        if source not in {"manual", "qq"}:
            raise ValueError("birthday source must be manual or qq")
        user_id = str(user_id or "")
        if not user_id:
            raise ValueError("user_id is required")
        return await self._run_write(
            features.set_birthday,
            user_id=user_id,
            month=month,
            day=day,
            source=source,
            now=self.now_iso(),
        )

    async def set_qq_birthday_if_not_manual(
        self, *, user_id: str, month: int, day: int
    ) -> CheckinUserPreference:
        validate_month_day(month, day)
        user_id = str(user_id or "")
        if not user_id:
            raise ValueError("user_id is required")
        return await self._run_write(
            features.set_qq_birthday_if_not_manual,
            user_id=user_id,
            month=month,
            day=day,
            now=self.now_iso(),
        )

    async def clear_birthday(self, user_id: str) -> CheckinUserPreference:
        user_id = str(user_id or "")
        if not user_id:
            raise ValueError("user_id is required")
        return await self._run_write(
            features.clear_birthday, user_id, now=self.now_iso()
        )

    async def mark_qq_birthday_checked(self, user_id: str) -> None:
        user_id = str(user_id or "")
        if not user_id:
            raise ValueError("user_id is required")
        await self._run_write(
            features.mark_qq_birthday_checked, user_id, now=self.now_iso()
        )

    async def unlock_achievements(self, profile: CheckinProfile) -> tuple[str, ...]:
        return await self._run_write(
            features.unlock_achievements, profile, now=self.now_iso()
        )

    async def list_achievements(self, user_id: str) -> tuple[str, ...]:
        return await self._run_read(
            features.list_achievements, str(user_id or "")
        )

    async def select_title(self, *, user_id: str, title: str) -> str:
        user_id = str(user_id or "")
        if not user_id:
            raise ValueError("user_id is required")
        return await self._run_write(
            features.select_title,
            user_id=user_id,
            title=str(title or ""),
            now=self.now_iso(),
        )

    async def list_owned_theme_ids(self, user_id: str) -> tuple[str, ...]:
        user_id = str(user_id or "")
        if not user_id:
            return ()
        return await self._run_read(features.list_owned_theme_ids, user_id)

    async def purchase_theme(
        self,
        *,
        user_id: str,
        theme_id: str,
        cost: int | None = None,
    ) -> ThemePurchaseResult:
        if cost is not None and (
            isinstance(cost, bool) or not isinstance(cost, int) or not 0 <= cost <= 5000
        ):
            raise ValueError("theme cost must be an integer between 0 and 5000")
        user_id = str(user_id or "")
        theme_id = str(theme_id or "")
        if not user_id:
            raise ValueError("user_id is required")
        if not theme_id or theme_id == "default":
            raise ValueError("默认主题无需购买")
        return await self._run_write(
            features.purchase_theme,
            user_id=user_id,
            theme_id=theme_id,
            configured_cost=cost,
            date_key=self.today_key(),
            now=self.now_iso(),
        )

    async def select_theme(self, *, user_id: str, theme_id: str) -> str:
        user_id = str(user_id or "")
        theme_id = str(theme_id or "")
        if not user_id:
            raise ValueError("user_id is required")
        if not theme_id:
            raise ValueError("theme_id is required")
        return await self._run_write(
            features.select_theme,
            user_id=user_id,
            theme_id=theme_id,
            date_key=self.today_key(),
            now=self.now_iso(),
        )

    async def add_global_event(
        self, *, event_type: str, date_value: str, name: str, created_by: str
    ) -> CheckinGlobalEvent:
        normalized_type, normalized_date = validate_global_event_date(
            event_type, date_value
        )
        clean_name = clean_event_name(name)
        return await self._run_write(
            features.add_global_event,
            event_type=normalized_type,
            date_value=normalized_date,
            name=clean_name,
            created_by=str(created_by or ""),
            now=self.now_iso(),
        )

    async def list_global_events(self) -> tuple[CheckinGlobalEvent, ...]:
        return await self._run_read(features.list_global_events)

    async def delete_global_event(self, event_id: int) -> bool:
        return await self._run_write(
            features.delete_global_event, int(event_id)
        )

    async def events_for_date(self, date_key: str) -> tuple[CheckinGlobalEvent, ...]:
        day = date.fromisoformat(date_key)
        return await self._run_read(
            features.events_for_date,
            exact_date=day.isoformat(),
            annual_date=day.strftime("%m-%d"),
        )

    def _import_snapshot_sync(self, snapshot: dict[str, Any]) -> dict[str, Any]:
        normalized = validate_checkin_snapshot(snapshot)
        return self._run_sync_write(
            backup_store.import_snapshot,
            normalized,
            imported_at=self.now_iso(),
        )

    async def export_snapshot(self) -> dict[str, Any]:
        return await self._run_read(
            backup_store.export_snapshot, exported_at=self.now_iso()
        )

    async def import_snapshot(self, snapshot: dict[str, Any]) -> dict[str, Any]:
        async with self._lock:
            return await run_locked_io(self._import_snapshot_sync, snapshot)

    async def import_snapshot_with_rollback(
        self,
        snapshot: dict[str, Any],
        write_rollback: Callable[[dict[str, Any]], Path],
        *,
        finish_rollback: Callable[[Path, bool], None] | None = None,
    ) -> tuple[Path, dict[str, Any]]:
        """在同一把锁内导出回滚备份并导入快照。

        回滚备份和导入必须原子完成，否则两步之间的并发签到会被导入
        覆盖、却不在回滚备份里。
        """

        def restore() -> tuple[Path, dict[str, Any]]:
            current = self._run_sync_read(
                backup_store.export_snapshot, exported_at=self.now_iso()
            )
            path = write_rollback(current)
            try:
                result = self._import_snapshot_sync(snapshot)
            except ValueError:
                # 由副本创建方决定如何清理。数据库写入异常保留副本供恢复。
                if finish_rollback is not None:
                    finish_rollback(path, False)
                raise
            if finish_rollback is not None:
                finish_rollback(path, True)
            return path, result

        async with self._lock:
            return await run_locked_io(restore)
