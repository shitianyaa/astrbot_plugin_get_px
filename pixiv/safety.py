from __future__ import annotations

import unicodedata
from dataclasses import dataclass
import hashlib
import random
import re
from typing import Callable

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent

from .network import PROXY_ALL
from .query import MAX_IMAGE_COUNT
from .usage import usage_id


MATCH_MODES = ("宽松", "严格")


def normalize_safety_text(value: object) -> str:
    """保留词内分隔符，避免不同标签被合并为同一个词。"""
    return unicodedata.normalize("NFKC", str(value or "")).strip().casefold()


def normalize_terms(values: object) -> tuple[str, ...]:
    if not isinstance(values, (list, tuple)):
        raise ValueError("屏蔽关键词必须是列表")
    terms = {}
    for value in values:
        if not isinstance(value, str) or not value.strip() or len(value.strip()) > 64:
            raise ValueError("屏蔽关键词必须为 1–64 个字符")
        if any(ord(char) < 32 for char in value):
            raise ValueError("屏蔽关键词不能包含控制字符")
        terms.setdefault(normalize_safety_text(value), value.strip())
    return tuple(terms[key] for key in sorted(terms))


def normalize_illust_ids(values: object) -> tuple[str, ...]:
    if not isinstance(values, (list, tuple)):
        raise ValueError("作品黑名单必须是列表")
    ids = set()
    for value in values:
        if (
            not isinstance(value, str)
            or not value.strip().isascii()
            or not value.strip().isdigit()
            or int(value.strip()) <= 0
        ):
            raise ValueError("作品 ID 必须是正整数文本")
        ids.add(str(int(value.strip())))
    return tuple(sorted(ids, key=int))


@dataclass(frozen=True, slots=True)
class ContentSafetyPolicy:
    """一次请求的实际规则快照，不包含可切换的内置词或全局规则来源。"""

    general_only_enabled: bool = True
    match_mode: str = "宽松"
    custom_terms: tuple[str, ...] = ()
    blacklisted_illust_ids: tuple[str, ...] = ()

    def __post_init__(self):
        if (
            type(self.general_only_enabled) is not bool
            or self.match_mode not in MATCH_MODES
        ):
            raise ValueError("内容安全开关或匹配方式无效")
        object.__setattr__(self, "custom_terms", normalize_terms(self.custom_terms))
        object.__setattr__(
            self,
            "blacklisted_illust_ids",
            normalize_illust_ids(self.blacklisted_illust_ids),
        )

    def cache_identity(self) -> dict[str, object]:
        # 身份只取实际规则；相同规则的不同会话可以安全复用卡片。
        return {
            "general_only_enabled": self.general_only_enabled,
            "match_mode": self.match_mode,
            "terms": sorted(normalize_safety_text(term) for term in self.custom_terms),
            "blacklisted_illust_ids": list(self.blacklisted_illust_ids),
        }


STRICT_CONTENT_SAFETY_POLICY = ContentSafetyPolicy()


def match_safety_term(value: object, terms: set[str] | frozenset[str]) -> str:
    """查询词按完整词匹配；不将输入拆词或执行正则。"""
    text = normalize_safety_text(value)
    return text if text in terms else ""


def illustration_texts(illust: dict) -> list[str]:
    """只列作品标签及翻译标签，不读取简介。"""
    values = []
    for tag in illust.get("tags") or []:
        if isinstance(tag, dict):
            values.extend(
                (str(tag.get("name") or ""), str(tag.get("translated_name") or ""))
            )
    return values


def matched_illustration_term(illust: dict, policy: ContentSafetyPolicy) -> str:
    terms = {normalize_safety_text(term) for term in policy.custom_terms}
    for value in illustration_texts(illust):
        if matched := match_safety_term(value, terms):
            return matched
    if policy.match_mode == "严格":
        title = normalize_safety_text(illust.get("title"))
        return next(
            (
                term
                for term in sorted(terms, key=lambda term: (-len(term), term))
                if term in title
            ),
            "",
        )
    return ""


# ── 安全策略评估与过滤 ────────────────────────────────────────────────

LOG_PREFIX = "[GetPx]"

@dataclass(frozen=True)
class SearchOptionsSnapshot:
    """图片搜索、下载与发送选项快照（不依赖 main.py）。"""

    preferred_source: str = "Lolicon"
    pixiv_token_configured: bool = False
    pixiv_token_fingerprint: str = ""
    max_count: int = 5
    p_coin_cost: int = 20
    forward_threshold: int = 1
    image_quality: str = "original"
    auto_downgrade_original_mb: float = 10.0
    filter_manga: bool = True
    lolicon_exclude_ai: bool = True
    request_timeout: float = 30.0

@dataclass(frozen=True)
class RuntimeOptionsSnapshot:
    """运行期通用策略与传输选项快照（不依赖 main.py）。"""

    rate_limit_seconds: int = 3
    network_proxy_url: str = ""
    network_proxy_mode: str = PROXY_ALL
    onebot_use_framework_send: bool = False

def get_service(host: object, name: str) -> object:
    """优先读取宿主实时属性（兼容测试直接替换），缺失时回退到 services。"""
    if hasattr(host, name):
        return getattr(host, name)
    services = getattr(host, "services", None)
    return getattr(services, name, None) if services is not None else None

def _cfg_call(host: object, method: str, *args, default):
    fn = getattr(host, method, None)
    return fn(*args) if callable(fn) else default

def read_search_options(host: object):
    """读取宿主搜索选项快照，兼容鸭子类型测试替身。"""
    reader = getattr(host, "search_options", None)
    if callable(reader):
        return reader()
    token = _cfg_call(host, "_cfg_str", "pixiv_refresh_token", "", default="")
    fingerprint = hashlib.sha256(token.encode("utf-8")).hexdigest() if token else ""
    forward = _cfg_call(host, "_forward_threshold", default=None)
    if forward is None:
        forward = _cfg_call(
            host, "_cfg_int", "forward_threshold", 1, 0, MAX_IMAGE_COUNT, default=1
        )
    return SearchOptionsSnapshot(
        preferred_source=_cfg_call(
            host, "_cfg_str", "preferred_image_source", "Lolicon", default="Lolicon"
        ),
        pixiv_token_configured=bool(token),
        pixiv_token_fingerprint=fingerprint,
        max_count=_cfg_call(
            host, "_cfg_int", "max_count", 5, 1, MAX_IMAGE_COUNT, default=5
        ),
        p_coin_cost=_cfg_call(host, "_cfg_int", "p_coin_cost", 20, 0, 200, default=20),
        forward_threshold=forward,
        image_quality=_cfg_call(
            host, "_cfg_str", "image_quality", "original", default="original"
        ),
        auto_downgrade_original_mb=_cfg_call(
            host, "_cfg_float", "auto_downgrade_original_mb", 10.0, 0.0, 25.0, default=10.0
        ),
        filter_manga=_cfg_call(host, "_cfg_bool", "filter_manga", True, default=True),
        lolicon_exclude_ai=_cfg_call(
            host, "_cfg_bool", "lolicon_exclude_ai", True, default=True
        ),
        request_timeout=_cfg_call(
            host, "_cfg_float", "request_timeout", 30.0, 5.0, 120.0, default=30.0
        ),
    )

def read_runtime_options(host: object):
    """读取宿主运行选项快照，兼容鸭子类型测试替身。"""
    reader = getattr(host, "runtime_options", None)
    if callable(reader):
        return reader()
    return RuntimeOptionsSnapshot(
        rate_limit_seconds=_cfg_call(
            host, "_cfg_int", "rate_limit_seconds", 3, 0, 60, default=3
        ),
        network_proxy_url=_cfg_call(
            host, "_cfg_str", "network_proxy_url", "", default=""
        ),
        network_proxy_mode=_cfg_call(
            host, "_cfg_str", "network_proxy_mode", PROXY_ALL, default=PROXY_ALL
        ),
        onebot_use_framework_send=_cfg_call(
            host, "_cfg_bool", "onebot_use_framework_send", False, default=False
        ),
    )

async def resolve_content_safety_policy(
    host: object, event: AstrMessageEvent | None
) -> ContentSafetyPolicy:
    """解析内容安全策略；优先使用公开 safety_policy()，否则回退安全评估器。"""
    resolver = getattr(host, "safety_policy", None)
    if callable(resolver):
        return await resolver(event)
    return await PixivSafetyEvaluator(
        safety_service_getter=lambda: get_service(host, "safety_service")
    ).resolve_policy(event)

def event_scope(event: AstrMessageEvent) -> str:
    group_id = event.get_group_id()
    if group_id:
        return f"group:{group_id}"
    return f"private:{event.get_sender_id() or ''}"

def split_config_tags(value: object) -> list[str]:
    if not isinstance(value, str):
        return []
    return [
        tag.strip()
        for tag in re.split(r"[,\uFF0C、;\uFF1B\r\n]+", value)
        if tag.strip()
    ]

def blocked_query_term(
    query: str,
    policy: ContentSafetyPolicy = STRICT_CONTENT_SAFETY_POLICY,
) -> str:
    terms = {normalize_safety_text(term) for term in policy.custom_terms}
    normalized = normalize_safety_text(query)
    if policy.match_mode == "严格":
        return next((term for term in sorted(terms) if term in normalized), "")
    return match_safety_term(query, terms)

def illust_blacklist_ids(illust: dict, illust_id: str = "") -> set[str]:
    return {
        value
        for value in (
            str(illust_id or "").split(":", 1)[0],
            str(illust.get("id") or "").split(":", 1)[0],
            str(illust.get("pid") or ""),
        )
        if value
    }

def blacklist_reason_for_illust(
    illust: dict,
    illust_id: str = "",
    policy: ContentSafetyPolicy = STRICT_CONTENT_SAFETY_POLICY,
) -> str:
    illust_id = str(illust_id or illust.get("id") or "")
    if policy.general_only_enabled and int(illust.get("x_restrict", 0) or 0) != 0:
        return f"作品 {illust_id or '-'} 不符合内容安全要求"
    if matched_illustration_term(illust, policy):
        return f"作品 {illust_id or '-'} 命中屏蔽关键词"
    if illust_blacklist_ids(illust, illust_id).intersection(
        policy.blacklisted_illust_ids
    ):
        return f"作品 {illust_id} 已在黑名单中"
    return ""

def filter_manga(illusts: list[dict]) -> list[dict]:
    """Filter out every Pixiv manga item."""
    return [il for il in illusts if il.get("type") != "manga"]

def filter_blacklisted_illusts(
    illusts: list[dict],
    policy: ContentSafetyPolicy = STRICT_CONTENT_SAFETY_POLICY,
) -> list[dict]:
    if not illusts:
        return illusts
    blacklisted = set(policy.blacklisted_illust_ids)
    return [
        illust
        for illust in illusts
        if not illust_blacklist_ids(illust).intersection(blacklisted)
        and (
            not policy.general_only_enabled
            or int(illust.get("x_restrict", 0) or 0) == 0
        )
        and not matched_illustration_term(illust, policy)
    ]

class PixivSafetyEvaluator:
    """基于不可变 ContentSafetyPolicy 的内容过滤与去重认领器。"""

    def __init__(
        self,
        safety_service: object | None = None,
        image_index: object | None = None,
        *,
        safety_service_getter: Callable[[], object | None] | None = None,
        image_index_getter: Callable[[], object | None] | None = None,
    ) -> None:
        self._safety_service = safety_service
        self._image_index = image_index
        self._safety_service_getter = safety_service_getter
        self._image_index_getter = image_index_getter

    @property
    def safety_service(self) -> object | None:
        if self._safety_service_getter is not None:
            return self._safety_service_getter()
        return self._safety_service

    @property
    def image_index(self) -> object | None:
        if self._image_index_getter is not None:
            return self._image_index_getter()
        return self._image_index

    async def resolve_policy(
        self, event: AstrMessageEvent | None
    ) -> ContentSafetyPolicy:
        service = self.safety_service
        if service is None:
            raise RuntimeError("内容安全服务暂不可用")
        if event is None:
            return await service.global_policy()
        try:
            return await service.resolve(event.unified_msg_origin)
        except Exception as exc:
            logger.error(
                f"{LOG_PREFIX} 安全分组读取失败，本次请求已拒绝: "
                f"error_type={type(exc).__name__}"
            )
            raise RuntimeError("内容安全服务暂不可用") from exc

    @staticmethod
    def blocked_query_term(
        query: str,
        policy: ContentSafetyPolicy = STRICT_CONTENT_SAFETY_POLICY,
    ) -> str:
        return blocked_query_term(query, policy)

    @staticmethod
    def matched_safety_term(illust: dict, policy: ContentSafetyPolicy) -> str:
        return matched_illustration_term(illust, policy)

    @staticmethod
    def blacklist_reason_for_illust(
        illust: dict,
        illust_id: str = "",
        policy: ContentSafetyPolicy = STRICT_CONTENT_SAFETY_POLICY,
    ) -> str:
        return blacklist_reason_for_illust(illust, illust_id, policy)

    @staticmethod
    def filter_manga(illusts: list[dict]) -> list[dict]:
        return filter_manga(illusts)

    @staticmethod
    def filter_blacklisted_illusts(
        illusts: list[dict],
        policy: ContentSafetyPolicy = STRICT_CONTENT_SAFETY_POLICY,
    ) -> list[dict]:
        return filter_blacklisted_illusts(illusts, policy)

    async def pick_illusts(
        self,
        event: AstrMessageEvent,
        illusts: list[dict],
        pick_count: int,
        *,
        ordered: bool = False,
        allow_repeat: bool = False,
        owner: str = "",
    ) -> list[dict]:
        index = self.image_index
        if index is None:
            return illusts[:pick_count] if ordered else random.sample(illusts, pick_count)

        scope = event_scope(event)
        if ordered:
            # 顺序已由上游确定，历史与在途占用由下方原子认领检查。
            candidates = illusts
        else:
            try:
                used_ids = await index.get_used_illust_ids(scope)
            except Exception as e:
                logger.warning(
                    f"{LOG_PREFIX} 读取发图去重索引失败: "
                    f"error_type={type(e).__name__}"
                )
                return []
            fresh, repeated = [], []
            for item in illusts:
                bucket = repeated if usage_id(item.get("id")) in used_ids else fresh
                bucket.append(item)
            candidates = random.sample(fresh, len(fresh)) + random.sample(
                repeated, len(repeated)
            )
        chosen: list[dict] = []
        user_id = str(event.get_sender_id() or "")
        for illust in candidates:
            if len(chosen) >= pick_count:
                break
            illust_id = str(illust.get("id") or "")
            if not illust_id:
                continue
            try:
                claimed = await index.claim_usage(
                    scope=scope,
                    illust_id=illust_id,
                    feature="normal_pending",
                    user_id=user_id,
                    ignore_history=allow_repeat,
                    owner=owner,
                )
            except Exception as exc:
                logger.warning(
                    f"{LOG_PREFIX} 图片占用失败: error_type={type(exc).__name__}"
                )
                return chosen
            if claimed:
                chosen.append(illust)
        return chosen
