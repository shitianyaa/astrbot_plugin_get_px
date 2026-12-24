"""只读签到状态、群排行与商店目录的结构化查询（命令和工具共用，不自动建档）。"""

from __future__ import annotations

from dataclasses import dataclass

from astrbot.api.event import AstrMessageEvent

from .application import checkin_enabled_for_event
from .models import ACHIEVEMENTS, BOOST_PRODUCTS, CheckinProfile
from .rules import affection_level, boost_status_text
from .store import CheckinStore
from .themes import (
    CHECKIN_THEMES,
    DEFAULT_CHECKIN_THEME_ID,
    get_checkin_theme,
)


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


class CheckinQueryMixin:
    """Provide read-only structured payloads for check-in status, ranking and shop."""

    async def _checkin_query_error(self, event: AstrMessageEvent) -> dict | None:
        enabled, reason = await checkin_enabled_for_event(self, event)
        if not enabled:
            return {"status": "disabled", "enabled": False, "message": reason}
        if self.checkin_store is None:
            return {
                "status": "unavailable",
                "enabled": True,
                "message": "签到数据尚未初始化，请稍后再试",
            }
        return None

    async def _get_checkin_status_payload(self, event: AstrMessageEvent) -> dict:
        """只读返回当前用户签到状态结构化数据；不自动建档。"""
        error = await self._checkin_query_error(event)
        if error:
            return error
        user_id = str(event.get_sender_id() or "")
        if not user_id:
            return {
                "status": "invalid_request",
                "enabled": True,
                "message": "无法识别用户 ID",
            }
        today = CheckinStore.today_key()
        profile = await self.checkin_store.find_profile(user_id)
        preference = None
        unlocked = ()
        if profile is not None:
            preference = await self.checkin_store.find_user_preference(user_id)
            unlocked = await self.checkin_store.list_achievements(user_id)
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

    async def _get_checkin_ranking_payload(
        self,
        event: AstrMessageEvent,
        *,
        ranking_type: str = "today",
        limit: int = 10,
    ) -> dict:
        """只读返回当前群的签到排行结构化数据。"""
        error = await self._checkin_query_error(event)
        if error:
            return error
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

    def _shop_catalog(self) -> tuple[int, int, tuple[CheckinShopItem, ...]]:
        refresh_cost = self._cfg_int("checkin_background_refresh_cost", 100, 0, 300)
        theme_cost = self._cfg_int("checkin_theme_cost", 1500, 0, 5000)
        return refresh_cost, theme_cost, build_checkin_shop_items(refresh_cost, theme_cost)

    async def _get_shop_catalog_payload(self, event: AstrMessageEvent) -> dict:
        """只读返回签到商店目录及主题拥有状态。"""
        error = await self._checkin_query_error(event)
        if error:
            return error
        user_id = str(event.get_sender_id() or "")
        refresh_cost, theme_cost, catalog = self._shop_catalog()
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
            preference = await self.checkin_store.find_user_preference(user_id)
            if preference:
                current_theme_id = get_checkin_theme(preference.current_theme_id).theme_id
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
        return {
            "status": "ok",
            "enabled": True,
            "refresh_background_cost": refresh_cost,
            "theme_cost": theme_cost,
            "items": items,
            "themes": themes,
            "guidance": "仅展示商店目录与价格；如需购买、切换主题或刷新背景，请引导用户发送对应指令。",
        }
