from __future__ import annotations

import asyncio
from pathlib import Path
import uuid

from astrbot.api import logger
from astrbot.api.all import Image, Plain
from astrbot.api.event import AstrMessageEvent

from ..async_utils import finish_on_cancel
from ..pixiv.delivery import DeliveryNotSubmitted, DeliveryStatus, send_once
from ..pixiv.downloader import cleanup
from .application import (
    CheckinQueryService,
    CheckinService,
    build_checkin_shop_items as build_checkin_shop_items,  # 保留原目录构建入口
    cache_online_background,
    checkin_enabled_for_event,
    exclude_checkin_message,
    read_checkin_options,
)
from .background import read_safety_policy, resolve_dep
from .card import BackgroundEncodingError, CheckinRenderer, inline_online_background
from .models import (
    CardBackground,
    DEFAULT_CHECKIN_THEME_ID,
    normalize_checkin_render_tier,
    resolve_checkin_theme,
)
from .records import insufficient_coins_message
from .rules import boost_status_text
from .store import CheckinStore


LOG_PREFIX = "[GetPx]"
PLUGIN_ROOT = Path(__file__).resolve().parents[1]


class CheckinShopService:
    """Shop catalog display, boost/theme purchases, and paid background refresh."""

    def __init__(
        self,
        host,
        *,
        query_service: CheckinQueryService | None = None,
        checkin_service: CheckinService | None = None,
        renderer: CheckinRenderer | None = None,
    ):
        self.host = host
        if checkin_service is not None:
            self.checkin_service = checkin_service
        else:
            wired = resolve_dep(host, "checkin_service")
            self.checkin_service = (
                wired if wired is not None else CheckinService(host, renderer=renderer)
            )
        if renderer is not None:
            self.renderer = renderer
        else:
            self.renderer = self.checkin_service.renderer
        if query_service is not None:
            self.query_service = query_service
        else:
            wired = resolve_dep(host, "checkin_queries")
            self.query_service = wired if wired is not None else CheckinQueryService(host)

    async def buy_boost(self, event: AstrMessageEvent, days: str) -> str:
        enabled, reason = await checkin_enabled_for_event(self.host, event)
        if not enabled:
            return reason
        store = resolve_dep(self.host, "checkin_store")
        if store is None:
            return "签到数据尚未初始化，请稍后再试"
        if not days or not days.isdigit():
            return (
                "用法: 签到商店 加持 <1|3|7>\n"
                "示例: 签到商店 加持 3"
            )
        user_id = str(event.get_sender_id() or "")
        if not user_id:
            return "无法识别用户 ID，暂时不能购买加持"
        try:
            purchase = await store.purchase_boost(
                user_id=user_id,
                days=int(days),
            )
        except Exception as exc:
            logger.warning(
                f"{LOG_PREFIX} 购买签到加持失败: "
                f"error_type={type(exc).__name__}"
            )
            return "购买失败，请稍后再试"
        lines = [purchase.message, f"当前金币: {purchase.profile.coins}"]
        if purchase.success:
            lines.append(
                f"好感度加持: {boost_status_text(purchase.profile, CheckinStore.today_key())}"
            )
        return "\n".join(lines)

    def build_shop_text(self) -> str:
        _, _, catalog = self.query_service.shop_catalog()
        lines = [
            "签到商店",
            "金币可购买好感度加持、更新当天背景和解锁签到主题。",
        ]
        lines.extend(item.render_line() for item in catalog)
        lines.append(
            "使用“签到主题 查看 <编号>”预览，"
            "“签到主题 列表”查看购买状态"
        )
        lines.append("已购买主题可使用“签到主题 切换 <编号>”切换")
        return "\n".join(lines)

    async def handle_themes(self, event: AstrMessageEvent) -> str:
        catalog = await self.query_service.get_shop_catalog_payload(event)
        if catalog["status"] != "ok":
            return catalog["message"]
        themes = catalog["themes"]
        current = next(theme["name"] for theme in themes if theme["current"])
        lines = [f"签到主题（当前：{current}）"]
        for theme in themes:
            state = "当前" if theme["current"] else "已购" if theme["owned"] else "未购"
            lines.append(
                f"[{state}] {theme['code']} · {theme['name']} - {theme['description']}"
            )
        lines.append(
            "使用“签到主题 查看 <编号>”预览，"
            "“签到主题 购买 <编号>”购买"
        )
        lines.append("已购买主题可使用“签到主题 切换 <编号>”切换")
        return "\n".join(lines)

    async def handle_theme_preview(self, event: AstrMessageEvent, value: str):
        enabled, reason = await checkin_enabled_for_event(self.host, event)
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

    async def handle_buy_theme(self, event: AstrMessageEvent, value: str) -> str:
        enabled, reason = await checkin_enabled_for_event(self.host, event)
        if not enabled:
            return reason
        store = resolve_dep(self.host, "checkin_store")
        if store is None:
            return "签到数据尚未初始化，请稍后再试"
        theme = resolve_checkin_theme(value)
        if theme is None:
            return "未知主题。使用“签到主题 列表”查看主题编号。"
        if theme.theme_id == DEFAULT_CHECKIN_THEME_ID:
            return await self.handle_select_theme(event, theme.theme_id)
        user_id = str(event.get_sender_id() or "")
        theme_cost = read_checkin_options(self.host).theme_cost
        try:
            purchase = await store.purchase_theme(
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

    async def handle_select_theme(self, event: AstrMessageEvent, value: str) -> str:
        enabled, reason = await checkin_enabled_for_event(self.host, event)
        if not enabled:
            return reason
        store = resolve_dep(self.host, "checkin_store")
        if store is None:
            return "签到数据尚未初始化，请稍后再试"
        theme = resolve_checkin_theme(value)
        if theme is None:
            return "未知主题。使用“签到主题 列表”查看主题编号。"
        user_id = str(event.get_sender_id() or "")
        try:
            await store.select_theme(
                user_id=user_id,
                theme_id=theme.theme_id,
            )
        except ValueError as exc:
            return str(exc)
        return (
            f"已切换签到主题：{theme.name}\n"
            "今天已经签到时，可重新发送“签到”查看新主题。"
        )

    async def refresh_background(self, event: AstrMessageEvent) -> str | None:
        user_id = str(event.get_sender_id() or "")
        async with self.checkin_service.flow_lock(user_id):
            return await self.run_refresh_background_locked(event, user_id)

    async def run_refresh_background_locked(
        self, event: AstrMessageEvent, user_id: str
    ) -> str | None:
        enabled, reason = await checkin_enabled_for_event(self.host, event)
        if not enabled:
            return reason
        store = resolve_dep(self.host, "checkin_store")
        if store is None:
            return "签到数据尚未初始化，请稍后再试"
        render_opts = self.renderer.render_options()
        if render_opts.background_mode != "pixiv_daily":
            return "只有在线每日背景模式支持付费更新背景"
        if not user_id:
            return "无法识别用户 ID"
        record = await store.get_today_record(user_id)
        if record is None:
            return "请先完成今天的签到，再更新背景"
        opts = read_checkin_options(self.host)
        cost = render_opts.background_refresh_cost
        if cost > 0:
            try:
                coins, held = await store.get_balance_snapshot(user_id)
            except Exception as exc:
                logger.warning(
                    f"{LOG_PREFIX} 刷新背景余额读取失败: error_type={type(exc).__name__}"
                )
                return "暂时无法确认可用余额，本次不刷新背景。"
            if coins - held < cost:
                return insufficient_coins_message(coins, cost, held)

        background: CardBackground | None = None
        claim_held = False
        claim_owner = uuid.uuid4().hex
        cache = resolve_dep(self.host, "checkin_cache")
        downloader = resolve_dep(self.host, "downloader")
        card_path: Path | None = None
        refresh_tier = normalize_checkin_render_tier(render_opts.quality_tier)
        inputs = self.renderer.card_inputs(event, render_opts)
        try:
            policy = await read_safety_policy(self.host, event)
            safety_identity = policy.cache_identity()
            background = await self.renderer.prepare_background(
                event,
                record,
                refresh_preview=True,
                render_tier=refresh_tier,
                policy=policy,
                owner=claim_owner,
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
                return "暂时没有找到新的合适背景，本次不扣金币"
            try:
                background = await inline_online_background(background)
            except BackgroundEncodingError:
                logger.warning(
                    f"{LOG_PREFIX} 更新签到背景被拒绝: reason=background_encoding_failed"
                )
                return "新背景无法处理，本次不扣金币，请稍后重试"
            try:
                purchase = await store.purchase_background_refresh(
                    user_id=user_id,
                    cost=cost,
                    mode=background.mode,
                    source=background.source,
                    illust_id=background.illust_id,
                    title=background.title,
                    author=background.author,
                    quality=background.quality,
                    expected_date_key=record.date_key,
                )
            except asyncio.CancelledError:
                # SQLite 工作线程可能已提交。只认已落库的新作品，不重试扣费或发送。
                await finish_on_cancel(
                    self.cache_cancelled_refresh(
                        store, cache, record, safety_identity, background
                    )
                )
                raise
            if not purchase.success or purchase.record is None:
                return purchase.message

            record = purchase.record
            await cache_online_background(cache, record, safety_identity, background)
            profile = purchase.profile
            record = await self.checkin_service.refresh_hitokoto(event, record)
            bot_name = opts.bot_name or "neko"
            user_title = await self.checkin_service.get_user_title(user_id)
            card_path, actual_tier = await self.renderer.render_card_with_fallback(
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
                inputs=inputs,
            )
            record = await self.checkin_service.persist_render_tier(record, actual_tier)
            content = [Plain(purchase.message), Image.fromFileSystem(str(card_path))]
            if background.pixiv_caption:
                content.append(Plain(background.pixiv_caption))
            delivery_meta: dict = {}
            try:
                delivery_status = await send_once(
                    event,
                    content,
                    context="feature=checkin_refresh",
                    plugin=self.host,
                    delivery_meta=delivery_meta,
                )
            except DeliveryNotSubmitted:
                raise
            except asyncio.CancelledError:
                claim_held = False
                if cache is None:
                    downloader.defer_cleanup(str(card_path))
                    card_path = None
                raise
            if delivery_status is DeliveryStatus.FAILED:
                raise RuntimeError("刷新签到卡尚未提交")
            claim_held = False
            exclude_checkin_message(self.host, event, delivery_meta)
            if (
                delivery_status
                in (
                    DeliveryStatus.ACCEPTED,
                    DeliveryStatus.TIMED_OUT,
                    DeliveryStatus.UNKNOWN,
                )
                and cache is None
            ):
                downloader.defer_cleanup(str(card_path))
                card_path = None
            if delivery_status is DeliveryStatus.UNKNOWN:
                logger.warning(
                    f"{LOG_PREFIX} 刷新签到卡送达未知，保留背景与卡片: "
                    "delivery_status=unknown retry=no"
                )
                return None
            try:
                await self.renderer.record_background(
                    event, background, owner=claim_owner
                )
            except Exception as exc:
                logger.warning(
                    f"{LOG_PREFIX} 记录签到背景使用状态失败: "
                    f"error_type={type(exc).__name__}"
                )
            return None
        except Exception as exc:
            logger.warning(
                f"{LOG_PREFIX} 更新签到背景失败: "
                f"error_type={type(exc).__name__}"
            )
            return "更新背景失败；若金币已经扣除，重新发送“签到”可查看已保存的新背景"
        finally:
            if claim_held:
                await self.renderer.release_background_claim(
                    event, background, owner=claim_owner
                )
            if cache is None and card_path is not None:
                cleanup(str(card_path))
            if (
                background is not None
                and background.image_path
                and background.mode == "pixiv_daily"
            ):
                cleanup(background.image_path)

    @staticmethod
    async def cache_cancelled_refresh(store, cache, original, safety_identity, background):
        try:
            saved = await store.get_today_record(original.user_id)
            if (
                saved is not None
                and saved.date_key == original.date_key
                and saved.background_illust_id == background.illust_id
                and saved.background_mode == "pixiv_daily"
            ):
                await cache_online_background(cache, saved, safety_identity, background)
        except Exception as exc:
            logger.warning(
                f"{LOG_PREFIX} 取消刷新后核对背景失败: error_type={type(exc).__name__}"
            )
