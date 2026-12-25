from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path
import time

from astrbot.api import logger
from astrbot.api.all import File, Image, Plain
from astrbot.api.event import AstrMessageEvent
from astrbot.core.star.star_tools import StarTools

from ..pixiv.downloader import cleanup
from .application import (
    CheckinQueryService,
    CheckinService,
    checkin_enabled_for_event,
    checkin_profile_from_record,
    event_username,
    fetch_qq_birthday,
    format_checkin_plain_text,
    read_checkin_options,
    read_reward_settings,
)
from .background import read_safety_policy, resolve_dep
from .calendar import (
    CALENDAR_TEMPLATE_VERSION,
    CalendarOutcome,
    calendar_output_size,
    collect_calendar_events,
)
from .card import CheckinRenderer
from .models import (
    ACHIEVEMENTS,
    CardBackground,
    CheckinProfile,
    CheckinRecord,
    CheckinResult,
    get_checkin_render_tier,
)
from .rules import (
    CheckinRewardSettings,
    build_daily_record,
    daily_base_reward,
    parse_month_day,
    recorded_streak_event,
)
from .snapshot import dump_checkin_snapshot_json
from .store import CheckinStore


LOG_PREFIX = "[GetPx]"
PLUGIN_NAME = "astrbot_plugin_get_px"
MAX_CHECKIN_BACKUP_BYTES = 5 * 1024 * 1024
MAX_CHECKIN_BACKUP_FILES = 50


def build_checkin_preview_record(
    *,
    profile: CheckinProfile,
    date_key: str,
    now: str,
    username: str,
    bot_name: str,
    reward_settings: CheckinRewardSettings | None = None,
) -> CheckinRecord:
    return build_daily_record(
        profile=profile,
        date_key=date_key,
        now=now,
        username=username,
        bot_name=bot_name,
        reward_settings=reward_settings,
        base_reward=daily_base_reward(profile.user_id, date_key),
    )


def calendar_records_fingerprint(records) -> str:
    """当月签到记录摘要纳入缓存 key：当日签到后重看日历立即重渲，不再命中旧图。"""
    items = sorted(
        (
            str(getattr(record, "date_key", "") or ""),
            int(getattr(record, "coins_reward", 0) or 0),
        )
        for record in records
    )
    return ",".join(f"{date_key}:{coins}" for date_key, coins in items)


class CheckinCommandService:
    """User-facing check-in commands, admin actions, backups, and calendar delivery."""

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

    def plugin_data_dir(self) -> Path:
        data_dir = resolve_dep(self.host, "data_dir")
        if data_dir is None:
            data_dir = Path(StarTools.get_data_dir(PLUGIN_NAME))
            if hasattr(self.host, "data_dir"):
                self.host.data_dir = data_dir
        return Path(data_dir)

    def backup_dir(self) -> Path:
        backup_dir = self.plugin_data_dir() / "checkin_backups"
        backup_dir.mkdir(parents=True, exist_ok=True)
        return backup_dir

    async def write_snapshot_backup(self, *, prefix: str) -> Path:
        store = resolve_dep(self.host, "checkin_store")
        if store is None:
            raise RuntimeError("签到数据尚未初始化")
        snapshot = await store.export_snapshot()
        return self.write_snapshot_file(snapshot, prefix=prefix)

    def write_snapshot_file(
        self, snapshot: dict[str, object], *, prefix: str, prune: bool = True
    ) -> Path:
        backup_dir = self.backup_dir()
        payload = dump_checkin_snapshot_json(snapshot)
        for _ in range(100):
            file_path = backup_dir / f"{prefix}-{time.time_ns()}.json"
            try:
                with file_path.open("x", encoding="utf-8") as handle:
                    handle.write(payload)
                if prune:
                    self.prune_backups(keep=file_path)
                return file_path
            except FileExistsError:
                continue
        raise RuntimeError("无法创建唯一的签到备份文件")

    def prune_backups(self, *, keep: Path | None = None) -> None:
        try:
            backup_dir = self.backup_dir()
            candidates = sorted(
                (
                    item
                    for item in backup_dir.glob("*.json")
                    if item.is_file() and not item.name.startswith(".upload-")
                ),
                key=lambda item: (item.stat().st_mtime_ns, item.name),
                reverse=True,
            )
        except OSError as exc:
            logger.warning(
                f"{LOG_PREFIX} 签到备份扫描失败: error_type={type(exc).__name__}"
            )
            return
        retained = set(candidates[:MAX_CHECKIN_BACKUP_FILES])
        if keep is not None:
            retained.add(keep)
        removed = 0
        for item in candidates:
            if item in retained:
                continue
            try:
                item.unlink(missing_ok=True)
                removed += 1
            except OSError as exc:
                logger.warning(
                    f"{LOG_PREFIX} 签到旧备份清理失败: "
                    f"file={item.name} error_type={type(exc).__name__}"
                )
        if removed:
            logger.info(
                f"{LOG_PREFIX} 签到旧备份已清理: removed_count={removed}"
            )

    async def read_uploaded_file_bytes(self, upload) -> bytes:
        limit = MAX_CHECKIN_BACKUP_BYTES
        content_length = getattr(upload, "content_length", None)
        if isinstance(content_length, int) and content_length > limit:
            raise ValueError("签到备份文件不能超过 5 MiB")

        def read_bounded() -> bytes:
            data = bytearray()
            while len(data) <= limit:
                chunk = upload.stream.read(min(64 * 1024, limit + 1 - len(data)))
                if not chunk:
                    return bytes(data)
                data.extend(chunk)
            raise ValueError("签到备份文件不能超过 5 MiB")

        return await asyncio.to_thread(read_bounded)

    async def handle_preview(self, event: AstrMessageEvent):
        store = resolve_dep(self.host, "checkin_store")
        if store is None:
            yield event.plain_result("签到数据尚未初始化，请稍后再试")
            return
        user_id = str(event.get_sender_id() or "debug")
        username = event_username(event, user_id)
        bot_name = read_checkin_options(self.host).bot_name or "neko"
        date_key = CheckinStore.today_key()
        now = CheckinStore.now_iso()
        profile = await store.find_profile(user_id)
        if profile is None:
            profile = CheckinProfile(
                user_id=user_id,
                coins=0,
                affection=0.0,
                total_days=0,
                streak_days=0,
                last_checkin_date="",
                boost_start_date="",
                boost_until_date="",
                repeat_penalty_date="",
                repeat_penalty_total=0.0,
                created_at=now,
                updated_at=now,
            )
        existing_record = await store.get_today_record(user_id)
        record = (
            replace(
                existing_record,
                username=username,
                bot_name=bot_name,
                event_key=(
                    "streak" if recorded_streak_event(existing_record) else ""
                ),
                background_mode="",
                background_source="",
                background_illust_id="",
                background_title="",
                background_author="",
                event_label="",
                greeting="",
                greeting_source="local",
                greeting_attribution="",
                secondary_note="",
            )
            if existing_record is not None
            else build_checkin_preview_record(
                profile=profile,
                date_key=date_key,
                now=now,
                username=username,
                bot_name=bot_name,
                reward_settings=read_reward_settings(self.host),
            )
        )
        content, user_title = await self.checkin_service.compose_content(
            event,
            record,
            checkin_profile_from_record(record),
            mutate_features=False,
        )
        try:
            greeting, source, attribution = await self.checkin_service.generate_greeting(
                event, content
            )
        except Exception as exc:
            logger.warning(
                f"{LOG_PREFIX} 签到预览问候生成失败，使用本地问候: "
                f"preview=true error_type={type(exc).__name__}"
            )
            greeting, source, attribution = content.greeting, "local", ""
        logger.debug(
            f"{LOG_PREFIX} 签到预览问候完成: preview=true result={source}"
        )
        record = replace(
            record,
            event_key=content.event_key,
            event_label=content.event_label,
            greeting=greeting,
            greeting_source=source,
            greeting_attribution=attribution,
            secondary_note=content.secondary_note,
        )
        preview_profile = checkin_profile_from_record(record)
        result = CheckinResult(
            profile=preview_profile,
            record=record,
            duplicate=existing_record is not None,
        )

        background: CardBackground | None = None
        card_path = ""
        preview_tier = self.renderer.configured_render_tier()
        try:
            policy = await read_safety_policy(self.host, event)
            background = await self.renderer.prepare_background(
                event,
                record,
                claim_usage=False,
                refresh_preview=True,
                render_tier=preview_tier,
                policy=policy,
            )
            rendered_path, _actual_tier = await self.renderer.render_card_with_fallback(
                event,
                profile=preview_profile,
                record=record,
                background=background,
                bot_name=bot_name,
                user_title=user_title,
                preferred_tier=preview_tier,
                policy=policy,
            )
            card_path = str(rendered_path)
        except Exception as e:
            logger.warning(
                f"{LOG_PREFIX} 签到测试卡片渲染失败，回退纯文字: "
                f"preview=true error_type={type(e).__name__}"
            )

        if card_path:
            try:
                content = [
                    Plain("签到测试预览（仅管理员，不写入签到数据）"),
                    Image.fromFileSystem(card_path),
                ]
                if background and background.pixiv_caption:
                    content.append(Plain(background.pixiv_caption))
                await event.send(event.chain_result(content))
                return
            except Exception as e:
                logger.warning(
                    f"{LOG_PREFIX} 签到测试卡片发送失败，回退纯文字: "
                    f"preview=true error_type={type(e).__name__}"
                )
            finally:
                cleanup(card_path)
                if (
                    background
                    and background.image_path
                    and background.mode == "pixiv_daily"
                ):
                    cleanup(background.image_path)

        if background and background.image_path and background.mode == "pixiv_daily":
            cleanup(background.image_path)
        yield event.plain_result(
            "签到测试预览（未写入数据）\n" + format_checkin_plain_text(result)
        )

    async def handle_export(self, event: AstrMessageEvent):
        if resolve_dep(self.host, "checkin_store") is None:
            return event.plain_result("签到数据尚未初始化，请稍后再试")
        try:
            export_path = await self.write_snapshot_backup(prefix="checkin-export")
        except Exception as e:
            logger.error(
                f"{LOG_PREFIX} 导出签到备份失败: "
                f"error_type={type(e).__name__}"
            )
            return event.plain_result("导出签到备份失败，请稍后再试")
        try:
            await event.send(
                event.chain_result([File(name=export_path.name, file=str(export_path))])
            )
            return None
        except Exception as e:
            logger.error(
                f"{LOG_PREFIX} 发送签到备份文件失败: "
                f"error_type={type(e).__name__}"
            )
            return event.plain_result("发送签到备份文件失败，请稍后再试")

    async def handle_ranking(self, event: AstrMessageEvent, mode: str = "") -> str:
        aliases = {
            "": "today",
            "今日": "today",
            "今日榜": "today",
            "月榜": "month",
            "月度": "month",
            "连签": "streak",
            "连续": "streak",
            "累计": "total",
            "总榜": "total",
        }
        ranking_type = aliases.get(str(mode or "").strip(), "")
        result = await self.query_service.get_ranking_payload(
            event, ranking_type=ranking_type, limit=10
        )
        if result["status"] == "invalid_request":
            return "请使用：签到排行 今日、月榜、连签或累计"
        if result["status"] != "ok":
            return result["message"]
        titles = {
            "today": "今日签到",
            "month": "本月签到",
            "streak": "连续签到",
            "total": "累计签到",
        }
        lines = [f"{result['group_name']} · {titles[ranking_type]}排行"]
        if not result["entries"]:
            return lines[0] + "\n还没有签到记录"
        unit = "" if ranking_type == "today" else "天"
        for entry in result["entries"]:
            lines.append(
                f"{entry['rank']:>2}. {entry['username']}  {entry['value']}{unit}"
            )
        rank = result["self_rank"]
        if rank is None:
            lines.append("\n你暂未进入本榜")
        elif rank > 10:
            lines.append(f"\n你的名次：第 {rank} 名")
        return "\n".join(lines)

    async def handle_status(self, event: AstrMessageEvent):
        try:
            status = await self.query_service.get_status_payload(event)
        except Exception as exc:
            logger.warning(f"{LOG_PREFIX} 读取签到状态失败: error_type={type(exc).__name__}")
            yield event.plain_result("读取签到状态失败，请稍后再试")
            return
        if status["status"] != "ok":
            message = (
                "无法识别用户 ID，暂时不能查看签到状态"
                if status["status"] == "invalid_request"
                else status["message"]
            )
            yield event.plain_result(message)
            return
        lines = [
            "签到状态",
            f"UID: {event.get_sender_id()}",
            f"今日: {'已签到' if status['signed_today'] else '未签到'}",
            f"累计签到: {status['total_days']} 天",
            f"连续签到: {status['streak_days']} 天",
            f"金币: {status['coins']}",
            f"签到主题: {status['current_theme']}",
            f"好感度: {status['affection']:.2f}（{status['relationship_level']}）",
            f"好感度加持: {status['boost_status'] if status['profile_exists'] else '无加持'}",
        ]
        yield event.plain_result("\n".join(lines))

    async def handle_birthday(
        self, event: AstrMessageEvent, action: str, value: str
    ) -> str:
        enabled, reason = await checkin_enabled_for_event(self.host, event)
        if not enabled:
            return reason
        store = resolve_dep(self.host, "checkin_store")
        if store is None:
            return "签到数据尚未初始化，请稍后再试"
        user_id = str(event.get_sender_id() or "")
        if not user_id:
            return "无法识别用户 ID"
        action = str(action or "").strip()
        try:
            if action == "设置":
                parsed = parse_month_day(value)
                if parsed is None:
                    return "用法: 签到生日 设置 MM-DD"
                preference = await store.set_birthday(
                    user_id=user_id, month=parsed[0], day=parsed[1], source="manual"
                )
                return f"生日已设置为 {preference.birthday_label}（手动）"
            if action == "清除":
                await store.clear_birthday(user_id)
                return "生日已清除，再次使用“签到生日 查看”会重新读取 QQ 资料"
            if action not in {"", "查看"}:
                return (
                    "用法: 签到生日 查看\n"
                    "或: 签到生日 设置 MM-DD\n"
                    "或: 签到生日 清除"
                )
            preference = await store.get_user_preference(user_id)
            if preference.birthday_label:
                source = "手动" if preference.birthday_source == "manual" else "QQ资料"
                return f"当前签到生日: {preference.birthday_label}（{source}）"
            lookup = await fetch_qq_birthday(event, user_id)
            if lookup.definitive:
                await store.mark_qq_birthday_checked(user_id)
            if lookup.value is None:
                return (
                    "用户未公开生日"
                    if lookup.definitive
                    else "QQ 生日读取失败，请稍后再试"
                )
            preference = await store.set_qq_birthday_if_not_manual(
                user_id=user_id, month=lookup.value[0], day=lookup.value[1]
            )
            return f"当前签到生日: {preference.birthday_label}（QQ资料）"
        except ValueError as exc:
            return str(exc)

    async def handle_achievements(self, event: AstrMessageEvent) -> str:
        enabled, reason = await checkin_enabled_for_event(self.host, event)
        if not enabled:
            return reason
        store = resolve_dep(self.host, "checkin_store")
        if store is None:
            return "签到数据尚未初始化，请稍后再试"
        user_id = str(event.get_sender_id() or "")
        profile = await store.get_profile(user_id)
        newly_unlocked = await store.unlock_achievements(profile)
        unlocked = set(await store.list_achievements(user_id))
        lines = ["签到成就"]
        if newly_unlocked:
            names = "、".join(
                str(ACHIEVEMENTS[item]["title"]) for item in newly_unlocked
            )
            lines.append(f"本次补发: {names}")
        for achievement_id, definition in ACHIEVEMENTS.items():
            value = (
                profile.total_days
                if definition["kind"] == "total"
                else profile.streak_days
            )
            mark = "✓" if achievement_id in unlocked else "·"
            lines.append(
                f"{mark} {definition['title']}（{min(value, definition['threshold'])}/{definition['threshold']}）"
            )
        return "\n".join(lines)

    async def handle_titles(self, event: AstrMessageEvent) -> str:
        enabled, reason = await checkin_enabled_for_event(self.host, event)
        if not enabled:
            return reason
        store = resolve_dep(self.host, "checkin_store")
        if store is None:
            return "签到数据尚未初始化，请稍后再试"
        user_id = str(event.get_sender_id() or "")
        profile = await store.get_profile(user_id)
        await store.unlock_achievements(profile)
        preference = await store.get_user_preference(user_id)
        unlocked = await store.list_achievements(user_id)
        lines = ["签到称号"]
        if not unlocked:
            lines.append("尚未解锁称号，完成首次签到即可获得")
        for achievement_id in unlocked:
            title = str(ACHIEVEMENTS[achievement_id]["title"])
            mark = "当前" if achievement_id == preference.selected_title_id else "可用"
            lines.append(f"[{mark}] {title}（{achievement_id}）")
        lines.append("使用“签到称号 佩戴 <称号ID或名称>”切换")
        return "\n".join(lines)

    async def handle_select_title(
        self, event: AstrMessageEvent, title: str
    ) -> str:
        enabled, reason = await checkin_enabled_for_event(self.host, event)
        if not enabled:
            return reason
        store = resolve_dep(self.host, "checkin_store")
        if store is None:
            return "签到数据尚未初始化，请稍后再试"
        if not title:
            return "用法: 签到称号 佩戴 <称号ID或名称>"
        try:
            user_id = str(event.get_sender_id() or "")
            profile = await store.get_profile(user_id)
            await store.unlock_achievements(profile)
            title_id = await store.select_title(user_id=user_id, title=title)
        except ValueError as exc:
            return str(exc)
        return f"已佩戴称号：{ACHIEVEMENTS[title_id]['title']}"

    async def handle_event_admin(
        self,
        event: AstrMessageEvent,
        action: str,
        event_type: str,
        date_value: str,
        name: str,
    ) -> str:
        store = resolve_dep(self.host, "checkin_store")
        if store is None:
            return "签到数据尚未初始化，请稍后再试"
        if action == "":
            events = await store.list_global_events()
            if not events:
                return "当前没有全局签到事件"
            return "\n".join(
                ["全局签到事件"]
                + [
                    f"#{item.event_id} {item.event_type} {item.date_value} {item.name}"
                    for item in events
                ]
            )
        if action == "删除":
            if not event_type.isdigit():
                return "用法: 签到管理 事件删除 <ID>"
            deleted = await store.delete_global_event(int(event_type))
            return "事件已删除" if deleted else "未找到该事件"
        if action != "添加":
            return "用法: 签到管理 事件添加 <年度|单次> <日期> <名称>"
        type_map = {"年度": "annual", "单次": "once"}
        if event_type not in type_map or not name:
            return (
                "用法: 签到管理 事件添加 年度 MM-DD 名称\n"
                "或: 签到管理 事件添加 单次 YYYY-MM-DD 名称"
            )
        try:
            item = await store.add_global_event(
                event_type=type_map[event_type],
                date_value=date_value,
                name=name,
                created_by=str(event.get_sender_id() or ""),
            )
        except ValueError as exc:
            return str(exc)
        return f"已添加事件 #{item.event_id}: {item.date_value} {item.name}"

    async def build_and_send_calendar(
        self, event: AstrMessageEvent, month: str = ""
    ) -> CalendarOutcome:
        """Build, optionally cache, and send a monthly calendar card with structured status."""
        enabled, reason = await checkin_enabled_for_event(self.host, event)
        if not enabled:
            return CalendarOutcome("disabled", "", reason)
        store = resolve_dep(self.host, "checkin_store")
        if store is None:
            return CalendarOutcome(
                "unavailable", "", "签到数据尚未初始化，请稍后再试"
            )
        user_id = str(event.get_sender_id() or "")
        if not user_id:
            return CalendarOutcome(
                "invalid_request", "", "无法识别用户 ID，暂时不能查看签到日历"
            )
        target_month = str(month or "").strip() or CheckinStore.today_key()[:7]
        try:
            records = await store.list_month_records(
                user_id=user_id, month=target_month
            )
        except ValueError:
            return CalendarOutcome(
                "invalid_request",
                target_month,
                "月份格式应为 YYYY-MM，例如：签到日历 2026-08；暂不支持查看未来月份",
            )
        except Exception as exc:
            logger.warning(
                f"{LOG_PREFIX} 查询签到日历失败: month={target_month} "
                f"error_type={type(exc).__name__}"
            )
            return CalendarOutcome(
                "error", target_month, "读取签到日历失败，请稍后再试"
            )

        today_key = CheckinStore.today_key()
        cache = resolve_dep(self.host, "checkin_cache")
        calendar_path = ""
        directly_rendered = False
        cache_hit = False
        background: CardBackground | None = None
        # 与签到卡完全同档：背景质量 + 输出缩放都来自 checkin_card_quality_tier，
        # 两者都参与缓存 key（清晰与极致背景同为 large，靠输出尺寸区分）
        render_spec = get_checkin_render_tier(self.renderer.configured_render_tier())
        background_quality = render_spec.background_quality
        output_width, output_height = calendar_output_size(render_spec.name)
        try:
            policy = await read_safety_policy(self.host, event)
            # key 与渲染共用事件快照，包含自定义事件及在线节假日的实际内容。
            raw_events = await self.collect_calendar_raw_events(target_month)
            key = ""
            if cache is not None:
                key = cache.cache_key(
                    date_key=today_key,
                    user_id=user_id,
                    template_version=CALENDAR_TEMPLATE_VERSION,
                    view_model={
                        "month": target_month,
                        "events": sorted(
                            (item.start, item.end, item.name, item.is_off_day)
                            for item in raw_events
                        ),
                        "records": calendar_records_fingerprint(records),
                        "background_quality": background_quality,
                        "output_size": f"{output_width}x{output_height}",
                        "content_safety_policy": policy.cache_identity(),
                    },
                )
                calendar_path = str(
                    cache.get(
                        today_key,
                        key,
                        expected_size=(output_width, output_height),
                    )
                    or ""
                )
                cache_hit = bool(calendar_path)
            if not calendar_path:
                # 缓存命中时不取背景、不渲染；未命中才取一张氛围背景（失败降级无图）。
                try:
                    background = await self.renderer.prepare_calendar_background(
                        event,
                        user_id=user_id,
                        background_quality=background_quality,
                        policy=policy,
                    )
                except Exception as exc:
                    logger.warning(
                        f"{LOG_PREFIX} 日历背景获取失败，使用无图兜底: "
                        f"error_type={type(exc).__name__}"
                    )
                    background = None

                def renderer():
                    return self.renderer.render_calendar(
                        month=target_month,
                        today_key=today_key,
                        records=records,
                        background=background,
                        events=raw_events,
                        render_tier=render_spec.name,
                    )

                if cache is not None:
                    calendar_path = str(
                        await cache.store(
                            today_key,
                            key,
                            renderer,
                            expected_size=(output_width, output_height),
                        )
                    )
                else:
                    directly_rendered = True
                    calendar_path = await renderer()
            if not calendar_path:
                raise RuntimeError("calendar renderer returned empty path")
            await event.send(
                event.chain_result([Image.fromFileSystem(str(calendar_path))])
            )
            bg_mode = getattr(background, "mode", "none") or "none"
            logger.info(
                f"{LOG_PREFIX} 签到日历发送完成: month={target_month} "
                f"record_count={len(records)} "
                f"cached={'yes' if cache_hit else 'no'} "
                f"background_mode={bg_mode}"
            )
            return CalendarOutcome(
                status="ok",
                month=target_month,
                message="已生成并发送签到日历图。",
                image_path="" if directly_rendered else str(calendar_path),
                cache_hit=cache_hit,
                record_count=len(records),
                background_mode=str(bg_mode),
            )
        except Exception as exc:
            logger.warning(
                f"{LOG_PREFIX} 签到日历渲染或发送失败: month={target_month} "
                f"error_type={type(exc).__name__}"
            )
            return CalendarOutcome(
                "error", target_month, "签到日历生成失败，请稍后再试"
            )
        finally:
            if directly_rendered and calendar_path:
                cleanup(str(calendar_path))
            if (
                background is not None
                and background.image_path
                and background.mode == "pixiv_daily"
            ):
                cleanup(background.image_path)

    async def handle_calendar(self, event: AstrMessageEvent, month: str = ""):
        outcome = await self.build_and_send_calendar(event, month)
        if outcome.status != "ok":
            yield event.plain_result(outcome.message)

    async def collect_calendar_raw_events(self, target_month: str):
        holiday_cal = resolve_dep(self.host, "holiday_calendar")
        store = resolve_dep(self.host, "checkin_store")
        custom_events = ()
        list_events = getattr(store, "list_global_events", None)
        if callable(list_events):
            try:
                custom_events = tuple(await list_events())
            except Exception as exc:
                # 全局事件读库失败按空事件降级，不阻塞整张日历
                logger.warning(
                    f"{LOG_PREFIX} 日历全局事件读取失败，事件条按空处理: "
                    f"month={target_month} error_type={type(exc).__name__}"
                )
        try:
            return await asyncio.to_thread(
                collect_calendar_events,
                month=target_month,
                holiday_lookup=(holiday_cal.lookup if holiday_cal is not None else None),
                custom_events=custom_events,
            )
        except Exception as exc:
            logger.warning(
                f"{LOG_PREFIX} 日历事件收集失败，事件条留空: "
                f"month={target_month} error_type={type(exc).__name__}"
            )
            return []
