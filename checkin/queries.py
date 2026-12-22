"""只读签到状态、群排行与商店目录的结构化查询（供模型工具使用，不自动建档）。"""

from __future__ import annotations

from astrbot.api.event import AstrMessageEvent

from .application import checkin_enabled_for_event
from .models import ACHIEVEMENTS
from .rules import affection_level, boost_status_text
from .shop import build_checkin_shop_items
from .store import CheckinStore
from .themes import (
    CHECKIN_THEMES,
    DEFAULT_CHECKIN_THEME_ID,
    get_checkin_theme,
)


class CheckinQueryMixin:
    """Provide read-only structured payloads for check-in status, ranking and shop."""

    async def _get_checkin_status_payload(self, event: AstrMessageEvent) -> dict:
        """只读返回当前用户签到状态结构化数据；不自动建档。"""
        enabled, reason = await checkin_enabled_for_event(self, event)
        if not enabled:
            return {"status": "disabled", "enabled": False, "message": reason}
        if self.checkin_store is None:
            return {
                "status": "unavailable",
                "enabled": True,
                "message": "签到数据尚未初始化，请稍后再试",
            }
        user_id = str(event.get_sender_id() or "")
        if not user_id:
            return {
                "status": "invalid_request",
                "enabled": True,
                "message": "无法识别用户 ID",
            }
        today = CheckinStore.today_key()
        profile = await self.checkin_store.find_profile(user_id)
        quota_text = await self._omnidraw_quota_status(event, user_id)
        if profile is None:
            level = affection_level(0.0)
            default_theme = get_checkin_theme("default")
            payload = {
                "status": "ok",
                "enabled": True,
                "profile_exists": False,
                "signed_today": False,
                "total_days": 0,
                "streak_days": 0,
                "coins": 0,
                "affection": 0.0,
                "relationship_level": level["name"],
                "current_theme": default_theme.name,
                "current_title": "",
                "achievements_unlocked": 0,
                "achievements_total": len(ACHIEVEMENTS),
                "birthday": "",
                "boost_status": "未开启",
            }
        else:
            preference = await self.checkin_store.get_user_preference(user_id)
            unlocked = await self.checkin_store.list_achievements(user_id)
            theme = get_checkin_theme(preference.current_theme_id)
            selected_title = (
                str(ACHIEVEMENTS[preference.selected_title_id]["title"])
                if preference.selected_title_id in ACHIEVEMENTS
                else ""
            )
            level = affection_level(profile.affection)
            payload = {
                "status": "ok",
                "enabled": True,
                "profile_exists": True,
                "signed_today": profile.last_checkin_date == today,
                "total_days": profile.total_days,
                "streak_days": profile.streak_days,
                "coins": profile.coins,
                "affection": round(float(profile.affection), 2),
                "relationship_level": level["name"],
                "current_theme": theme.name,
                "current_title": selected_title,
                "achievements_unlocked": len(unlocked),
                "achievements_total": len(ACHIEVEMENTS),
                "birthday": preference.birthday_label or "",
                "boost_status": boost_status_text(profile, today),
            }
        if quota_text:
            payload["omnidraw_quota"] = quota_text
        return payload

    async def _get_checkin_ranking_payload(
        self,
        event: AstrMessageEvent,
        *,
        ranking_type: str = "today",
        limit: int = 10,
    ) -> dict:
        """只读返回当前群的签到排行结构化数据。"""
        enabled, reason = await checkin_enabled_for_event(self, event)
        if not enabled:
            return {"status": "disabled", "enabled": False, "message": reason}
        if self.checkin_store is None:
            return {
                "status": "unavailable",
                "enabled": True,
                "message": "签到数据尚未初始化，请稍后再试",
            }
        group_id, group_name, _platform = self._event_group_context(event)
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
        safe_limit = max(1, min(int(limit), 20))
        result = await self.checkin_store.get_group_ranking(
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

    async def _get_shop_catalog_payload(self, event: AstrMessageEvent) -> dict:
        """只读返回签到商店目录、主题拥有状态及万象画卷额度信息。"""
        enabled, reason = await checkin_enabled_for_event(self, event)
        if not enabled:
            return {"status": "disabled", "enabled": False, "message": reason}
        if self.checkin_store is None:
            return {
                "status": "unavailable",
                "enabled": True,
                "message": "签到数据尚未初始化，请稍后再试",
            }
        user_id = str(event.get_sender_id() or "")
        refresh_cost = self._cfg_int("checkin_background_refresh_cost", 100, 0, 300)
        theme_cost = self._cfg_int("checkin_theme_cost", 1500, 0, 5000)
        quota_item = self._omnidraw_quota_item()
        items = [
            {
                "item_id": item.item_id,
                "category": item.category,
                "name": item.name or item.command,
                "command": item.command,
                "price": item.price,
            }
            for item in build_checkin_shop_items(refresh_cost, theme_cost, quota_item)
        ]
        owned: set[str] = set()
        current_theme_id = DEFAULT_CHECKIN_THEME_ID
        if user_id and await self.checkin_store.find_profile(user_id) is not None:
            preference = await self.checkin_store.get_user_preference(user_id)
            current_theme_id = preference.current_theme_id
            owned = set(await self.checkin_store.list_owned_theme_ids(user_id))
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
        omnidraw = None
        if quota_item is not None:
            daily_max = self._cfg_int("checkin_omnidraw_quota_daily_max", 10, 0, 30)
            purchased_today = 0
            if user_id and hasattr(
                self.checkin_store, "get_omnidraw_quota_purchased_today"
            ):
                purchased_today = (
                    await self.checkin_store.get_omnidraw_quota_purchased_today(
                        user_id=user_id, date_key=CheckinStore.today_key()
                    )
                )
            omnidraw = {
                "unit_price": quota_item.price,
                "default_count": self._cfg_int("checkin_omnidraw_quota_default", 1, 1, 50),
                "daily_max": daily_max,
                "purchased_today": purchased_today,
                "remaining_purchasable_today": (
                    None if daily_max <= 0 else max(0, daily_max - purchased_today)
                ),
            }
        return {
            "status": "ok",
            "enabled": True,
            "refresh_background_cost": refresh_cost,
            "theme_cost": theme_cost,
            "items": items,
            "themes": themes,
            "omnidraw": omnidraw,
            "guidance": "仅展示商店目录与价格；如需购买、切换主题或刷新背景，请引导用户发送对应指令。",
        }
