"""签到与商店相关的原生模型工具（3 个只读查询 + 2 个无扣币动作）。"""

from __future__ import annotations

import json

from astrbot.api import FunctionTool, logger

from .definitions import (
    CHECKIN_CALENDAR_DESCRIPTION,
    CHECKIN_DESCRIPTION,
    CHECKIN_RANKING_DESCRIPTION,
    CHECKIN_STATUS_DESCRIPTION,
    SHOP_CATALOG_DESCRIPTION,
    checkin_calendar_parameters,
    checkin_ranking_parameters,
)


class _BaseCheckinTool(FunctionTool):
    def __init__(self, service, *, name: str, description: str, parameters: dict):
        super().__init__(name=name, description=description, parameters=parameters)
        self.service = service

    async def _run(self, context, kwargs: dict) -> dict:
        raise NotImplementedError

    async def call(self, context, **kwargs):
        if not self.active:
            return json.dumps(
                {"status": "unavailable", "message": "签到工具已停用。"},
                ensure_ascii=False,
            )
        try:
            result = await self._run(context, kwargs)
        except Exception as exc:
            logger.warning(
                f"[GetPx] 签到工具执行失败: tool={self.name} error_type={type(exc).__name__}"
            )
            result = {
                "status": "error",
                "message": "当前无法完成该签到请求，请稍后再试。",
            }
        return json.dumps(result, ensure_ascii=False)


class GetPxCheckinStatusTool(_BaseCheckinTool):
    def __init__(self, service):
        super().__init__(
            service,
            name="get_px_checkin_status",
            description=CHECKIN_STATUS_DESCRIPTION,
            parameters={"type": "object", "properties": {}, "additionalProperties": False},
        )

    async def _run(self, context, kwargs):
        return await self.service.checkin_status(context, kwargs)


class GetPxCheckinRankingTool(_BaseCheckinTool):
    def __init__(self, service):
        super().__init__(
            service,
            name="get_px_checkin_ranking",
            description=CHECKIN_RANKING_DESCRIPTION,
            parameters=checkin_ranking_parameters(),
        )

    async def _run(self, context, kwargs):
        return await self.service.checkin_ranking(context, kwargs)


class GetPxShopCatalogTool(_BaseCheckinTool):
    def __init__(self, service):
        super().__init__(
            service,
            name="get_px_shop_catalog",
            description=SHOP_CATALOG_DESCRIPTION,
            parameters={"type": "object", "properties": {}, "additionalProperties": False},
        )

    async def _run(self, context, kwargs):
        return await self.service.shop_catalog(context, kwargs)


class GetPxCheckinTool(_BaseCheckinTool):
    def __init__(self, service):
        super().__init__(
            service,
            name="get_px_checkin",
            description=CHECKIN_DESCRIPTION,
            parameters={"type": "object", "properties": {}, "additionalProperties": False},
        )

    async def _run(self, context, kwargs):
        return await self.service.do_checkin(context, kwargs)


class GetPxCheckinCalendarTool(_BaseCheckinTool):
    def __init__(self, service):
        super().__init__(
            service,
            name="get_px_checkin_calendar",
            description=CHECKIN_CALENDAR_DESCRIPTION,
            parameters=checkin_calendar_parameters(),
        )

    async def _run(self, context, kwargs):
        return await self.service.checkin_calendar(context, kwargs)
