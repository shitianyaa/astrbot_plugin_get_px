"""在调用方取消后，等已经开始的不可中断操作完成再移交资源。"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any, TypeVar

from astrbot.api import logger

_T = TypeVar("_T")


async def finish_on_cancel(
    work: Awaitable[_T],
    *,
    discard: Callable[[_T], Awaitable[None]] | None = None,
) -> _T:
    """延迟传播取消。若结果已无人接收，由 discard 释放刚取得的资源。"""
    task = asyncio.ensure_future(work)
    cancelled = None
    while True:
        try:
            result = await asyncio.shield(task)
            break
        except asyncio.CancelledError as exc:
            if task.cancelled():
                raise
            cancelled = exc
        except Exception as exc:
            if cancelled is None:
                raise
            logger.warning(
                f"[GetPx] 取消后等待操作完成时出错: error_type={type(exc).__name__}"
            )
            raise cancelled from exc

    if cancelled is None:
        return result
    if discard is not None:
        try:
            await finish_on_cancel(discard(result))
        except Exception as exc:
            logger.warning(
                f"[GetPx] 取消后回收资源失败: error_type={type(exc).__name__}"
            )
    raise cancelled


async def run_locked_io(fn: Callable[..., _T], /, *args: Any, **kwargs: Any) -> _T:
    """调用方持锁等待工作线程退出，避免取消后提前释放锁。"""
    return await finish_on_cancel(asyncio.to_thread(fn, *args, **kwargs))
