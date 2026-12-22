from __future__ import annotations

import asyncio
import json
import os
import re
import time
from copy import deepcopy
from enum import Enum
from pathlib import Path

from astrbot.api import logger
from astrbot.api.message_components import Image, Plain, Node, Nodes


class DeliveryStatus(Enum):
    CONFIRMED = "confirmed"
    ACCEPTED = "accepted"
    FAILED = "failed"
    UNKNOWN = "unknown"
    TIMED_OUT = "timed_out"


class DeliveryNotSubmitted(asyncio.CancelledError):
    """消息尚未提交时取消；调用方应释放图片占用并继续传播取消。"""


async def _prepare_native_images(content: list) -> None:
    """原地替换消息副本中的图片，保留合并转发节点的其他属性。"""
    for index, item in enumerate(content):
        if isinstance(item, Image):
            encoded = await item.convert_to_base64()
            if not encoded:
                raise ValueError("OneBot 图片内容为空")
            content[index] = Image.fromBase64(encoded)
        elif isinstance(item, Node):
            await _prepare_native_images(item.content)
        elif isinstance(item, Nodes):
            await _prepare_native_images(item.nodes)


async def _onebot_segments(content: list, transport: str) -> list[dict]:
    """仅转换发图链路使用的组件，路径模式不经过框架的 base64 转换。"""
    segments = []
    for component in content:
        if isinstance(component, Plain):
            segments.append({"type": "text", "data": {"text": component.text}})
        elif isinstance(component, Image):
            if transport == "base64":
                file = "base64://" + await component.convert_to_base64()
            else:
                path = Path(component.path)
                if not component.path or not path.is_file():
                    raise ValueError("OneBot 本地图片文件不存在")
                if os.name == "posix":
                    # mkstemp 默认为 0600；共享目录中的协议端可能使用不同 UID。
                    os.chmod(path, 0o644)
                file = path.resolve().as_uri()
            segments.append({"type": "image", "data": {"file": file}})
        elif isinstance(component, Node):
            segments.append(
                {
                    "type": "node",
                    "data": {
                        "name": component.name,
                        "uin": str(component.uin),
                        "content": await _onebot_segments(component.content, transport),
                    },
                }
            )
        elif isinstance(component, Nodes):
            segments.extend(await _onebot_segments(component.nodes, transport))
        else:
            raise ValueError("OneBot 发图组件不受支持")
    return segments


async def _onebot_request(event, content: list, transport: str) -> tuple[str, dict]:
    group_id = str(event.get_group_id() or "")
    target = group_id or str(event.get_sender_id() or "")
    if not target.isdigit():
        raise ValueError("OneBot 会话标识无效")
    forward = any(isinstance(item, (Node, Nodes)) for item in content)
    action = "send_group" if group_id else "send_private"
    action += "_forward_msg" if forward else "_msg"
    params = {"group_id" if group_id else "user_id": int(target)}
    params["messages" if forward else "message"] = await _onebot_segments(
        content, transport
    )
    self_id = getattr(event, "get_self_id", lambda: None)()
    if self_id:
        params["self_id"] = str(self_id)
    return action, params


def _without_error_paths(text: str) -> str:
    """排除地址和路径，避免其参与错误分类或泄露到日志。"""
    text = text.replace(r"\/", "/")
    text = re.sub(r"https?://\S+|\[CQ:[^\]]*\]", "[redacted]", text)
    path_start = r"(?:file://|\\{2,}|[a-z]:[\\/]|/|\.\.?[\\/])"
    text = re.sub(
        rf"""(?i)"{path_start}[^"\r\n]*"|'{path_start}[^'\r\n]*'""",
        "[path]",
        text,
    )
    # 无引号路径在独立诊断前结束；不要求扩展名，不匹配 timeout.jpg 等文件名。
    timeout_diagnostic = r"(?:(?:operation\s+)?(?:timed\s+out|timeout)|(?:上传|读取)?超时)(?![\w./\\=])"
    text = re.sub(
        rf'''(?i)\b((?:file|path|filename)\s*=\s*){path_start}[^"'\r\n,;]+?(?=(?:[:：]\s*|\s+){timeout_diagnostic}|\s+\w+\s*[:=]|["'\r\n,;]|$)''',
        r"\1[path]",
        text,
    )
    # 斜杠须位于路径起点，保留 NodeIKernelMsgService/sendMsg 等诊断标识。
    text = re.sub(rf'''(?i)(?<![\w/\\]){path_start}[^\s"']+''', "[path]", text)
    text = re.sub(
        r'''(?i)(?<![\w/\\])(?:[\w.-]+[\\/]+)+[\w.-]+\.[a-z0-9]+(?=$|[\s"',;:)\]])''',
        "[path]",
        text,
    )
    return text


def _safe_error_text(value: object) -> str:
    """保留诊断文本，移除地址、标识和凭据；限制异常回包撑大日志。"""
    if not isinstance(value, str):
        return ""
    # 输出仅保留 512 字符；先限制输入，避免异常长回包拖慢事件循环。
    text = _without_error_paths(value[:2048])
    text = re.sub(
        r"""(?i)((?:token|secret|password|authorization|api[_-]?key)["']?\s*[=:]\s*)(?:"[^"]*"|'[^']*'|[^\s,;]+)""",
        r"\1[redacted]",
        text,
    )
    text = re.sub(r"(?i)bearer\s+[^\s,;]+", "Bearer [redacted]", text)
    text = re.sub(r"\d{5,}", "[id]", text)
    return text[:512]


def log_delivery_error(
    error: Exception,
    *,
    context: str,
    phase: str,
    delivery_status: str,
    duration_ms: int = 0,
) -> None:
    """仅记录允许的协议错误字段，不输出完整请求或回包。"""
    result = getattr(error, "result", None)
    result = result if isinstance(result, dict) else {}
    retcode = result.get("retcode")
    fields = {
        "error_type": type(error).__name__,
        "retcode": retcode if type(retcode) is int else None,
        "status": result.get("status")
        if result.get("status") in ("ok", "failed", "async")
        else None,
        "message": _safe_error_text(result.get("message", "")),
        "wording": _safe_error_text(result.get("wording", "")),
    }
    if not fields["message"] and not fields["wording"]:
        fields["message"] = _safe_error_text(str(error)) if not result else ""
    detail = " ".join(
        f"{key}={json.dumps(value, ensure_ascii=False)}"
        for key, value in fields.items()
    )
    logger.warning(
        f"[GetPx] 发图链路异常: {context} phase={phase} "
        f"delivery_status={delivery_status} duration_ms={duration_ms} {detail}"
    )


def _error_text(error: BaseException) -> str:
    result = getattr(error, "result", None)
    messages = (result.get("message", ""), result.get("wording", "")) if isinstance(result, dict) else (str(error),)
    return " ".join(_without_error_paths(message) for message in messages if isinstance(message, str))


def _is_timeout(error: BaseException) -> bool:
    seen = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        if isinstance(error, TimeoutError):
            return True
        if re.search(r"\btimeout\b|\btimed\s+out\b|超时", _error_text(error), re.IGNORECASE):
            return True
        error = error.__cause__ or error.__context__
    return False


def _is_file_read_error(error: Exception) -> bool:
    text = _error_text(error).lower()
    return isinstance(error, (FileNotFoundError, PermissionError)) or any(
        marker in text for marker in (
            "enoent", "eacces", "eperm", "no such file", "permission denied",
            "copyfile", "文件不存在", "路径不存在", "无法读取",
        )
    ) or bool(re.search(r"\b(?:file|path)\s+(?:not\s+found|does\s+not\s+exist)\b", text))


class OneBotDiagnostics:
    """仅在 QQ 发送回执超时时后台核对版本，不阻塞结算或再次发送。"""

    def __init__(self) -> None:
        self._tasks: set[asyncio.Task] = set()
        self._cooldown: dict[tuple[int, str], float] = {}
        self._closed = False

    def check_version(self, event) -> None:
        if self._closed:
            return
        try:
            bot = event.bot
            self_id = str(event.get_self_id() or "")
        except Exception as exc:
            logger.debug(f"[GetPx] 跳过协议端诊断: error_type={type(exc).__name__}")
            return
        key = (id(bot), self_id)
        now = time.monotonic()
        if not self_id or now < self._cooldown.get(key, 0):
            return
        self._cooldown = {k: end for k, end in self._cooldown.items() if end > now}
        self._cooldown[key] = now + 600
        task = asyncio.create_task(self._probe(bot, self_id))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    @staticmethod
    async def _probe(bot, self_id: str) -> None:
        try:
            result = await asyncio.wait_for(
                bot.call_action("get_version_info", self_id=self_id), timeout=2.0
            )
        except Exception as exc:
            logger.debug(f"[GetPx] 协议端版本查询失败: error_type={type(exc).__name__}")
            return
        if not isinstance(result, dict):
            return
        name = result.get("app_name")
        version = result.get("app_version")
        if not isinstance(name, str) or name.lower() not in {"napcat", "napcat.onebot"}:
            return
        if version in ("4.18.38", "v4.18.38"):
            logger.warning(
                "[GetPx] 检测到 NapCat 4.18.38 图片发送回执超时，"
                "建议升级协议端（反馈中 4.18.42 已恢复）: issue=36 retry=no"
            )

    async def close(self) -> None:
        self._closed = True
        tasks = tuple(self._tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._cooldown.clear()


def _is_qq_receipt_timeout(exc: Exception) -> bool:
    # 仅在已经判为超时后调用；1200 还可能代表其他协议错误。
    result = getattr(exc, "result", None)
    if not isinstance(result, dict) or result.get("retcode") not in (1200, "1200"):
        return False
    text = _error_text(exc)
    return "NodeIKernelMsgService/sendMsg" in text and "onMsgInfoListUpdate" in text


async def send_once(
    event,
    content: list,
    *,
    context: str,
    plugin=None,
    delivery_meta: dict | None = None,
) -> DeliveryStatus:
    """发送前选定路径；仅直连明确读取失败才换编码，不因超时重发。"""
    started = time.monotonic()
    onebot = (
        getattr(event, "get_platform_name", lambda: "")() == "aiocqhttp"
        and getattr(event, "bot", None) is not None
    )
    direct = onebot and not (
        plugin is not None and plugin._cfg_bool("onebot_use_framework_send", False)
    )
    transport = "file" if direct else "astrbot"
    while True:
        attempt_context = f"{context} transport={transport}"
        try:
            if direct:
                action, params = await _onebot_request(event, content, transport)
            else:
                # 原生适配器在 send 内才读图，先固定载荷才能区分构建失败与送达未知。
                if onebot:
                    content = deepcopy(content)
                    await _prepare_native_images(content)
                message = event.chain_result(content)
        except asyncio.CancelledError as exc:
            raise DeliveryNotSubmitted() from exc
        except Exception as exc:
            log_delivery_error(
                exc, context=attempt_context, phase="build", delivery_status="failed"
            )
            if direct and transport == "file" and _is_file_read_error(exc):
                transport = "base64"
                logger.warning(
                    f"[GetPx] 图片传输方式切换: {context} from_transport=file "
                    "to_transport=base64 reason=file_read_error phase=build"
                )
                continue
            return DeliveryStatus.FAILED
        try:
            if direct:
                receipt = await event.bot.call_action(action, **params)
            else:
                await event.send(message)
        except Exception as exc:
            # 超时可能延迟出图，优先于路径错误分类，避免重复发送。
            status = DeliveryStatus.TIMED_OUT if _is_timeout(exc) else DeliveryStatus.UNKNOWN
            log_delivery_error(
                exc, context=attempt_context, phase="send", delivery_status=status.value,
                duration_ms=int((time.monotonic() - started) * 1000),
            )
            if status is DeliveryStatus.TIMED_OUT:
                hint = ""
                if onebot and _is_qq_receipt_timeout(exc):
                    hint = " QQ 发送回执超时，请核对协议端版本（见 #36）。"
                    if direct:
                        hint += "可在运行参数中试用 AstrBot 原生发图。"
                    diagnostics = getattr(plugin, "_onebot_diagnostics", None)
                    if diagnostics is not None:
                        diagnostics.check_version(event)
                logger.warning(
                    f"[GetPx] 发图超时停止重试: {attempt_context} "
                    f"delivery_status=timed_out retry=no{hint}"
                )
                return status
            if direct and transport == "file" and _is_file_read_error(exc):
                transport = "base64"
                logger.warning(
                    f"[GetPx] 图片传输方式切换: {context} from_transport=file "
                    "to_transport=base64 reason=file_read_error phase=send"
                )
                continue
            return DeliveryStatus.UNKNOWN
        status = DeliveryStatus.CONFIRMED
        message_id = receipt.get("message_id") if direct and isinstance(receipt, dict) else None
        if delivery_meta is not None and (
            (type(message_id) is int and message_id != 0)
            or (isinstance(message_id, str) and message_id.strip())
        ):
            delivery_meta["message_id"] = str(message_id).strip()
        if direct and transport == "file" and not (
            (type(message_id) is int and message_id != 0)
            or (isinstance(message_id, str) and message_id.strip())
        ):
            # 正常返回仍结算，但协议端可能只受理，保留文件读取窗口。
            status = DeliveryStatus.ACCEPTED
        logger.info(
            f"[GetPx] 作品发送调用成功: {attempt_context} delivery_status={status.value} duration_ms={int((time.monotonic() - started) * 1000)}"
        )
        return status


class DeliveryMixin:
    """提供发送失败时的用户友好提示。"""

    @staticmethod
    def _friendly_send_error(error: Exception) -> str:
        """生成友善的发送错误提示。"""
        error_str = str(error).lower()
        if isinstance(error, asyncio.TimeoutError) or "timeout" in error_str:
            return "图片上传超时，可能是图片太大或网络较慢，建议降低图片质量设置"
        if "cdn" in error_str or "upload" in error_str:
            return "图片上传到服务器失败，请稍后再试"
        if "network" in error_str or "connect" in error_str:
            return "网络连接异常，请检查网络后重试"
        return "发送失败，请稍后再试"
