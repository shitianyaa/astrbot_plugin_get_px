from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
from pathlib import Path

from astrbot.api import logger
from astrbot.api.all import Image, Plain
from astrbot.api.event import AstrMessageEvent

from .models import ACHIEVEMENTS, CheckinProfile, CheckinRecord, CheckinResult
from .quality import CHECKIN_JPEG_QUALITY, get_checkin_render_tier
from .birthday import birthday_matches, parse_qq_birthday
from .card import BackgroundEncodingError, CardBackground, build_checkin_card_data
from .content import CheckinContent, resolve_checkin_content
from .greeting import DEFAULT_CHECKIN_GREETING_PROMPT
from .themes import get_checkin_theme

from ..pixiv.delivery import DeliveryNotSubmitted, DeliveryStatus, send_once
from ..pixiv.downloader import cleanup


LOG_PREFIX = "[GetPx]"


@dataclass(frozen=True)
class QQBirthdayLookup:
    value: tuple[int, int] | None
    definitive: bool


async def checkin_enabled_for_event(plugin, event: AstrMessageEvent) -> tuple[bool, str]:
    """统一判断当前会话是否开启签到；兼容仅混入单个 mixin 的测试替身。"""
    checker = getattr(plugin, "_is_checkin_enabled_for_event", None)
    if callable(checker):
        return await checker(event)
    if not plugin._cfg_bool("checkin_enabled", False):
        return False, "签到功能已关闭"
    umo = str(getattr(event, "unified_msg_origin", "") or "").strip()
    safety = getattr(plugin, "safety_service", None)
    if umo and safety is not None and hasattr(safety, "is_checkin_enabled"):
        try:
            if not await safety.is_checkin_enabled(umo):
                return False, "当前会话未开启签到功能"
        except ValueError:
            pass
    return True, ""


def exclude_checkin_message(plugin, event: AstrMessageEvent, delivery_meta: dict) -> None:
    """排除签到卡引用，辅助记录失败不能改变已提交的送达结果。"""
    recent = getattr(plugin, "recent_artworks", None)
    message_id = delivery_meta.get("message_id")
    if recent is None or not message_id:
        return
    try:
        recent.record_excluded_message(
            str(getattr(event, "unified_msg_origin", "") or ""), message_id
        )
    except Exception as exc:
        logger.warning(f"{LOG_PREFIX} 签到消息排除记录失败: error_type={type(exc).__name__}")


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
    background: CardBackground | None = None
    path: Path | None = None
    actual_tier: str = ""
    claim_held: bool = False
    background_persisted: bool = False
    cache_hit: bool = False
    stage: str = "background_selection"


class CheckinApplicationMixin:
    """Run the daily check-in flow and persist its content snapshot."""

    @staticmethod
    def _event_username(event: AstrMessageEvent, default: str) -> str:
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

    @staticmethod
    def _event_group_context(event: AstrMessageEvent) -> tuple[str, str, str]:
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

    async def _handle_checkin(
        self, event: AstrMessageEvent, *, silent_when_disabled: bool = False
    ):
        outcome = await self._run_checkin(event)
        if outcome.status == "disabled" and silent_when_disabled:
            return
        if outcome.delivery_status is None:
            yield event.plain_result(outcome.message)

    async def _run_checkin(self, event: AstrMessageEvent) -> CheckinOutcome:
        user_id = str(event.get_sender_id() or "")
        async with self._checkin_flow_lock(user_id):
            enabled, reason = await checkin_enabled_for_event(self, event)
            if not enabled:
                return CheckinOutcome("disabled", reason)
            if self.checkin_store is None:
                return CheckinOutcome("error", "签到数据尚未初始化，请稍后再试")
            if not user_id:
                return CheckinOutcome("error", "无法识别用户 ID，暂时不能签到")
            return await self._run_checkin_locked(event, user_id)

    async def _run_checkin_locked(
        self, event: AstrMessageEvent, user_id: str
    ) -> CheckinOutcome:
        bot_name = self._cfg_str("checkin_bot_name", "neko") or "neko"
        try:
            result = await self._settle_checkin(event, user_id, bot_name)
        except Exception as exc:
            logger.error(
                f"{LOG_PREFIX} 签到写入失败: stage=checkin "
                f"error_type={type(exc).__name__}"
            )
            return CheckinOutcome("error", "签到失败，请稍后再试")

        def notice() -> CheckinOutcome:
            return CheckinOutcome(
                "completed_with_notice",
                self._format_checkin_plain_text(result),
                profile=result.profile,
            )

        if result.record is None:
            return notice()
        card = None
        stage = "local_content"
        try:
            record = await self._prepare_checkin_record_content(
                event, result.record, allow_ai=not result.duplicate
            )
            result = replace(result, record=record)
            cache = getattr(self, "checkin_cache", None)
            if cache is None:
                logger.warning(f"{LOG_PREFIX} 签到卡回退纯文字: reason=cache_unavailable")
                return notice()

            stage = "background_selection"
            policy = await self._content_safety_policy(event)
            card = _CheckinCard(
                record=record,
                profile=self._checkin_profile_from_record(record),
                bot_name=bot_name,
                user_title=await self._get_checkin_user_title(user_id),
                preferred_tier=(
                    self._record_checkin_render_tier(record)
                    if result.duplicate
                    else self._configured_checkin_render_tier()
                ),
                safety_identity=policy.cache_identity(),
            )
            await self._prepare_daily_card(event, card, result.duplicate, cache, policy)
            if card.path:
                status = await self._deliver_daily_card(event, card, cache)
                return CheckinOutcome.submitted(status, result.profile)
        except Exception as exc:
            logger.warning(
                f"{LOG_PREFIX} 签到卡回退纯文字: stage={card.stage if card else stage} "
                f"preferred_tier={card.preferred_tier if card else 'none'} "
                f"error_type={type(exc).__name__}"
            )
        finally:
            if card:
                await self._cleanup_daily_card(event, card)
        return notice()

    async def _settle_checkin(
        self, event: AstrMessageEvent, user_id: str, bot_name: str
    ) -> CheckinResult:
        username = self._event_username(event, user_id)
        group_id, group_name, platform = self._event_group_context(event)
        theme = get_checkin_theme("default")
        get_preference = getattr(self.checkin_store, "get_user_preference", None)
        if callable(get_preference):
            preference = await get_preference(user_id)
            theme = get_checkin_theme(
                getattr(preference, "current_theme_id", "default")
            )
        return await self.checkin_store.checkin(
            user_id=user_id,
            username=username,
            bot_name=bot_name,
            theme_id=theme.theme_id,
            template_version=theme.template_version,
            group_id=group_id,
            group_name=group_name,
            platform=platform,
            reward_settings=self._checkin_reward_settings(),
        )

    def _daily_variant_key(self, event, card: _CheckinCard, tier: str) -> str:
        return self._checkin_card_cache_key(
            event, profile=card.profile, record=card.record,
            background=self._checkin_background_from_record(card.record),
            bot_name=card.bot_name, user_title=card.user_title,
            render_tier=tier, safety_identity=card.safety_identity,
        )

    async def _select_daily_background(self, event, card: _CheckinCard, policy) -> None:
        selected = await self._prepare_checkin_background(
            event, card.record, render_tier=card.preferred_tier, policy=policy
        )
        if card.background is not None and (
            selected is None or selected.mode != "pixiv_daily"
        ):
            return
        card.background = selected
        card.claim_held = bool(
            selected and selected.mode == "pixiv_daily" and selected.illust_id
            and getattr(self, "image_index", None) is not None
        )

    async def _prepare_daily_card(
        self, event: AstrMessageEvent, card: _CheckinCard, duplicate: bool, cache, policy
    ) -> None:
        record = card.record
        if duplicate:
            variant = self._daily_variant_key(event, card, card.preferred_tier)
            card.background = (
                await asyncio.to_thread(cache.get_background, record.date_key, variant)
                or self._checkin_background_from_record(record)
            )
        else:
            await self._select_daily_background(event, card, policy)

        card.stage = "cache_lookup"
        options = dict(
            cache=cache, profile=card.profile, record=record, bot_name=card.bot_name,
            user_title=card.user_title, preferred_tier=card.preferred_tier,
            policy=policy, safety_identity=card.safety_identity,
        )
        card.path, card.actual_tier = await self._get_cached_checkin_card(
            event, background=card.background, **options
        )
        card.cache_hit = card.path is not None
        if not card.cache_hit and duplicate:
            card.stage = "background_restore"
            card.background = await self._restore_checkin_background(
                event, record, policy=policy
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
                await self._select_daily_background(event, card, policy)

        if not card.cache_hit:
            card.stage = "card_render"
            try:
                card.path, card.actual_tier = await self._render_checkin_card_with_fallback(
                    event, background=card.background, **options
                )
            except BackgroundEncodingError:
                logger.warning(
                    f"{LOG_PREFIX} 签到背景无法编码，撤销作品并使用占位图: "
                    f"reason=background_encoding_failed"
                )
                if card.claim_held:
                    await self._release_checkin_background_claim(event, card.background)
                    card.claim_held = False
                if card.background and card.background.mode == "pixiv_daily":
                    cleanup(card.background.image_path)
                card.background = CardBackground(mode="fallback", source="fallback")
                card.path, card.actual_tier = await self._render_checkin_card_with_fallback(
                    event, background=card.background, **options
                )

        if duplicate:
            return
        background = card.background
        if background is not None:
            card.stage = "background_persist"
            await self.checkin_store.update_record_background(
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
        card.record = await self._persist_checkin_render_tier(record, card.actual_tier)

    async def _deliver_daily_card(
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
                plugin=self,
                delivery_meta=delivery_meta,
            )
        except DeliveryNotSubmitted:
            raise
        except asyncio.CancelledError as exc:
            # 保留派生背景摘要后再传播取消，重选卡片也可按原背景复用。
            submission_cancelled = exc
            delivery_status = DeliveryStatus.UNKNOWN
        if delivery_status is DeliveryStatus.FAILED:
            raise RuntimeError("签到卡尚未提交")
        # 提交后即使辅助记录写入失败，也不撤销背景或补发文本。
        card.claim_held = False
        exclude_checkin_message(self, event, delivery_meta)
        if not card.cache_hit:
            try:
                key = self._daily_variant_key(
                    event, card, self._record_checkin_render_tier(card.record)
                )
                await asyncio.to_thread(
                    cache.store_background, card.record.date_key, key, background
                )
            except Exception as exc:
                logger.warning(
                    f"{LOG_PREFIX} 签到背景缓存写入失败: error_type={type(exc).__name__}"
                )
        if delivery_status is DeliveryStatus.UNKNOWN:
            logger.warning(f"{LOG_PREFIX} 签到卡送达未知，保留背景与缓存: delivery_status=unknown retry=no")
            if submission_cancelled is not None:
                raise submission_cancelled
            return delivery_status
        try:
            card.stage = "usage_record"
            await self._record_checkin_background(event, background)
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

    async def _cleanup_daily_card(self, event, card: _CheckinCard) -> None:
        background = card.background
        try:
            if not card.claim_held:
                return
            if card.background_persisted:
                try:
                    await self.checkin_store.update_record_background(
                        user_id=card.record.user_id,
                        date_key=card.record.date_key,
                        mode="fallback",
                        source="fallback",
                        illust_id="",
                        title="",
                        author="",
                        quality="",
                    )
                    logger.debug(
                        f"{LOG_PREFIX} 未发送签到背景持久化已撤销"
                    )
                except asyncio.CancelledError:
                    logger.warning(
                        f"{LOG_PREFIX} 未发送签到背景撤销被取消，"
                        f"保留去重占用"
                    )
                    raise
                except Exception as exc:
                    logger.warning(
                        f"{LOG_PREFIX} 未发送签到背景撤销失败，"
                        f"保留去重占用: "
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
            await self._release_checkin_background_claim(event, background)
        finally:
            if background and background.image_path and background.mode == "pixiv_daily":
                cleanup(background.image_path)

    async def _prepare_checkin_record_content(
        self,
        event: AstrMessageEvent,
        record: CheckinRecord,
        *,
        allow_ai: bool,
    ) -> CheckinRecord:
        if record.greeting:
            return record
        content, _title = await self._compose_checkin_content(
            event,
            record,
            self._checkin_profile_from_record(record),
            mutate_features=True,
        )
        local_record = await self.checkin_store.update_record_content(
            user_id=record.user_id,
            date_key=record.date_key,
            event_key=content.event_key,
            event_label=content.event_label,
            greeting=content.greeting,
            greeting_source="local",
            secondary_note=content.secondary_note,
            template_version=record.template_version or "default:1",
        )
        if not allow_ai:
            return local_record
        greeting, source, greeting_attribution = await self._generate_checkin_greeting(
            event, content
        )
        if source not in ("ai", "hitokoto"):
            return local_record
        try:
            return await self.checkin_store.update_record_content(
                user_id=record.user_id,
                date_key=record.date_key,
                event_key=content.event_key,
                event_label=content.event_label,
                greeting=greeting,
                greeting_source=source,
                greeting_attribution=greeting_attribution,
                secondary_note=content.secondary_note,
                template_version=record.template_version or "default:1",
            )
        except Exception as exc:
            logger.warning(
                f"{LOG_PREFIX} 远程签到问候升级失败，继续使用本地问候: "
                f"source={source} stage=persist_upgrade "
                f"error_type={type(exc).__name__}"
            )
            return local_record

    async def _compose_checkin_content(
        self,
        event: AstrMessageEvent,
        record: CheckinRecord,
        profile: CheckinProfile,
        *,
        mutate_features: bool,
    ) -> tuple[CheckinContent, str]:
        store = self.checkin_store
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
            preference = await self._ensure_checkin_birthday(event, record.user_id)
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
        content = resolve_checkin_content(
            record,
            profile,
            birthday_label=birthday_label,
            custom_event_label=global_events[0].name if global_events else "",
            online_holiday=(
                calendar.lookup(record.date_key)
                if (calendar := getattr(self, "holiday_calendar", None)) is not None
                else None
            ),
            secondary_event_labels=tuple(item.name for item in global_events[1:]),
            current_title=title,
            unlocked_achievements=tuple(
                str(ACHIEVEMENTS[item]["title"]) for item in unlocked_ids
            ),
        )
        return content, title

    async def _generate_checkin_greeting(
        self, event: AstrMessageEvent, content: CheckinContent
    ) -> tuple[str, str, str]:
        greeting_mode = self._checkin_greeting_mode()
        if greeting_mode == "local":
            return content.greeting, "local", ""
        if greeting_mode == "hitokoto":
            return await self.checkin_greeting.generate_hitokoto(
                content.context,
                timeout=self._cfg_float("checkin_hitokoto_timeout", 5.0, 1.0, 15.0),
                categories=self._cfg_get("checkin_hitokoto_categories", ["全部"]),
            )
        greeting, source = await self.checkin_greeting.generate(
            event,
            content.context,
            enabled=True,
            provider_id=self._cfg_str("checkin_ai_greeting_provider_id", ""),
            prompt=self._cfg_str(
                "checkin_ai_greeting_prompt", DEFAULT_CHECKIN_GREETING_PROMPT
            ),
            timeout=self._cfg_float("checkin_ai_greeting_timeout", 8.0, 1.0, 30.0),
        )
        return greeting, source, ""

    async def _refresh_checkin_hitokoto(
        self, event: AstrMessageEvent, record: CheckinRecord
    ) -> CheckinRecord:
        """Refresh only the Hitokoto greeting, keeping the current greeting on failure."""
        if self._checkin_greeting_mode() != "hitokoto":
            return record
        store = getattr(self, "checkin_store", None)
        refresh = getattr(store, "refresh_record_greeting", None)
        if not callable(refresh):
            return record
        try:
            content, _title = await self._compose_checkin_content(
                event,
                record,
                self._checkin_profile_from_record(record),
                mutate_features=False,
            )
            (
                greeting,
                source,
                attribution,
            ) = await self.checkin_greeting.generate_hitokoto(
                content.context,
                timeout=self._cfg_float("checkin_hitokoto_timeout", 5.0, 1.0, 15.0),
                categories=self._cfg_get("checkin_hitokoto_categories", ["全部"]),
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

    def _checkin_greeting_mode(self) -> str:
        mode = self._cfg_str("checkin_greeting_mode", "hitokoto").lower()
        return mode if mode in ("local", "hitokoto", "ai") else "hitokoto"

    async def _ensure_checkin_birthday(self, event: AstrMessageEvent, user_id: str):
        preference = await self.checkin_store.get_user_preference(user_id)
        if preference.birthday_source == "manual" or preference.qq_birthday_checked:
            return preference
        lookup = await self._fetch_qq_birthday(event, user_id)
        if lookup.definitive:
            await self.checkin_store.mark_qq_birthday_checked(user_id)
        if lookup.value is not None:
            return await self.checkin_store.set_qq_birthday_if_not_manual(
                user_id=user_id, month=lookup.value[0], day=lookup.value[1]
            )
        return await self.checkin_store.get_user_preference(user_id)

    async def _get_checkin_user_title(self, user_id: str) -> str:
        store = self.checkin_store
        if store is None or not hasattr(store, "get_user_preference"):
            return ""
        preference = await store.get_user_preference(user_id)
        if preference.selected_title_id not in ACHIEVEMENTS:
            return ""
        return str(ACHIEVEMENTS[preference.selected_title_id]["title"])

    @staticmethod
    async def _fetch_qq_birthday(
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

    @staticmethod
    def _checkin_profile_from_record(record: CheckinRecord) -> CheckinProfile:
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

    @staticmethod
    def _checkin_background_from_record(record: CheckinRecord) -> CardBackground:
        return CardBackground(
            mode=record.background_mode or "fallback",
            source=record.background_source,
            illust_id=record.background_illust_id,
            title=record.background_title,
            author=record.background_author,
            quality=str(getattr(record, "background_quality", "") or ""),
        )

    def _checkin_card_cache_key(
        self,
        event: AstrMessageEvent,
        *,
        profile: CheckinProfile,
        record: CheckinRecord,
        background: CardBackground | None,
        bot_name: str,
        user_title: str = "",
        render_tier: str | None = None,
        policy=None,
        safety_identity=None,
    ) -> str:
        background = background or self._checkin_background_from_record(record)
        identity_background = CardBackground(
            mode=background.mode,
            source=background.source,
            illust_id=background.illust_id,
            title=background.title,
            author=background.author,
            quality=background.quality,
        )
        avatar_url = (
            self._checkin_avatar_url(event)
            if self._cfg_bool("checkin_avatar_enabled", True)
            else ""
        )
        view_model = build_checkin_card_data(
            profile=profile,
            record=record,
            bot_name=bot_name,
            avatar_url=avatar_url,
            background=identity_background,
            user_title=user_title,
            background_refresh_cost=self._cfg_int(
                "checkin_background_refresh_cost", 100, 0, 300
            ),
        )
        view_model["background_mode"] = identity_background.mode
        view_model["background_source"] = identity_background.source
        render_spec = get_checkin_render_tier(
            render_tier or self._record_checkin_render_tier(record)
        )
        view_model["render_tier"] = render_spec.name
        view_model["resource_version"] = 3
        view_model["render_quality"] = CHECKIN_JPEG_QUALITY
        view_model["background_quality"] = str(
            background.quality or render_spec.background_quality
        )
        if safety_identity is not None:
            view_model["content_safety_policy"] = safety_identity
        elif policy is not None:
            view_model["content_safety_policy"] = policy.cache_identity()
        return self.checkin_cache.cache_key(
            date_key=record.date_key,
            user_id=record.user_id,
            template_version=get_checkin_theme(record.theme_id).template_version,
            view_model=view_model,
        )

    async def _persist_checkin_render_tier(
        self,
        record: CheckinRecord,
        render_tier: str,
    ) -> CheckinRecord:
        normalized = get_checkin_render_tier(render_tier).name
        if self._record_checkin_render_tier(record) == normalized:
            return record
        updater = getattr(self.checkin_store, "update_record_render_tier", None)
        if callable(updater):
            return await updater(
                user_id=record.user_id,
                date_key=record.date_key,
                render_tier=normalized,
            )
        return replace(record, render_tier=normalized)
