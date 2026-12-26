from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import closing
from datetime import date, datetime
from pathlib import Path
import secrets
import sqlite3
import threading
from typing import Any, TypeVar
import weakref

from ..async_utils import run_locked_io
from . import features, ranking, records, schema, snapshot as backup_store
from .models import (
    SHANGHAI_TZ,
    ActiveCoinHoldError,
    BackgroundRefreshResult,
    BoostPurchaseResult,
    CheckinGlobalEvent,
    CheckinProfile,
    CheckinRecord,
    CheckinResult,
    CheckinUserPreference,
    CoinHoldResult,
    CoinSpendResult,
    ThemePurchaseResult,
    get_checkin_theme,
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


class _WalletState:
    """同一事件循环中连接同一数据库的 Store 共用锁和预留。"""

    def __init__(self) -> None:
        self.lock = asyncio.Lock()
        self.holds: dict[str, tuple[str, int]] = {}


# Store 可由初始化工作线程创建。最后一个 Store 退出后无需永久保留路径。
_wallet_states: weakref.WeakValueDictionary[Path, _WalletState] = weakref.WeakValueDictionary()
_registry_lock = threading.Lock()


class CheckinStore:
    def __init__(self, data_dir: Path | str):
        self._db_path = Path(data_dir) / "checkin.sqlite3"
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        path = self._db_path.resolve()
        with _registry_lock:
            self._wallet = _wallet_states.setdefault(path, _WalletState())
        self._lock = self._wallet.lock
        self._coin_holds = self._wallet.holds
        self._init_db()

    def _held_coins_unlocked(self, user_id: str) -> int:
        hold = self._coin_holds.get(user_id)
        return hold[1] if hold is not None else 0

    def _check_import_allowed(self) -> None:
        if self._coin_holds:
            raise ActiveCoinHoldError("有收费取图正在进行，请稍后再导入签到备份。")

    def has_active_image_hold(self, user_id: str) -> bool:
        return str(user_id or "") in self._coin_holds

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

    async def _run_write_with_hold(
        self,
        fn: Callable[..., _T],
        /,
        *,
        user_id: str,
        dated: bool = False,
        **kwargs: Any,
    ) -> _T:
        async with self._lock:
            reserved_coins = self._held_coins_unlocked(user_id)

            def write(conn: sqlite3.Connection) -> _T:
                # 等待 Store 锁或 BEGIN IMMEDIATE 时可能跨过北京时间午夜。
                if dated:
                    kwargs["date_key"] = self.today_key()
                return fn(
                    conn, user_id=user_id, now=self.now_iso(),
                    reserved_coins=reserved_coins, **kwargs,
                )

            return await run_locked_io(self._run_sync_write, write)

    async def get_balance_snapshot(self, user_id: str) -> tuple[int, int]:
        """返回 (账面金币, 在途取图冻结金币)，无档案时按 0 返回且不建档。"""
        user_id = str(user_id or "")
        if not user_id:
            return 0, 0
        async with self._lock:
            profile = await run_locked_io(
                self._run_sync_read, records.find_profile, user_id
            )
            balance = profile.coins if profile is not None else 0
            return balance, self._held_coins_unlocked(user_id)

    async def acquire_image_hold(
        self,
        *,
        user_id: str,
        unit_cost: int,
        requested_count: int,
        allow_partial: bool,
    ) -> CoinHoldResult:
        """在 Store 锁内原子检查账面余额并登记收费取图预留，不自动建档。"""
        if isinstance(unit_cost, bool) or not isinstance(unit_cost, int) or unit_cost <= 0:
            raise ValueError("unit_cost must be a positive integer")
        if (
            isinstance(requested_count, bool)
            or not isinstance(requested_count, int)
            or requested_count < 1
        ):
            raise ValueError("requested_count must be a positive integer")
        user_id = str(user_id or "")
        if not user_id.strip():
            raise ValueError("user_id is required")
        async with self._lock:
            if user_id in self._coin_holds:
                return CoinHoldResult(
                    status="busy",
                    message="当前已有一笔收费取图正在执行，请稍后另发消息再试。",
                )
            profile = await run_locked_io(
                self._run_sync_read, records.find_profile, user_id
            )
            balance = profile.coins if profile is not None else 0
            if allow_partial:
                affordable = balance // unit_cost
                if affordable <= 0:
                    return CoinHoldResult(
                        status="insufficient",
                        balance=balance,
                        available=balance,
                        message="现在的金币不够取图，签到后再来吧。",
                    )
                reserved_count = min(requested_count, affordable)
            else:
                needed = unit_cost * requested_count
                if balance < needed:
                    return CoinHoldResult(
                        status="insufficient",
                        balance=balance,
                        available=balance,
                        message=f"金币不足，需要 {needed}，当前只有 {balance}。",
                    )
                reserved_count = requested_count
            reserved_coins = unit_cost * reserved_count
            owner = secrets.token_hex(16)
            self._coin_holds[user_id] = (owner, reserved_coins)
            return CoinHoldResult(
                status="acquired",
                owner=owner,
                reserved_count=reserved_count,
                reserved_coins=reserved_coins,
                balance=balance,
                available=balance - reserved_coins,
            )

    async def settle_image_hold(
        self,
        *,
        user_id: str,
        owner: str,
        actual_cost: int,
    ) -> CoinSpendResult:
        """按预留令牌结算实际扣款，工作线程结束后再释放预留。"""
        if isinstance(actual_cost, bool) or not isinstance(actual_cost, int) or actual_cost < 0:
            raise ValueError("actual_cost must be a non-negative integer")
        user_id = str(user_id or "")
        if not user_id or not owner:
            raise ValueError("user_id and owner are required")
        async with self._lock:
            current = self._coin_holds.get(user_id)
            if current is None or current[0] != owner:
                raise ValueError("invalid or already settled coin hold")
            if actual_cost > current[1]:
                raise ValueError("actual cost exceeds reserved coin hold")
            try:
                if actual_cost == 0:
                    profile = await run_locked_io(
                        self._run_sync_read, records.find_profile, user_id
                    )
                    if profile is None:
                        raise LookupError("预留对应的用户档案不存在")
                    return CoinSpendResult(
                        success=True,
                        profile=profile,
                        cost=0,
                        message="无需扣费",
                    )
                return await run_locked_io(
                    self._run_sync_write,
                    records.spend_coins,
                    user_id=user_id,
                    cost=actual_cost,
                    now=self.now_iso(),
                    reserved_coins=0,
                )
            finally:
                if self._coin_holds.get(user_id) == current:
                    self._coin_holds.pop(user_id, None)

    async def release_image_hold(self, *, user_id: str, owner: str) -> bool:
        """按令牌释放未扣款的在途预留。"""
        user_id = str(user_id or "")
        if not user_id or not owner:
            return False
        async with self._lock:
            current = self._coin_holds.get(user_id)
            if current is None or current[0] != owner:
                return False
            self._coin_holds.pop(user_id, None)
            return True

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
        async with self._lock:
            held = self._held_coins_unlocked(clean_user_id)
            if coins < held:
                raise ActiveCoinHoldError(
                    f"该成员当前有 {held} 金币正在取图结算中，调整后的金币不能低于 {held}。"
                )
            return await run_locked_io(
                self._run_sync_write,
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
        template_version: str = "",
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
            template_version=str(template_version or get_checkin_theme(theme_id).template_version),
            group_id=str(group_id or ""),
            group_name=str(group_name or ""),
            platform=str(platform or ""),
            reward_settings=reward_settings,
        )

    async def purchase_boost(self, *, user_id: str, days: int) -> BoostPurchaseResult:
        return await self._run_write_with_hold(
            records.purchase_boost,
            dated=True,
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
        expected_date_key: str = "",
    ) -> BackgroundRefreshResult:
        user_id = str(user_id or "")
        if not user_id:
            raise ValueError("user_id is required")
        return await self._run_write_with_hold(
            records.purchase_background_refresh,
            dated=True,
            user_id=user_id,
            cost=max(0, int(cost)),
            mode=str(mode or ""),
            source=str(source or ""),
            illust_id=str(illust_id or ""),
            title=str(title or ""),
            author=str(author or ""),
            quality=str(quality or ""),
            expected_date_key=str(expected_date_key or ""),
        )

    async def spend_coins(self, *, user_id: str, cost: int) -> CoinSpendResult:
        if isinstance(cost, bool) or not isinstance(cost, int) or cost < 0:
            raise ValueError("coin cost must be a non-negative integer")
        user_id = str(user_id or "")
        if not user_id:
            raise ValueError("user_id is required")
        return await self._run_write_with_hold(
            records.spend_coins,
            user_id=user_id,
            cost=int(cost),
        )

    async def add_coins(self, *, user_id: str, amount: int) -> CoinSpendResult:
        """增加用户金币（通用入账或补偿，不修改历史签到记录）。"""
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
            template_version=str(template_version or get_checkin_theme("default").template_version),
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
        return await self._run_write_with_hold(
            features.purchase_theme,
            dated=True,
            user_id=user_id,
            theme_id=theme_id,
            configured_cost=cost,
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
            self._check_import_allowed()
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
            self._check_import_allowed()
            return await run_locked_io(restore)
