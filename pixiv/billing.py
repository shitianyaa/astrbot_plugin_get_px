"""取图金币预检、在途预留与结算会话；不依赖 checkin 或 AstrBot Star。"""

from __future__ import annotations

import asyncio
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Protocol, runtime_checkable

from astrbot.api import logger

from ..async_utils import finish_on_cancel
from .delivery import DeliveryStatus
from .query import QueryError


LOG_PREFIX = "[GetPx]"
_BILLABLE_STATUSES = (
    DeliveryStatus.CONFIRMED,
    DeliveryStatus.ACCEPTED,
    DeliveryStatus.TIMED_OUT,
)


class WalletProfileProtocol(Protocol):
    coins: int


class WalletSpendResultProtocol(Protocol):
    success: bool
    message: str
    profile: WalletProfileProtocol


class WalletHoldResultProtocol(Protocol):
    status: str  # "acquired" | "busy" | "insufficient"
    owner: str
    reserved_count: int
    reserved_coins: int
    balance: int
    available: int
    message: str


class WalletProtocol(Protocol):
    async def find_profile(self, user_id: str) -> WalletProfileProtocol | None: ...

    async def spend_coins(
        self, *, user_id: str, cost: int
    ) -> WalletSpendResultProtocol: ...


@runtime_checkable
class ReservableWallet(Protocol):
    async def acquire_image_hold(
        self, *, user_id: str, unit_cost: int, requested_count: int, allow_partial: bool
    ) -> WalletHoldResultProtocol: ...

    async def settle_image_hold(
        self, *, user_id: str, owner: str, actual_cost: int
    ) -> WalletSpendResultProtocol: ...

    async def release_image_hold(self, *, user_id: str, owner: str) -> bool: ...


@dataclass(frozen=True)
class ImageCharge:
    """请求开始时确定的有效单价、开关和钱包，贯穿并发保护、预检和结算。"""

    unit_cost: int
    wallet: WalletProtocol | None
    enabled: bool = True

    @property
    def charging(self) -> bool:
        return self.enabled and self.unit_cost > 0


@dataclass(frozen=True)
class SettlementOutcome:
    """一次取图结算后的最终状态。"""

    status: str = "not_required"  # "not_required" | "completed" | "failed" | "unknown"
    sent_count: int = 0
    cost: int = 0
    remaining_coins: int | None = None
    low_balance_crossed: bool = False
    message: str = ""


@dataclass
class ChargeSession:
    """单次取图请求的计费会话：标记已提交计费作品，收尾幂等结算并释放预留。"""

    charging: bool
    user_id: str
    unit_cost: int
    effective_count: int
    balance_limited: bool = False
    rejection_message: str = ""
    rejection_reason: str = ""
    _wallet: WalletProtocol | None = None
    _owner: str = ""
    _fallback_users: set[str] | None = None
    _billable_keys: set[str] = field(default_factory=set)
    _finish_task: asyncio.Task[SettlementOutcome] | None = field(default=None, init=False)

    @property
    def allowed(self) -> bool:
        return not self.rejection_message

    def mark_delivery(self, status: DeliveryStatus, page_keys: Iterable[str]) -> None:
        if self._finish_task is not None or status not in _BILLABLE_STATUSES:
            return
        for key in page_keys:
            clean = str(key or "")
            if clean:
                self._billable_keys.add(clean)

    async def finish(self) -> SettlementOutcome:
        """所有调用者等待同一次结算，取消不截断扣款或释放。"""
        if not self.charging or self._wallet is None:
            return SettlementOutcome()
        if self._finish_task is None:
            self._finish_task = asyncio.create_task(self._settle(self._wallet))
        return await finish_on_cancel(self._finish_task)

    async def _settle(self, wallet: WalletProtocol) -> SettlementOutcome:
        count = len(self._billable_keys)
        cost = self.unit_cost * count
        try:
            if not count:
                return SettlementOutcome()
            if self._owner and isinstance(wallet, ReservableWallet):
                result = await wallet.settle_image_hold(
                    user_id=self.user_id, owner=self._owner, actual_cost=cost
                )
                # Store 已在扣款事务退出后释放，异常路径再按令牌兜底。
                self._owner = ""
            elif self._fallback_users is not None:
                result = await wallet.spend_coins(user_id=self.user_id, cost=cost)
            else:
                raise RuntimeError("收费会话缺少预留令牌")
            if not result.success:
                return SettlementOutcome(
                    status="failed", sent_count=count, cost=cost,
                    message=result.message or "扣费未完成",
                )
            remaining = int(result.profile.coins)
            return SettlementOutcome(
                status="completed",
                sent_count=count,
                cost=cost,
                remaining_coins=remaining,
                low_balance_crossed=remaining < 3 * self.unit_cost <= remaining + cost,
            )
        except Exception as exc:
            logger.warning(
                f"{LOG_PREFIX} 取图金币结算异常，扣费状态待核对: "
                f"sent_count={count} cost={cost} error_type={type(exc).__name__}"
            )
            return SettlementOutcome(
                status="unknown", sent_count=count, cost=cost,
                message="金币结算状态暂时无法确认",
            )
        finally:
            if self._owner and isinstance(wallet, ReservableWallet):
                try:
                    await wallet.release_image_hold(user_id=self.user_id, owner=self._owner)
                except Exception as exc:
                    logger.warning(
                        f"{LOG_PREFIX} 释放取图金币预留失败: error_type={type(exc).__name__}"
                    )
            if self._fallback_users is not None:
                self._fallback_users.discard(self.user_id)


class CoinBillingService:
    """统一管理取图金币预检、单活保护与预留会话。"""

    def __init__(self) -> None:
        self._fallback_active_users: set[str] = set()

    def has_active_user(
        self, user_id: str, wallet: WalletProtocol | None = None
    ) -> bool:
        clean = str(user_id or "")
        if not clean:
            return False
        if clean in self._fallback_active_users:
            return True
        if wallet is not None:
            checker = getattr(wallet, "has_active_image_hold", None)
            if callable(checker):
                return bool(checker(clean))
        return False

    async def begin_image_charge(
        self,
        charge: ImageCharge,
        *,
        user_id: str,
        requested_count: int,
        allow_partial: bool,
    ) -> ChargeSession:
        user_id = str(user_id or "")
        if not charge.charging:
            return ChargeSession(False, user_id, 0, requested_count)

        def reject(message: str, reason: str) -> ChargeSession:
            return ChargeSession(
                True,
                user_id,
                charge.unit_cost,
                0,
                rejection_message=message,
                rejection_reason=reason,
            )

        wallet = charge.wallet
        if not user_id.strip() or wallet is None or requested_count < 1:
            return reject("发图计费服务暂不可用，本次未执行。", "billing_unavailable")

        try:
            if isinstance(wallet, ReservableWallet):
                async def discard(hold: WalletHoldResultProtocol) -> None:
                    if hold.owner:
                        await wallet.release_image_hold(user_id=user_id, owner=hold.owner)

                hold = await finish_on_cancel(
                    wallet.acquire_image_hold(
                        user_id=user_id,
                        unit_cost=charge.unit_cost,
                        requested_count=requested_count,
                        allow_partial=allow_partial,
                    ),
                    discard=discard,
                )
                if hold.status == "busy":
                    raise QueryError("busy", hold.message)
                if hold.status != "acquired":
                    return reject(
                        hold.message or "无法预留取图金币，本次未执行。",
                        hold.status or "hold_rejected",
                    )
                if not hold.owner or not 0 < hold.reserved_count <= requested_count:
                    await discard(hold)
                    return reject("取图预留结果无效，本次未执行。", "invalid_hold")
                return ChargeSession(
                    True, user_id, charge.unit_cost, hold.reserved_count,
                    balance_limited=hold.reserved_count < requested_count,
                    _wallet=wallet, _owner=hold.owner,
                )

            # 仅兼容独立装配时只实现查档和扣款的轻量钱包。残缺的预留协议不能降级。
            if any(hasattr(wallet, name) for name in (
                "acquire_image_hold", "settle_image_hold", "release_image_hold"
            )) or not callable(getattr(wallet, "spend_coins", None)):
                return reject("发图计费服务暂不可用，本次未执行。", "billing_unavailable")
            if user_id in self._fallback_active_users:
                raise QueryError("busy", "当前已有一笔收费取图正在执行，请稍后另发消息再试。")
            self._fallback_active_users.add(user_id)
            accepted = False
            try:
                profile = await wallet.find_profile(user_id)
                balance = profile.coins if profile else 0
                effective = min(requested_count, balance // charge.unit_cost)
                if not allow_partial and effective < requested_count:
                    needed = charge.unit_cost * requested_count
                    return reject(
                        f"金币不足，需要 {needed}，当前只有 {balance}。",
                        "insufficient",
                    )
                if effective <= 0:
                    return reject("现在的金币不够取图，签到后再来吧。", "insufficient")
                accepted = True
                return ChargeSession(
                    True, user_id, charge.unit_cost, effective,
                    balance_limited=effective < requested_count,
                    _wallet=wallet, _fallback_users=self._fallback_active_users,
                )
            finally:
                if not accepted:
                    self._fallback_active_users.discard(user_id)
        except QueryError:
            raise
        except Exception as exc:
            logger.warning(
                f"{LOG_PREFIX} 取图余额预检失败，请求已拒绝: error_type={type(exc).__name__}"
            )
            return reject("暂时无法确认可用余额，这次先不取图。", "balance_read_failed")
