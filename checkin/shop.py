from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
from pathlib import Path

from astrbot.api import logger
from astrbot.api.all import Image, Plain
from astrbot.api.event import AstrMessageEvent

from .application import checkin_enabled_for_event
from .card import CardBackground, _file_to_data_url
from .models import BOOST_PRODUCTS
from .rules import boost_status_text
from .store import CheckinStore
from .themes import (
    CHECKIN_THEMES,
    DEFAULT_CHECKIN_THEME_ID,
    get_checkin_theme,
    resolve_checkin_theme,
)

try:
    from ..pixiv.delivery import DeliveryNotSubmitted, DeliveryStatus, send_once
    from ..pixiv.downloader import cleanup
except ImportError:  # Direct imports used by the test suite.
    from pixiv.delivery import DeliveryNotSubmitted, DeliveryStatus, send_once
    from pixiv.downloader import cleanup


LOG_PREFIX = "[GetPx]"
PLUGIN_ROOT = Path(__file__).resolve().parents[1]


@dataclass(frozen=True)
class CheckinShopItem:
    """A displayable shop entry with a stable identifier."""

    item_id: str
    category: str
    command: str
    name: str
    price: int

    @property
    def price_label(self) -> str:
        return "免费" if self.price <= 0 else f"{self.price} 金币"

    def render_line(self) -> str:
        detail = f"{self.name}，" if self.name else ""
        return f"{self.command} - {detail}{self.price_label}"


def build_checkin_shop_items(
    refresh_cost: int,
    theme_cost: int = 1500,
    quota_item: CheckinShopItem | None = None,
) -> tuple[CheckinShopItem, ...]:
    """Build the current catalog; add future products in this one registry."""
    items = [
        CheckinShopItem(
            item_id=f"boost:{days}",
            category="boost",
            command=f"签到商店 加持 {days}",
            name=f"{days} 天",
            price=cost,
        )
        for days, cost in BOOST_PRODUCTS.items()
    ]
    items.append(
        CheckinShopItem(
            item_id="background:refresh",
            category="background",
            command="刷新背景",
            name="",
            price=max(0, int(refresh_cost)),
        )
    )
    items.extend(
        CheckinShopItem(
            item_id=f"theme:{theme.theme_id}",
            category="theme",
            command=f"签到主题 购买 {theme.code}",
            name=theme.name,
            price=(
                0
                if theme.theme_id == DEFAULT_CHECKIN_THEME_ID
                else max(0, int(theme_cost))
            ),
        )
        for theme in CHECKIN_THEMES.values()
        if theme.enabled
    )
    if quota_item is not None:
        items.append(quota_item)
    return tuple(items)


class CheckinShopMixin:
    """Shop catalog, purchases, theme selection and paid background refresh."""

    async def _handle_buy_checkin_boost(self, event: AstrMessageEvent, days: str):
        enabled, reason = await checkin_enabled_for_event(self, event)
        if not enabled:
            yield event.plain_result(reason)
            return
        if self.checkin_store is None:
            yield event.plain_result("签到数据尚未初始化，请稍后再试")
            return
        if not days or not days.isdigit():
            yield event.plain_result(
                "用法: 签到商店 加持 <1|3|7>\n"
                "示例: 签到商店 加持 3"
            )
            return
        user_id = str(event.get_sender_id() or "")
        if not user_id:
            yield event.plain_result("无法识别用户 ID，暂时不能购买加持")
            return
        try:
            purchase = await self.checkin_store.purchase_boost(
                user_id=user_id,
                days=int(days),
            )
        except Exception as exc:
            logger.warning(
                f"{LOG_PREFIX} 购买签到加持失败: "
                f"error_type={type(exc).__name__}"
            )
            yield event.plain_result("购买失败，请稍后再试")
            return
        lines = [purchase.message, f"当前金币: {purchase.profile.coins}"]
        if purchase.success:
            lines.append(
                f"好感度加持: {boost_status_text(purchase.profile, CheckinStore.today_key())}"
            )
        yield event.plain_result("\n".join(lines))

    def _omnidraw_quota_item(self) -> CheckinShopItem | None:
        bridge = getattr(self, "_omnidraw_bridge", None)
        if bridge is None:
            return None
        if not bridge.snapshot().available:
            return None
        unit_price = self._cfg_int("checkin_omnidraw_quota_cost", 75, 0, 300)
        return CheckinShopItem(
            item_id="omnidraw:quota",
            category="omnidraw",
            command="签到商店 生图 [张数]",
            name="生图额度（每张）",
            price=unit_price,
        )

    async def _handle_buy_checkin_quota(
        self, event: AstrMessageEvent, count: str = "", *, _flow_locked: bool = False
    ):
        enabled, reason = await checkin_enabled_for_event(self, event)
        if not enabled:
            yield event.plain_result(reason)
            return
        if self.checkin_store is None:
            yield event.plain_result("签到数据尚未初始化，请稍后再试")
            return
        if not count:
            amount = self._cfg_int("checkin_omnidraw_quota_default", 1, 1, 50)
        elif count.isdigit() and 1 <= int(count) <= 50:
            amount = int(count)
        else:
            yield event.plain_result(
                "用法: 签到商店 生图 [张数]\n示例: 签到商店 生图 5\n张数范围 1-50"
            )
            return
        bridge = getattr(self, "_omnidraw_bridge", None)
        if bridge is None:
            yield event.plain_result("未检测到万象画卷插件，无法购买生图额度")
            return
        user_id = str(event.get_sender_id() or "")
        if not user_id:
            yield event.plain_result("无法识别用户 ID，暂时不能购买生图额度")
            return
        if not _flow_locked:
            lock = self._checkin_flow_lock(user_id)
            async with lock:
                outputs = [
                    item
                    async for item in self._handle_buy_checkin_quota(
                        event, count, _flow_locked=True
                    )
                ]
            for output in outputs:
                yield output
            return
        status = bridge.snapshot(user_id, str(event.get_group_id() or ""))
        if not status.available:
            yield event.plain_result("万象画卷未启用每日生图限制，暂时无法购买生图额度")
            return
        if status.blocked:
            yield event.plain_result("你已被万象画卷加入黑名单，无法购买生图额度")
            return
        if not status.usable:
            yield event.plain_result("你不在万象画卷可使用人员白名单内，无法购买生图额度")
            return
        if status.unlimited:
            yield event.plain_result("你已是万象画卷不限额用户，无需购买生图额度")
            return
        daily_max = self._cfg_int("checkin_omnidraw_quota_daily_max", 10, 0, 30)
        today = self.checkin_store.today_key()
        if daily_max > 0:
            purchased = await self.checkin_store.get_omnidraw_quota_purchased(
                user_id=user_id, date_key=today
            )
            if purchased + amount > daily_max:
                yield event.plain_result(
                    f"今日生图额度购买上限 {daily_max} 张，"
                    f"你已购买 {purchased} 张，剩余 {daily_max - purchased} 张可购。"
                )
                return
        unit_price = self._cfg_int("checkin_omnidraw_quota_cost", 75, 0, 300)
        cost = unit_price * amount
        spend = await self.checkin_store.spend_coins(user_id=user_id, cost=cost)
        if not spend.success:
            yield event.plain_result(spend.message)
            return
        granted = await bridge.grant(
            user_id, amount, display_name=str(event.get_sender_name() or "")
        )
        if not granted.granted:
            if cost > 0:
                try:
                    refund = await self.checkin_store.add_coins(
                        user_id=user_id, amount=cost
                    )
                    logger.warning(
                        f"{LOG_PREFIX} 生图额度发放失败，金币已退回: "
                        f"user_id={user_id} cost={cost} reason={granted.message or 'unknown'}"
                    )
                    yield event.plain_result(
                        f"生图额度发放失败（{granted.message or '未知原因'}），"
                        f"{refund.cost} 金币已退回，当前金币 {refund.profile.coins}。"
                    )
                except Exception as exc:
                    logger.error(
                        f"{LOG_PREFIX} 生图额度发放失败且退款异常: "
                        f"user_id={user_id} cost={cost} "
                        f"error_type={type(exc).__name__} reason={exc}"
                    )
                    yield event.plain_result(
                        f"生图额度发放失败（{granted.message or '未知原因'}），"
                        f"金币退款异常，请联系管理员核对（需退 {cost} 金币）。"
                    )
            else:
                logger.warning(
                    f"{LOG_PREFIX} 生图额度发放失败: "
                    f"user_id={user_id} cost={cost} reason={granted.message or 'unknown'}"
                )
                yield event.plain_result(
                    f"生图额度发放失败（{granted.message or '未知原因'}）。"
                )
            return
        await self.checkin_store.add_omnidraw_quota_purchase(
            user_id=user_id, date_key=today, amount=amount
        )
        yield event.plain_result(
            f"{granted.message}\n"
            f"当前金币: {spend.profile.coins}\n"
            f"今日剩余生图额度: {granted.remaining} 张（当日有效）"
        )

    def _build_checkin_shop(self) -> str:
        refresh_cost = self._cfg_int("checkin_background_refresh_cost", 100, 0, 300)
        theme_cost = self._cfg_int("checkin_theme_cost", 1500, 0, 5000)
        lines = [
            "签到商店",
            "金币可购买好感度加持、更新当天背景和解锁签到主题。",
        ]
        lines.extend(
            item.render_line()
            for item in build_checkin_shop_items(
                refresh_cost, theme_cost, self._omnidraw_quota_item()
            )
        )
        lines.append(
            "使用“签到主题 查看 <编号>”预览，"
            "“签到主题 列表”查看购买状态"
        )
        lines.append("已购买主题可使用“签到主题 切换 <编号>”切换")
        return "\n".join(lines)

    async def _handle_checkin_themes(self, event: AstrMessageEvent) -> str:
        enabled, reason = await checkin_enabled_for_event(self, event)
        if not enabled:
            return reason
        if self.checkin_store is None:
            return "签到数据尚未初始化，请稍后再试"
        user_id = str(event.get_sender_id() or "")
        preference = await self.checkin_store.get_user_preference(user_id)
        owned = set(await self.checkin_store.list_owned_theme_ids(user_id))
        current = get_checkin_theme(preference.current_theme_id)
        lines = [f"签到主题（当前：{current.name}）"]
        for theme in CHECKIN_THEMES.values():
            if not theme.enabled:
                continue
            if theme.theme_id == current.theme_id:
                state = "当前"
            elif theme.theme_id in owned:
                state = "已购"
            else:
                state = "未购"
            lines.append(f"[{state}] {theme.code} · {theme.name} - {theme.description}")
        lines.append(
            "使用“签到主题 查看 <编号>”预览，"
            "“签到主题 购买 <编号>”购买"
        )
        lines.append("已购买主题可使用“签到主题 切换 <编号>”切换")
        return "\n".join(lines)

    async def _handle_checkin_theme_preview(self, event: AstrMessageEvent, value: str):
        enabled, reason = await checkin_enabled_for_event(self, event)
        if not enabled:
            return event.plain_result(reason)
        theme = resolve_checkin_theme(value)
        if theme is None:
            return event.plain_result(
                "用法：签到主题 查看 <编号>\n"
                "示例：签到主题 查看 1"
            )
        preview_path = theme.preview_path(PLUGIN_ROOT)
        if not preview_path.is_file():
            logger.error(
                f"{LOG_PREFIX} 签到主题预览图不存在: "
                f"theme_id={theme.theme_id} file={preview_path.name}"
            )
            return event.plain_result("主题预览图缺失，请联系管理员重新安装插件")
        return event.chain_result(
            [
                Plain(f"主题预览：{theme.code} · {theme.name}\n{theme.description}"),
                Image.fromFileSystem(str(preview_path)),
            ]
        )

    async def _handle_buy_checkin_theme(
        self, event: AstrMessageEvent, value: str
    ) -> str:
        enabled, reason = await checkin_enabled_for_event(self, event)
        if not enabled:
            return reason
        if self.checkin_store is None:
            return "签到数据尚未初始化，请稍后再试"
        theme = resolve_checkin_theme(value)
        if theme is None:
            return "未知主题。使用“签到主题 列表”查看主题编号。"
        if theme.theme_id == DEFAULT_CHECKIN_THEME_ID:
            return await self._handle_select_checkin_theme(event, theme.theme_id)
        user_id = str(event.get_sender_id() or "")
        theme_cost = self._cfg_int("checkin_theme_cost", 1500, 0, 5000)
        try:
            purchase = await self.checkin_store.purchase_theme(
                user_id=user_id,
                theme_id=theme.theme_id,
                cost=theme_cost,
            )
        except Exception as exc:
            logger.warning(
                f"{LOG_PREFIX} 购买签到主题失败: "
                f"error_type={type(exc).__name__}"
            )
            return "购买主题失败，请稍后再试"
        return "\n".join(
            [
                purchase.message,
                f"主题: {theme.name}",
                f"当前金币: {purchase.profile.coins}",
                "今天已经签到时，可重新发送“签到”查看新主题。",
            ]
        )

    async def _handle_select_checkin_theme(
        self, event: AstrMessageEvent, value: str
    ) -> str:
        enabled, reason = await checkin_enabled_for_event(self, event)
        if not enabled:
            return reason
        if self.checkin_store is None:
            return "签到数据尚未初始化，请稍后再试"
        theme = resolve_checkin_theme(value)
        if theme is None:
            return "未知主题。使用“签到主题 列表”查看主题编号。"
        user_id = str(event.get_sender_id() or "")
        try:
            await self.checkin_store.select_theme(
                user_id=user_id,
                theme_id=theme.theme_id,
            )
        except ValueError as exc:
            return str(exc)
        return (
            f"已切换签到主题：{theme.name}\n"
            "今天已经签到时，可重新发送“签到”查看新主题。"
        )

    async def _handle_refresh_checkin_background(
        self,
        event: AstrMessageEvent,
        *,
        _flow_locked: bool = False,
    ):
        enabled, reason = await checkin_enabled_for_event(self, event)
        if not enabled:
            yield event.plain_result(reason)
            return
        if self.checkin_store is None:
            yield event.plain_result("签到数据尚未初始化，请稍后再试")
            return
        if self._cfg_str("checkin_background_mode", "pixiv_daily") != "pixiv_daily":
            yield event.plain_result("只有在线每日背景模式支持付费更新背景")
            return
        user_id = str(event.get_sender_id() or "")
        if not user_id:
            yield event.plain_result("无法识别用户 ID")
            return
        if not _flow_locked:
            lock = self._checkin_flow_lock(user_id)
            async with lock:
                outputs = [
                    item
                    async for item in self._handle_refresh_checkin_background(
                        event, _flow_locked=True
                    )
                ]
            for output in outputs:
                yield output
            return

        record = await self.checkin_store.get_today_record(user_id)
        if record is None:
            yield event.plain_result("请先完成今天的签到，再更新背景")
            return
        cost = self._cfg_int("checkin_background_refresh_cost", 100, 0, 300)
        profile = await self.checkin_store.get_profile(user_id)
        if profile.coins < cost:
            yield event.plain_result(
                f"金币不足，需要 {cost}，当前只有 {profile.coins}。"
            )
            return

        background: CardBackground | None = None
        claim_held = False
        cache = getattr(self, "checkin_cache", None)
        card_path: Path | None = None
        refresh_tier = self._configured_checkin_render_tier()
        try:
            policy = await self._content_safety_policy(event)
            safety_identity = policy.cache_identity()
            background = await self._prepare_checkin_background(
                event,
                record,
                refresh_preview=True,
                render_tier=refresh_tier,
                policy=policy,
            )
            claim_held = bool(
                background is not None
                and background.mode == "pixiv_daily"
                and background.illust_id
            )
            if (
                not claim_held
                or background is None
                or background.illust_id == record.background_illust_id
            ):
                yield event.plain_result("暂时没有找到新的合适背景，本次不扣金币")
                return
            data_url = await asyncio.to_thread(_file_to_data_url, background.image_path)
            if not data_url:
                logger.warning(
                    f"{LOG_PREFIX} 更新签到背景被拒绝: reason=background_encoding_failed"
                )
                yield event.plain_result("新背景无法处理，本次不扣金币，请稍后重试")
                return
            background = replace(background, data_url=data_url)
            purchase = await self.checkin_store.purchase_background_refresh(
                user_id=user_id,
                cost=cost,
                mode=background.mode,
                source=background.source,
                illust_id=background.illust_id,
                title=background.title,
                author=background.author,
                quality=background.quality,
            )
            if not purchase.success or purchase.record is None:
                yield event.plain_result(purchase.message)
                return

            record = purchase.record
            profile = purchase.profile
            record = await self._refresh_checkin_hitokoto(event, record)
            bot_name = self._cfg_str("checkin_bot_name", "neko") or "neko"
            user_title = await self._get_checkin_user_title(user_id)
            card_path, actual_tier = await self._render_checkin_card_with_fallback(
                event,
                profile=profile,
                record=record,
                background=background,
                bot_name=bot_name,
                user_title=user_title,
                preferred_tier=refresh_tier,
                cache=cache,
                policy=policy,
                safety_identity=safety_identity,
            )
            record = await self._persist_checkin_render_tier(record, actual_tier)
            content = [Plain(purchase.message), Image.fromFileSystem(str(card_path))]
            if background.pixiv_caption:
                content.append(Plain(background.pixiv_caption))
            delivery_meta: dict = {}
            try:
                delivery_status = await send_once(
                    event,
                    content,
                    context="feature=checkin_refresh",
                    plugin=self,
                    delivery_meta=delivery_meta,
                )
            except DeliveryNotSubmitted:
                raise
            except asyncio.CancelledError:
                claim_held = False
                if cache is None:
                    self.downloader.defer_cleanup(str(card_path))
                    card_path = None
                raise
            if delivery_status is DeliveryStatus.FAILED:
                raise RuntimeError("刷新签到卡尚未提交")
            recent = getattr(self, "recent_artworks", None)
            if recent is not None and delivery_meta.get("message_id"):
                recent.record_excluded_message(
                    str(getattr(event, "unified_msg_origin", "") or ""),
                    delivery_meta["message_id"],
                )
            claim_held = False
            if delivery_status in (DeliveryStatus.ACCEPTED, DeliveryStatus.TIMED_OUT, DeliveryStatus.UNKNOWN) and cache is None:
                self.downloader.defer_cleanup(str(card_path))
                card_path = None
            if delivery_status is DeliveryStatus.UNKNOWN:
                logger.warning(f"{LOG_PREFIX} 刷新签到卡送达未知，保留背景与卡片: delivery_status=unknown retry=no")
                return
            try:
                await self._record_checkin_background(event, background)
            except Exception as exc:
                logger.warning(
                    f"{LOG_PREFIX} 记录签到背景使用状态失败: "
                    f"error_type={type(exc).__name__}"
                )
            return
        except Exception as exc:
            logger.warning(
                f"{LOG_PREFIX} 更新签到背景失败: "
                f"error_type={type(exc).__name__}"
            )
            yield event.plain_result(
                "更新背景失败；若金币已经扣除，重新发送“签到”可查看已保存的新背景"
            )
        finally:
            if claim_held:
                await self._release_checkin_background_claim(event, background)
            if cache is None and card_path is not None:
                cleanup(str(card_path))
            if (
                background is not None
                and background.image_path
                and background.mode == "pixiv_daily"
            ):
                cleanup(background.image_path)
