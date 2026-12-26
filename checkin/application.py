from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
from pathlib import Path
import uuid
import weakref

from astrbot.api import logger
from astrbot.api.all import Image, Plain
from astrbot.api.event import AstrMessageEvent

from ..async_utils import run_locked_io
from ..pixiv.delivery import DeliveryNotSubmitted, DeliveryStatus, send_once
from ..pixiv.downloader import cleanup
from .background import (
    CHECKIN_BACKGROUND_REFRESH_COST_MAX,
    background_blocked,
    checkin_background_from_record,
    read_safety_policy,
    record_checkin_render_tier,
    resolve_dep,
)
from .card import (
    BackgroundEncodingError,
    CardRenderInputs,
    CheckinRenderer,
    inline_online_background,
)
from .content import CheckinContent, resolve_checkin_content
from .greeting import DEFAULT_CHECKIN_GREETING_PROMPT
from .models import (
    ACHIEVEMENTS,
    BOOST_PRODUCTS,
    CHECKIN_THEMES,
    CardBackground,
    CheckinProfile,
    CheckinRecord,
    CheckinResult,
    DEFAULT_CHECKIN_THEME_ID,
    get_checkin_render_tier,
    get_checkin_theme,
)
from .rules import (
    affection_level,
    birthday_matches,
    boost_status_text,
    parse_qq_birthday,
)
from .store import CheckinStore


LOG_PREFIX = "[GetPx]"


@dataclass(frozen=True)
class QQBirthdayLookup:
    value: tuple[int, int] | None
    definitive: bool


@dataclass(frozen=True)
class _CheckinOptionsSnapshot:
    enabled: bool
    bot_name: str
    greeting_mode: str
    hitokoto_timeout: float
    hitokoto_categories: tuple[str, ...] | str
    ai_greeting_provider_id: str
    ai_greeting_prompt: str
    ai_greeting_timeout: float
    background_refresh_cost: int
    theme_cost: int
    rewards: object


def read_reward_settings(host):
    """Read check-in reward settings via public reader or legacy helper."""
    reader = getattr(host, "reward_settings", None)
    if callable(reader):
        return reader()
    return host._checkin_reward_settings()


def read_checkin_options(host):
    """Read check-in flow/greeting/shop options snapshot, supporting minimal test doubles."""
    reader = getattr(host, "checkin_options", None)
    if callable(reader):
        return reader()
    mode = host._cfg_str("checkin_greeting_mode", "hitokoto").lower()
    greeting_mode = mode if mode in ("local", "hitokoto", "ai") else "hitokoto"
    raw_categories = host._cfg_get("checkin_hitokoto_categories", ("全部",))
    if isinstance(raw_categories, (list, tuple, set)):
        categories: tuple[str, ...] | str = tuple(
            str(item) for item in raw_categories
        )
    elif isinstance(raw_categories, str):
        categories = raw_categories
    else:
        categories = ("全部",)
    return _CheckinOptionsSnapshot(
        enabled=host._cfg_bool("checkin_enabled", False),
        bot_name=host._cfg_str("checkin_bot_name", "neko") or "neko",
        greeting_mode=greeting_mode,
        hitokoto_timeout=host._cfg_float("checkin_hitokoto_timeout", 5.0, 1.0, 15.0),
        hitokoto_categories=categories,
        ai_greeting_provider_id=host._cfg_str(
            "checkin_ai_greeting_provider_id", ""
        ),
        ai_greeting_prompt=host._cfg_str(
            "checkin_ai_greeting_prompt", DEFAULT_CHECKIN_GREETING_PROMPT
        ),
        ai_greeting_timeout=host._cfg_float(
            "checkin_ai_greeting_timeout", 8.0, 1.0, 30.0
        ),
        background_refresh_cost=host._cfg_int(
            "checkin_background_refresh_cost",
            100,
            0,
            CHECKIN_BACKGROUND_REFRESH_COST_MAX,
        ),
        theme_cost=host._cfg_int("checkin_theme_cost", 1500, 0, 5000),
        rewards=read_reward_settings(host),
    )


async def checkin_enabled_for_event(plugin, event: AstrMessageEvent) -> tuple[bool, str]:
    """统一判断当前会话是否开启签到；兼容只提供部分能力的测试替身。"""
    for attr in ("checkin_enabled_for", "_is_checkin_enabled_for_event"):
        checker = getattr(plugin, attr, None)
        if callable(checker):
            return await checker(event)
    if not plugin._cfg_bool("checkin_enabled", False):
        return False, "签到功能已关闭"
    umo = str(getattr(event, "unified_msg_origin", "") or "").strip()
    safety = resolve_dep(plugin, "safety_service")
    if umo and safety is not None and hasattr(safety, "is_checkin_enabled"):
        try:
            if not await safety.is_checkin_enabled(umo):
                return False, "当前会话未开启签到功能"
        except ValueError:
            pass
    return True, ""


def exclude_checkin_message(plugin, event: AstrMessageEvent, delivery_meta: dict) -> None:
    """排除签到卡引用，辅助记录失败不能改变已提交的送达结果。"""
    recent = resolve_dep(plugin, "recent_artworks")
    message_id = delivery_meta.get("message_id")
    if recent is None or not message_id:
        return
    try:
        recent.record_excluded_message(
            str(getattr(event, "unified_msg_origin", "") or ""), message_id
        )
    except Exception as exc:
        logger.warning(f"{LOG_PREFIX} 签到消息排除记录失败: error_type={type(exc).__name__}")


async def cache_online_background(
    cache, record: CheckinRecord, safety_identity: dict, background: CardBackground | None
) -> None:
    """只发布本次新下载的背景。缓存故障不能改变已提交的送达或扣费结果。"""
    if cache is None or not background or not background.image_path or not background.data_url:
        return
    try:
        await run_locked_io(cache.store_background, record, safety_identity, background)
    except Exception as exc:
        logger.warning(
            f"{LOG_PREFIX} 签到背景缓存写入失败: error_type={type(exc).__name__}"
        )


def event_username(event: AstrMessageEvent, default: str) -> str:
    try:
        value = event.get_sender_name()
    except Exception:
        value = None
    if value:
        return str(value)

    message_obj = getattr(event, "message_obj", None)
    sender = getattr(message_obj, "sender", None)
    for attr in ("nickname", "name", "user_name"):
        value = getattr(sender, attr, None)
        if value:
            return str(value)
    return default


def event_group_context(event: AstrMessageEvent) -> tuple[str, str, str]:
    try:
        group_id = str(event.get_group_id() or "").strip()
    except Exception:
        group_id = ""
    if not group_id:
        return "", "", ""
    message_obj = getattr(event, "message_obj", None)
    group_name = ""
    for source in (message_obj, getattr(message_obj, "raw_message", None)):
        if isinstance(source, dict):
            value = source.get("group_name") or source.get("groupName")
        else:
            value = getattr(source, "group_name", None)
        if value:
            group_name = str(value).strip()
            break
    try:
        platform = str(event.get_platform_name() or "").strip()
    except Exception:
        platform = ""
    return group_id, group_name or group_id, platform


def checkin_profile_from_record(record: CheckinRecord) -> CheckinProfile:
    return CheckinProfile(
        user_id=record.user_id,
        coins=record.total_coins_after,
        affection=record.total_affection_after,
        total_days=record.total_days_after,
        streak_days=record.streak_days_after,
        last_checkin_date=record.date_key,
        boost_start_date="",
        boost_until_date="",
        repeat_penalty_date="",
        repeat_penalty_total=0.0,
        created_at=record.created_at,
        updated_at=record.updated_at,
    )


async def fetch_qq_birthday(
    event: AstrMessageEvent, user_id: str
) -> QQBirthdayLookup:
    try:
        if event.get_platform_name() != "aiocqhttp":
            logger.info(
                f"{LOG_PREFIX} QQ 生日读取跳过: platform={event.get_platform_name()}"
            )
            return QQBirthdayLookup(None, False)
        bot = getattr(event, "bot", None)
        if bot is None or not hasattr(bot, "call_action"):
            logger.warning(
                f"{LOG_PREFIX} QQ 生日读取失败: 当前事件不支持 call_action"
            )
            return QQBirthdayLookup(None, False)
        payload = await asyncio.wait_for(
            bot.call_action(
                action="get_stranger_info",
                user_id=int(user_id),
                no_cache=True,
            ),
            timeout=3.0,
        )
        parsed = parse_qq_birthday(payload)
        if parsed is None:
            logger.info(f"{LOG_PREFIX} QQ 生日未读取: 用户未公开生日")
        else:
            logger.info(f"{LOG_PREFIX} QQ 生日读取成功")
        return QQBirthdayLookup(parsed, True)
    except asyncio.TimeoutError:
        logger.debug(f"{LOG_PREFIX} QQ 生日读取跳过: reason=timeout")
        return QQBirthdayLookup(None, False)
    except (TypeError, ValueError) as exc:
        logger.warning(
            f"{LOG_PREFIX} QQ 生日资料解析失败: "
            f"error_type={type(exc).__name__}"
        )
        return QQBirthdayLookup(None, False)
    except Exception as exc:
        logger.warning(
            f"{LOG_PREFIX} QQ 生日读取异常: "
            f"error_type={type(exc).__name__}"
        )
        return QQBirthdayLookup(None, False)


def format_checkin_plain_text(result: CheckinResult) -> str:
    record = result.record
    if record is None:
        return "签到成功"
    level = affection_level(record.total_affection_after)
    heading = (
        f"{record.username} 今日签到记录"
        if result.duplicate
        else f"{record.username} 签到成功"
    )
    return "\n".join(
        [
            heading,
            f"日期: {record.date_key}",
            f"今日奖励: 金币 +{record.coins_reward}，好感度 +{record.affection_reward:.2f}",
            f"累计签到: {record.total_days_after} 天，连续签到: {record.streak_days_after} 天",
            f"签到时金币: {record.total_coins_after}，好感度: {record.total_affection_after:.2f}（{level['name']}）",
            record.greeting or record.note,
        ]
    )


@dataclass(frozen=True)
class CheckinOutcome:
    """命令只转发未提交的文本，工具直接读取业务和送达状态。"""

    status: str
    message: str
    delivery_status: DeliveryStatus | None = None
    profile: CheckinProfile | None = None

    @classmethod
    def submitted(cls, status: DeliveryStatus, profile: CheckinProfile) -> CheckinOutcome:
        if status in (DeliveryStatus.UNKNOWN, DeliveryStatus.TIMED_OUT):
            return cls(
                "delivery_unknown",
                "签到记录已保存，但签到卡送达结果未确认，请勿重复调用。",
                status,
                profile,
            )
        message = (
            "已完成每日签到流程并发送签到卡。"
            if status is DeliveryStatus.CONFIRMED
            else "已完成每日签到流程，签到卡已提交发送。"
        )
        return cls("ok", message, status, profile)


@dataclass
class _CheckinCard:
    """一次渲染持有的资源，提交后保留背景及占用。"""

    record: CheckinRecord
    profile: CheckinProfile
    bot_name: str
    user_title: str
    preferred_tier: str
    safety_identity: dict
    inputs: CardRenderInputs
    background: CardBackground | None = None
    path: Path | None = None
    actual_tier: str = ""
    claim_held: bool = False
    claim_owner: str = ""
    background_persisted: bool = False
    cache_hit: bool = False
    stage: str = "background_selection"


class CheckinService:
    """Orchestrate daily check-in settlement, content snapshot, and card delivery."""

    def __init__(self, host, *, renderer: CheckinRenderer | None = None):
        self.host = host
        if renderer is not None:
            self.renderer = renderer
        else:
            wired = resolve_dep(host, "checkin_renderer")
            self.renderer = wired if wired is not None else CheckinRenderer(host)
        self._flow_locks: weakref.WeakValueDictionary[str, asyncio.Lock] = (
            weakref.WeakValueDictionary()
        )

    def flow_lock(self, user_id: str) -> asyncio.Lock:
        getter = getattr(self.host, "_checkin_flow_lock", None)
        if callable(getter):
            return getter(user_id)
        key = str(user_id or "")
        lock = self._flow_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._flow_locks[key] = lock
        return lock

    async def run_checkin(self, event: AstrMessageEvent) -> CheckinOutcome:
        user_id = str(event.get_sender_id() or "")
        async with self.flow_lock(user_id):
            enabled, reason = await checkin_enabled_for_event(self.host, event)
            if not enabled:
                return CheckinOutcome("disabled", reason)
            if resolve_dep(self.host, "checkin_store") is None:
                return CheckinOutcome("error", "签到数据尚未初始化，请稍后再试")
            if not user_id:
                return CheckinOutcome("error", "无法识别用户 ID，暂时不能签到")
            return await self.run_checkin_locked(event, user_id)

    async def run_checkin_locked(
        self, event: AstrMessageEvent, user_id: str
    ) -> CheckinOutcome:
        bot_name = read_checkin_options(self.host).bot_name or "neko"
        try:
            result = await self.settle_checkin(event, user_id, bot_name)
        except Exception as exc:
            logger.error(
                f"{LOG_PREFIX} 签到写入失败: stage=checkin "
                f"error_type={type(exc).__name__}"
            )
            return CheckinOutcome("error", "签到失败，请稍后再试")

        def notice() -> CheckinOutcome:
            return CheckinOutcome(
                "completed_with_notice",
                format_checkin_plain_text(result),
                profile=result.profile,
            )

        if result.record is None:
            return notice()
        card = None
        stage = "local_content"
        try:
            record = await self.prepare_record_content(
                event, result.record, allow_ai=not result.duplicate
            )
            result = replace(result, record=record)
            cache = resolve_dep(self.host, "checkin_cache")
            if cache is None:
                logger.warning(f"{LOG_PREFIX} 签到卡回退纯文字: reason=cache_unavailable")
                return notice()

            stage = "background_selection"
            policy = await read_safety_policy(self.host, event)
            card = _CheckinCard(
                record=record,
                profile=checkin_profile_from_record(record),
                bot_name=bot_name,
                user_title=await self.get_user_title(user_id),
                preferred_tier=(
                    record_checkin_render_tier(record)
                    if result.duplicate
                    else self.renderer.configured_render_tier()
                ),
                safety_identity=policy.cache_identity(),
                inputs=self.renderer.card_inputs(event),
            )
            await self.prepare_daily_card(event, card, result.duplicate, cache, policy)
            if card.path:
                status = await self.deliver_daily_card(event, card, cache)
                return CheckinOutcome.submitted(status, result.profile)
        except Exception as exc:
            logger.warning(
                f"{LOG_PREFIX} 签到卡回退纯文字: stage={card.stage if card else stage} "
                f"preferred_tier={card.preferred_tier if card else 'none'} "
                f"error_type={type(exc).__name__}"
            )
        finally:
            if card:
                await self.cleanup_daily_card(event, card)
        return notice()

    async def settle_checkin(
        self, event: AstrMessageEvent, user_id: str, bot_name: str
    ) -> CheckinResult:
        store = resolve_dep(self.host, "checkin_store")
        username = event_username(event, user_id)
        group_id, group_name, platform = event_group_context(event)
        theme = get_checkin_theme("default")
        get_preference = getattr(store, "get_user_preference", None)
        if callable(get_preference):
            preference = await get_preference(user_id)
            theme = get_checkin_theme(
                getattr(preference, "current_theme_id", "default")
            )
        return await store.checkin(
            user_id=user_id,
            username=username,
            bot_name=bot_name,
            theme_id=theme.theme_id,
            template_version=theme.template_version,
            group_id=group_id,
            group_name=group_name,
            platform=platform,
            reward_settings=read_reward_settings(self.host),
        )

    async def select_daily_background(
        self, event: AstrMessageEvent, card: _CheckinCard, policy
    ) -> None:
        claim_owner = uuid.uuid4().hex
        selected = await self.renderer.prepare_background(
            event,
            card.record,
            render_tier=card.preferred_tier,
            policy=policy,
            owner=claim_owner,
        )
        if card.background is not None and (
            selected is None or selected.mode != "pixiv_daily"
        ):
            return
        card.background = selected
        held = bool(
            selected
            and selected.mode == "pixiv_daily"
            and selected.illust_id
            and resolve_dep(self.host, "image_index") is not None
        )
        card.claim_held = held
        card.claim_owner = claim_owner if held else ""

    async def prepare_daily_card(
        self, event: AstrMessageEvent, card: _CheckinCard, duplicate: bool, cache, policy
    ) -> None:
        record = card.record
        if duplicate:
            card.background = checkin_background_from_record(record)
            if record.background_mode == "pixiv_daily":
                variant = await asyncio.to_thread(
                    cache.get_background, record, card.safety_identity
                )
                if variant is not None:
                    card.background = variant
        else:
            await self.select_daily_background(event, card, policy)

        card.stage = "cache_lookup"
        options = dict(
            cache=cache,
            profile=card.profile,
            record=record,
            bot_name=card.bot_name,
            user_title=card.user_title,
            preferred_tier=card.preferred_tier,
            policy=policy,
            safety_identity=card.safety_identity,
            inputs=card.inputs,
        )
        if not card.background or not background_blocked(card.background.illust_id, policy):
            card.path, card.actual_tier = await self.renderer.get_cached_card(
                event, background=card.background, **options
            )
        card.cache_hit = card.path is not None
        if not card.cache_hit and duplicate:
            card.stage = "background_restore"
            card.background = await self.renderer.restore_background(
                event, record, policy=policy, saved=card.background
            )
            if (
                card.background.mode != "pixiv_daily"
                and record.background_mode == "pixiv_daily"
            ):
                # 仅在线背景恢复失败时重选，保留原始记录用于定位跨群变体。
                card.stage = "background_reselect"
                logger.info(
                    f"{LOG_PREFIX} 签到背景恢复失败，重新选择在线背景: "
                    f"illust_id={record.background_illust_id} "
                    f"restored_mode={card.background.mode}"
                )
                await self.select_daily_background(event, card, policy)

        if not card.cache_hit:
            card.stage = "card_render"
            try:
                if (
                    card.background
                    and card.background.mode == "pixiv_daily"
                    and not card.background.data_url
                ):
                    card.background = await inline_online_background(card.background)
                card.path, card.actual_tier = await self.renderer.render_card_with_fallback(
                    event, background=card.background, **options
                )
            except BackgroundEncodingError:
                logger.warning(
                    f"{LOG_PREFIX} 签到背景无法编码，撤销作品并使用占位图: "
                    f"reason=background_encoding_failed"
                )
                if card.claim_held:
                    await self.renderer.release_background_claim(
                        event, card.background, owner=card.claim_owner
                    )
                    card.claim_held = False
                    card.claim_owner = ""
                if card.background and card.background.mode == "pixiv_daily":
                    cleanup(card.background.image_path)
                card.background = CardBackground(mode="fallback", source="fallback")
                card.path, card.actual_tier = await self.renderer.render_card_with_fallback(
                    event, background=card.background, **options
                )

        if duplicate:
            return
        store = resolve_dep(self.host, "checkin_store")
        background = card.background
        if background is not None:
            card.stage = "background_persist"
            await store.update_record_background(
                user_id=record.user_id,
                date_key=record.date_key,
                mode=background.mode,
                source=background.source,
                illust_id=background.illust_id,
                title=background.title,
                author=background.author,
                quality=background.quality,
            )
            card.background_persisted = True
            record = replace(
                record,
                background_mode=background.mode,
                background_source=background.source,
                background_illust_id=background.illust_id,
                background_title=background.title,
                background_author=background.author,
                background_quality=background.quality,
            )
        card.stage = "render_tier_persist"
        card.record = await self.persist_render_tier(record, card.actual_tier)

    async def deliver_daily_card(
        self, event: AstrMessageEvent, card: _CheckinCard, cache
    ) -> DeliveryStatus:
        background = card.background
        content = [Image.fromFileSystem(str(card.path))]
        if background and background.pixiv_caption:
            content.append(Plain(background.pixiv_caption))
        card.stage = "card_send"
        submission_cancelled = None
        delivery_meta: dict = {}
        try:
            delivery_status = await send_once(
                event,
                content,
                context="feature=checkin",
                plugin=self.host,
                delivery_meta=delivery_meta,
            )
        except DeliveryNotSubmitted:
            raise
        except asyncio.CancelledError as exc:
            # 写入背景图与摘要后再传播取消，保留已提交的重选结果。
            submission_cancelled = exc
            delivery_status = DeliveryStatus.UNKNOWN
        if delivery_status is DeliveryStatus.FAILED:
            raise RuntimeError("签到卡尚未提交")
        # 提交后即使辅助记录写入失败，也不撤销背景或补发文本。
        card.claim_held = False
        exclude_checkin_message(self.host, event, delivery_meta)
        await cache_online_background(cache, card.record, card.safety_identity, background)
        if delivery_status is DeliveryStatus.UNKNOWN:
            logger.warning(f"{LOG_PREFIX} 签到卡送达未知，保留背景与缓存: delivery_status=unknown retry=no")
            if submission_cancelled is not None:
                raise submission_cancelled
            return delivery_status
        try:
            card.stage = "usage_record"
            await self.renderer.record_background(
                event, background, owner=card.claim_owner
            )
        except asyncio.CancelledError:
            logger.warning(
                f"{LOG_PREFIX} 签到背景使用记录被取消，保留已发送图片占用"
            )
            raise
        except Exception as exc:
            logger.warning(
                f"{LOG_PREFIX} 签到背景使用记录失败，保留已发送图片占用: "
                f"error_type={type(exc).__name__}"
            )
        logger.info(
            f"{LOG_PREFIX} 签到卡发送完成: tier={card.actual_tier} "
            f"cache_hit={'yes' if card.cache_hit else 'no'} "
            f"delivery_status={delivery_status.value} "
            f"background_mode={getattr(background, 'mode', 'none')}"
        )
        return delivery_status

    async def cleanup_daily_card(self, event, card: _CheckinCard) -> None:
        background = card.background
        store = resolve_dep(self.host, "checkin_store")
        try:
            if not card.claim_held:
                return
            if card.background_persisted:
                try:
                    await store.update_record_background(
                        user_id=card.record.user_id,
                        date_key=card.record.date_key,
                        mode="fallback",
                        source="fallback",
                        illust_id="",
                        title="",
                        author="",
                        quality="",
                    )
                    logger.debug(f"{LOG_PREFIX} 未发送签到背景持久化已撤销")
                except asyncio.CancelledError:
                    logger.warning(
                        f"{LOG_PREFIX} 未发送签到背景撤销被取消，保留去重占用"
                    )
                    raise
                except Exception as exc:
                    logger.warning(
                        f"{LOG_PREFIX} 未发送签到背景撤销失败，保留去重占用: "
                        f"error_type={type(exc).__name__}"
                    )
                    return
            if card.path is not None:
                try:
                    Path(card.path).unlink(missing_ok=True)
                except OSError as exc:
                    logger.warning(
                        f"{LOG_PREFIX} 未发送签到卡缓存清理失败: "
                        f"error_type={type(exc).__name__}"
                    )
            await self.renderer.release_background_claim(
                event, background, owner=card.claim_owner
            )
            card.claim_held = False
            card.claim_owner = ""
        finally:
            if background and background.image_path and background.mode == "pixiv_daily":
                cleanup(background.image_path)

    async def prepare_record_content(
        self,
        event: AstrMessageEvent,
        record: CheckinRecord,
        *,
        allow_ai: bool,
    ) -> CheckinRecord:
        if record.greeting:
            return record
        store = resolve_dep(self.host, "checkin_store")
        content, _title = await self.compose_content(
            event,
            record,
            checkin_profile_from_record(record),
            mutate_features=True,
        )
        local_record = await store.update_record_content(
            user_id=record.user_id,
            date_key=record.date_key,
            event_key=content.event_key,
            event_label=content.event_label,
            greeting=content.greeting,
            greeting_source="local",
            secondary_note=content.secondary_note,
            template_version=record.template_version or get_checkin_theme(record.theme_id).template_version,
        )
        if not allow_ai:
            return local_record
        greeting, source, greeting_attribution = await self.generate_greeting(
            event, content
        )
        if source not in ("ai", "hitokoto"):
            return local_record
        try:
            return await store.update_record_content(
                user_id=record.user_id,
                date_key=record.date_key,
                event_key=content.event_key,
                event_label=content.event_label,
                greeting=greeting,
                greeting_source=source,
                greeting_attribution=greeting_attribution,
                secondary_note=content.secondary_note,
                template_version=local_record.template_version,
            )
        except Exception as exc:
            logger.warning(
                f"{LOG_PREFIX} 远程签到问候升级失败，继续使用本地问候: "
                f"source={source} stage=persist_upgrade "
                f"error_type={type(exc).__name__}"
            )
            return local_record

    async def compose_content(
        self,
        event: AstrMessageEvent,
        record: CheckinRecord,
        profile: CheckinProfile,
        *,
        mutate_features: bool,
    ) -> tuple[CheckinContent, str]:
        store = resolve_dep(self.host, "checkin_store")
        preference = None
        unlocked_ids: tuple[str, ...] = ()
        if (
            store is not None
            and mutate_features
            and all(
                hasattr(store, name)
                for name in ("get_user_preference", "unlock_achievements")
            )
        ):
            preference = await self.ensure_birthday(event, record.user_id)
            unlocked_ids = await store.unlock_achievements(profile)
            preference = await store.get_user_preference(record.user_id)
        elif store is not None and hasattr(store, "find_user_preference"):
            preference = await store.find_user_preference(record.user_id)

        title = (
            str(ACHIEVEMENTS[preference.selected_title_id]["title"])
            if preference is not None and preference.selected_title_id in ACHIEVEMENTS
            else ""
        )
        birthday_label = ""
        if (
            preference is not None
            and preference.birthday_label
            and birthday_matches(
                record.date_key, preference.birthday_month, preference.birthday_day
            )
        ):
            birthday_label = "生日"

        global_events = (
            await store.events_for_date(record.date_key)
            if store is not None and hasattr(store, "events_for_date")
            else ()
        )
        calendar = resolve_dep(self.host, "holiday_calendar")
        content = resolve_checkin_content(
            record,
            profile,
            birthday_label=birthday_label,
            custom_event_label=global_events[0].name if global_events else "",
            online_holiday=(
                calendar.lookup(record.date_key) if calendar is not None else None
            ),
            secondary_event_labels=tuple(item.name for item in global_events[1:]),
            current_title=title,
            unlocked_achievements=tuple(
                str(ACHIEVEMENTS[item]["title"]) for item in unlocked_ids
            ),
        )
        return content, title

    async def generate_greeting(
        self, event: AstrMessageEvent, content: CheckinContent
    ) -> tuple[str, str, str]:
        opts = read_checkin_options(self.host)
        if opts.greeting_mode == "local":
            return content.greeting, "local", ""
        greeting_gen = resolve_dep(self.host, "checkin_greeting")
        if opts.greeting_mode == "hitokoto":
            return await greeting_gen.generate_hitokoto(
                content.context,
                timeout=opts.hitokoto_timeout,
                categories=opts.hitokoto_categories,
            )
        greeting, source = await greeting_gen.generate(
            event,
            content.context,
            enabled=True,
            provider_id=opts.ai_greeting_provider_id,
            prompt=opts.ai_greeting_prompt,
            timeout=opts.ai_greeting_timeout,
        )
        return greeting, source, ""

    async def refresh_hitokoto(
        self, event: AstrMessageEvent, record: CheckinRecord
    ) -> CheckinRecord:
        """Refresh only the Hitokoto greeting, keeping the current greeting on failure."""
        opts = read_checkin_options(self.host)
        if opts.greeting_mode != "hitokoto":
            return record
        store = resolve_dep(self.host, "checkin_store")
        refresh = getattr(store, "refresh_record_greeting", None)
        if not callable(refresh):
            return record
        greeting_gen = resolve_dep(self.host, "checkin_greeting")
        try:
            content, _title = await self.compose_content(
                event,
                record,
                checkin_profile_from_record(record),
                mutate_features=False,
            )
            (
                greeting,
                source,
                attribution,
            ) = await greeting_gen.generate_hitokoto(
                content.context,
                timeout=opts.hitokoto_timeout,
                categories=opts.hitokoto_categories,
            )
            if source != "hitokoto" or not greeting:
                return record
            return await refresh(
                user_id=record.user_id,
                date_key=record.date_key,
                greeting=greeting,
                greeting_source="hitokoto",
                greeting_attribution=attribution,
            )
        except Exception as exc:
            logger.warning(
                f"{LOG_PREFIX} 刷新签到一言失败，保留原问候: "
                f"error_type={type(exc).__name__}"
            )
            return record

    def greeting_mode(self) -> str:
        return read_checkin_options(self.host).greeting_mode

    async def ensure_birthday(self, event: AstrMessageEvent, user_id: str):
        store = resolve_dep(self.host, "checkin_store")
        preference = await store.get_user_preference(user_id)
        if preference.birthday_source == "manual" or preference.qq_birthday_checked:
            return preference
        lookup = await fetch_qq_birthday(event, user_id)
        if lookup.definitive:
            await store.mark_qq_birthday_checked(user_id)
        if lookup.value is not None:
            return await store.set_qq_birthday_if_not_manual(
                user_id=user_id, month=lookup.value[0], day=lookup.value[1]
            )
        return await store.get_user_preference(user_id)

    async def get_user_title(self, user_id: str) -> str:
        store = resolve_dep(self.host, "checkin_store")
        if store is None or not hasattr(store, "get_user_preference"):
            return ""
        preference = await store.get_user_preference(user_id)
        if preference.selected_title_id not in ACHIEVEMENTS:
            return ""
        return str(ACHIEVEMENTS[preference.selected_title_id]["title"])

    async def persist_render_tier(
        self,
        record: CheckinRecord,
        render_tier: str,
    ) -> CheckinRecord:
        normalized = get_checkin_render_tier(render_tier).name
        if record_checkin_render_tier(record) == normalized:
            return record
        store = resolve_dep(self.host, "checkin_store")
        updater = getattr(store, "update_record_render_tier", None)
        if callable(updater):
            return await updater(
                user_id=record.user_id,
                date_key=record.date_key,
                render_tier=normalized,
            )
        return replace(record, render_tier=normalized)


# ── 只读状态、排行与商店查询 ──────────────────────────────────────────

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
    return tuple(items)

def checkin_summary(profile: CheckinProfile | None, today: str) -> dict:
    """从已有档案快照生成工具摘要，无需再次读取数据库。"""
    return {
        "signed_today": profile is not None and profile.last_checkin_date == today,
        "total_days": profile.total_days if profile else 0,
        "streak_days": profile.streak_days if profile else 0,
        "coins": profile.coins if profile else 0,
        "relationship_level": affection_level(profile.affection if profile else 0.0)["name"],
    }

class CheckinQueryService:
    """Read-only structured queries for check-in status, ranking and shop catalog."""

    def __init__(self, host):
        self.host = host

    async def query_error(self, event: AstrMessageEvent) -> dict | None:
        enabled, reason = await checkin_enabled_for_event(self.host, event)
        if not enabled:
            return {"status": "disabled", "enabled": False, "message": reason}
        if resolve_dep(self.host, "checkin_store") is None:
            return {
                "status": "unavailable",
                "enabled": True,
                "message": "签到数据尚未初始化，请稍后再试",
            }
        return None

    async def get_status_payload(self, event: AstrMessageEvent) -> dict:
        """只读返回当前用户签到状态结构化数据；不自动建档。"""
        error = await self.query_error(event)
        if error:
            return error
        user_id = str(event.get_sender_id() or "")
        if not user_id:
            return {
                "status": "invalid_request",
                "enabled": True,
                "message": "无法识别用户 ID",
            }
        store = resolve_dep(self.host, "checkin_store")
        today = CheckinStore.today_key()
        profile = await store.find_profile(user_id)
        preference = None
        unlocked = ()
        if profile is not None:
            preference = await store.find_user_preference(user_id)
            unlocked = await store.list_achievements(user_id)
        theme = get_checkin_theme(
            preference.current_theme_id if preference else DEFAULT_CHECKIN_THEME_ID
        )
        selected_title = (
            str(ACHIEVEMENTS[preference.selected_title_id]["title"])
            if preference and preference.selected_title_id in ACHIEVEMENTS
            else ""
        )
        return {
            "status": "ok",
            "enabled": True,
            "profile_exists": profile is not None,
            **checkin_summary(profile, today),
            "affection": round(float(profile.affection), 2) if profile else 0.0,
            "current_theme": theme.name,
            "current_title": selected_title,
            "achievements_unlocked": len(unlocked),
            "achievements_total": len(ACHIEVEMENTS),
            "birthday": preference.birthday_label if preference else "",
            "boost_status": boost_status_text(profile, today) if profile else "未开启",
        }

    async def get_ranking_payload(
        self,
        event: AstrMessageEvent,
        *,
        ranking_type: str = "today",
        limit: int = 10,
    ) -> dict:
        """只读返回当前群的签到排行结构化数据。"""
        error = await self.query_error(event)
        if error:
            return error
        group_id, group_name, _platform = event_group_context(event)
        if not group_id:
            return {
                "status": "group_only",
                "enabled": True,
                "message": "签到排行只能在群聊中查看",
            }
        if ranking_type not in ("today", "month", "streak", "total"):
            return {
                "status": "invalid_request",
                "enabled": True,
                "message": "排行类型仅支持 today、month、streak、total",
            }
        store = resolve_dep(self.host, "checkin_store")
        safe_limit = max(1, min(int(limit), 20))
        result = await store.get_group_ranking(
            group_id=group_id,
            ranking_type=ranking_type,
            limit=safe_limit,
        )
        sender_id = str(event.get_sender_id() or "")
        own = next(
            (item for item in result["all_entries"] if item["user_id"] == sender_id),
            None,
        )
        entries = []
        for entry in result["entries"]:
            value = (
                str(entry["value"])[11:19]
                if ranking_type == "today"
                else entry["value"]
            )
            entries.append(
                {
                    "rank": int(entry["rank"]),
                    "username": str(entry["username"]),
                    "value": value,
                }
            )
        return {
            "status": "ok",
            "enabled": True,
            "group_name": group_name,
            "ranking_type": ranking_type,
            "entries": entries,
            "self_rank": int(own["rank"]) if own is not None else None,
        }

    def shop_catalog(self) -> tuple[int, int, tuple[CheckinShopItem, ...]]:
        opts = read_checkin_options(self.host)
        refresh_cost = opts.background_refresh_cost
        theme_cost = opts.theme_cost
        return refresh_cost, theme_cost, build_checkin_shop_items(refresh_cost, theme_cost)

    async def get_shop_catalog_payload(self, event: AstrMessageEvent) -> dict:
        """只读返回签到商店目录及主题拥有状态。"""
        error = await self.query_error(event)
        if error:
            return error
        store = resolve_dep(self.host, "checkin_store")
        user_id = str(event.get_sender_id() or "")
        refresh_cost, theme_cost, catalog = self.shop_catalog()
        items = [
            {
                "item_id": item.item_id,
                "category": item.category,
                "name": item.name or item.command,
                "command": item.command,
                "price": item.price,
            }
            for item in catalog
        ]
        owned: set[str] = set()
        current_theme_id = DEFAULT_CHECKIN_THEME_ID
        if user_id:
            preference = await store.find_user_preference(user_id)
            if preference:
                current_theme_id = get_checkin_theme(preference.current_theme_id).theme_id
            owned = set(await store.list_owned_theme_ids(user_id))
        themes = [
            {
                "code": theme.code,
                "theme_id": theme.theme_id,
                "name": theme.name,
                "description": theme.description,
                "price": 0 if theme.theme_id == DEFAULT_CHECKIN_THEME_ID else theme_cost,
                "owned": theme.theme_id == DEFAULT_CHECKIN_THEME_ID
                or theme.theme_id in owned,
                "current": theme.theme_id == current_theme_id,
            }
            for theme in CHECKIN_THEMES.values()
            if theme.enabled
        ]
        return {
            "status": "ok",
            "enabled": True,
            "refresh_background_cost": refresh_cost,
            "theme_cost": theme_cost,
            "items": items,
            "themes": themes,
            "guidance": "仅展示商店目录与价格；如需购买、切换主题或刷新背景，请引导用户发送对应指令。",
        }
