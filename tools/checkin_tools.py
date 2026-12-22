"""签到与商店相关的原生模型工具（1 个只读查询 + 1 个签到/日历动作）。"""

from __future__ import annotations

import json

from astrbot.api import FunctionTool, logger

from .definitions import (
    CHECKIN_DESCRIPTION,
    CHECKIN_INFO_DESCRIPTION,
    checkin_info_parameters,
    checkin_parameters,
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


class GetPxCheckinInfoTool(_BaseCheckinTool):
    def __init__(self, service):
        super().__init__(
            service,
            name="get_px_checkin_info",
            description=CHECKIN_INFO_DESCRIPTION,
            parameters=checkin_info_parameters(),
        )

    async def _run(self, context, kwargs):
        return await self.service.checkin_info(context, kwargs)


class GetPxCheckinTool(_BaseCheckinTool):
    def __init__(self, service):
        super().__init__(
            service,
            name="get_px_checkin",
            description=CHECKIN_DESCRIPTION,
            parameters=checkin_parameters(),
        )

    async def _run(self, context, kwargs):
        return await self.service.checkin_action(context, kwargs)
