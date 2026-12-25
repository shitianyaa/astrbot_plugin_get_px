from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import json
import time
from typing import Any

import aiohttp
from astrbot.api import logger

from .network import create_http_session, normalize_proxy_url
from .query import (
    ArtworkQuery,
    QueryError,
    parse_continuation,
    positive_id,
    validate_continuation,
)


@dataclass
class PixivPage:
    items: list[dict]
    next_params: dict | None = None


@dataclass
class SourceRequest:
    """普通抽图的一次请求选定来源后，沿真实游标续查；Lolicon仅有限重抽。"""

    source: str = ""
    next_params: dict | None = None
    exhausted: bool = False
    retried_first_page: bool = False


LOG_PREFIX = "[GetPx]"

# Pixiv access_token 有效期约 3600 秒，提前 10 分钟刷新避免临界过期
TOKEN_REFRESH_INTERVAL_SECONDS = 3000.0


def _is_missing_illust_error(exc: Exception) -> bool:
    for attr in ("status", "status_code", "code"):
        value = getattr(exc, attr, None)
        if value == 404 or str(value) == "404":
            return True
    message = str(exc).casefold()
    return "404" in message or "not found" in message or "not_found" in message


@dataclass
class PixivClient:
    refresh_token: str
    request_timeout: float = 30.0
    close_timeout: float = 5.0
    proxy_url: str = field(default="", repr=False)

    _api: object = field(default=None, repr=False)
    _cached_token: str = field(default="", repr=False)
    _expires_at: float = field(default=0.0, repr=False)
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)
    _idle: asyncio.Condition = field(init=False, repr=False)
    _active_calls: int = field(default=0, repr=False)
    _closed: bool = field(default=False, repr=False)

    def __post_init__(self) -> None:
        self.proxy_url = normalize_proxy_url(self.proxy_url)
        self._idle = asyncio.Condition(self._lock)

    async def ensure_logged_in(self):
        async with self._lock:
            await self._ensure_logged_in_locked()

    async def _ensure_logged_in_locked(self) -> None:
        if self._closed:
            raise RuntimeError("Pixiv 客户端已关闭")
        now = time.monotonic()
        if (
            self._api is not None
            and self._cached_token == self.refresh_token
            and now < self._expires_at
        ):
            return

        try:
            from pixivpy_async import AppPixivAPI
        except ImportError:
            raise RuntimeError(
                "未安装 pixivpy-async，请运行: pip install pixivpy-async"
            )

        api = AppPixivAPI(proxy=self.proxy_url or None, env=False)
        try:
            await self._wait_for(
                api.login(refresh_token=self.refresh_token),
                operation="登录",
            )
        except BaseException:
            await self._close_api(api)
            raise

        self._api = api
        self._cached_token = self.refresh_token
        self._expires_at = now + TOKEN_REFRESH_INTERVAL_SECONDS
        logger.info(f"{LOG_PREFIX} Pixiv 登录成功")

    async def _acquire_api(self):
        async with self._lock:
            await self._ensure_logged_in_locked()
            self._active_calls += 1
            return self._api

    async def _release_api(self) -> None:
        async with self._lock:
            self._active_calls -= 1
            if self._active_calls == 0:
                self._idle.notify_all()

    @property
    def api(self):
        return self._api

    async def _wait_for(self, awaitable, *, operation: str):
        try:
            return await asyncio.wait_for(awaitable, timeout=self.request_timeout)
        except asyncio.TimeoutError as exc:
            raise TimeoutError(f"Pixiv {operation}超时") from exc

    async def illust_detail(self, illust_id: int) -> dict | None:
        api = await self._acquire_api()
        try:
            resp = await self._wait_for(
                api.illust_detail(illust_id),
                operation="作品详情请求",
            )
            return resp.get("illust")
        except Exception as e:
            if _is_missing_illust_error(e):
                return None
            raise
        finally:
            await self._release_api()

    async def query_page(self, query: ArtworkQuery, continuation: dict | None = None) -> PixivPage:
        routes = {
            "search": ("search_illust", {"word": query.tag, "search_target": query.search_target,
                       "sort": query.sort, "start_date": query.start_date, "end_date": query.end_date}),
            "recommended": ("illust_recommended", {}),
            "ranking": ("illust_ranking", {"mode": query.ranking_mode, "date": query.date}),
            "author": ("user_illusts", {"user_id": query.user_id, "type": "illust"}),
            "related": ("illust_related", {"illust_id": query.illust_id}),
        }
        name, params = routes[query.mode]
        return await self._public_page(name, params, continuation)

    async def users_page(self, word: str, continuation: dict | None = None) -> PixivPage:
        return await self._public_page("search_user", {"word": word}, continuation, field="user_previews")

    async def _public_page(self, name, params, continuation, *, field="illusts") -> PixivPage:
        if continuation is not None:
            try:
                continuation = validate_continuation(name, continuation)
            except ValueError as exc:
                raise QueryError("invalid_request", "分页参数与接口不匹配。") from exc
        api = await self._acquire_api()
        try:
            method, endpoint = getattr(api.api, "illust_recommended_auth" if name == "illust_recommended" else name)
            if name == "illust_related" and continuation and "viewed" in continuation:
                # SDK 的关联方法未暴露 viewed；仍只请求固定关联接口。
                query_params = dict(params, filter="for_ios")
                for key, value in continuation.items():
                    if isinstance(value, list):
                        query_params.update({f"{key}[{index}]": item for index, item in enumerate(value)})
                    else:
                        query_params[key] = value
                request = api.requests_(method=method, url=endpoint, params=query_params)
            else:
                request = getattr(api, name)(**params, **(continuation or {}))
            response = await self._wait_for(
                request, operation="公开查询"
            )
            if not isinstance(response, dict) or response.get("error") or not isinstance(response.get(field), list):
                raise QueryError("upstream_error", "Pixiv 查询失败或响应结构无效。")
            if any(not isinstance(item, dict) for item in response[field]):
                raise QueryError("upstream_error", "Pixiv 候选结构无效。")
            return PixivPage(response[field], parse_continuation(response.get("next_url"), endpoint, name))
        finally:
            await self._release_api()

    async def public_detail(self, illust_id: int) -> dict | None:
        """新查询入口不把认证或上游错误当作作品不存在。"""
        api = await self._acquire_api()
        try:
            response = await self._wait_for(api.illust_detail(illust_id), operation="作品公开查询")
            error = response.get("error") if isinstance(response, dict) else None
            if isinstance(error, dict) and str(error.get("message", "")).strip().casefold().replace("_", " ") == "illust not found":
                return None
            if not isinstance(response, dict) or response.get("error") or "illust" not in response:
                raise QueryError("upstream_error", "Pixiv 作品查询失败。")
            item = response.get("illust")
            if item is not None and (not isinstance(item, dict) or str(item.get("id")) != str(illust_id)):
                raise QueryError("upstream_error", "Pixiv 作品详情结构无效。")
            return item
        except Exception as exc:
            if _is_missing_illust_error(exc):
                return None
            raise
        finally:
            await self._release_api()

    async def public_user(self, user_id: int) -> dict:
        api = await self._acquire_api()
        try:
            response = await self._wait_for(api.user_detail(user_id), operation="作者公开查询")
            if (not isinstance(response, dict) or response.get("error")
                    or not isinstance(response.get("user"), dict)
                    or str(response["user"].get("id")) != str(user_id)):
                raise QueryError("upstream_error", "Pixiv 作者查询失败或响应结构无效。")
            return response["user"]
        finally:
            await self._release_api()

    async def close(self):
        async with self._lock:
            self._closed = True
            try:
                await asyncio.wait_for(
                    self._wait_until_idle_locked(), timeout=self.close_timeout
                )
            except asyncio.TimeoutError:
                logger.warning(
                    f"{LOG_PREFIX} Pixiv 客户端关闭等待超时: "
                    f"active_calls={self._active_calls}"
                )
            api = self._api
            self._api = None
        await self._close_api(api)

    async def _wait_until_idle_locked(self) -> None:
        while self._active_calls:
            await self._idle.wait()

    async def _close_api(self, api) -> None:
        if api is None:
            return
        close = getattr(api, "close", None)
        if callable(close):
            try:
                result = close()
                if asyncio.iscoroutine(result):
                    await asyncio.wait_for(result, timeout=self.close_timeout)
            except Exception as exc:
                logger.warning(
                    f"{LOG_PREFIX} 关闭 Pixiv API 会话失败: "
                    f"error_type={type(exc).__name__}"
                )


# ── Lolicon 客户端 ────────────────────────────────────────────────────

DEFAULT_API_URL = "https://api.lolicon.app/setu/v2"
IMAGE_SIZES = ("original", "regular", "small", "thumb", "mini")

@dataclass
class LoliconClient:
    """Small async client for the Lolicon setu API."""

    exclude_ai: bool = True
    request_timeout: float = 30.0
    proxy_url: str = field(default="", repr=False)
    _session: aiohttp.ClientSession | None = field(default=None, repr=False)
    _closed: bool = field(default=False, repr=False)

    def __post_init__(self) -> None:
        self.proxy_url = normalize_proxy_url(self.proxy_url)

    @property
    def available(self) -> bool:
        return not self._closed

    def _ensure_session(self) -> aiohttp.ClientSession:
        if self._closed:
            raise RuntimeError("Lolicon 客户端已关闭")
        if self._session is None or self._session.closed:
            self._session = create_http_session(self.proxy_url)
        return self._session

    async def fetch(
        self,
        *,
        tag: str = "",
        count: int = 20,
        aspect_ratio: str = "",
        r18: int = 0,
    ) -> list[dict[str, Any]]:
        if not self.available:
            raise RuntimeError("Lolicon 客户端已关闭")
        if type(r18) is not int or r18 not in (0, 2):
            raise ValueError("r18 must be 0 or 2")
        params: list[tuple[str, str]] = [
            ("r18", str(r18)),
            ("num", str(max(1, min(int(count), 20)))),
            ("excludeAI", "true" if self.exclude_ai else "false"),
        ]
        params.extend(("size", size) for size in IMAGE_SIZES)
        terms = tag.split()
        if len(terms) > 3:
            raise ValueError("Lolicon AND 搜索最多支持三个条件，不能丢弃条件")
        params.extend(("tag", term) for term in terms)
        if aspect_ratio:
            params.append(("aspectRatio", aspect_ratio))

        session = self._ensure_session()
        timeout = aiohttp.ClientTimeout(total=self.request_timeout)
        async with session.get(DEFAULT_API_URL, params=params, timeout=timeout) as resp:
            if resp.status != 200:
                raise RuntimeError(f"Lolicon API HTTP {resp.status}")
            payload = await resp.json(content_type=None)
        if not isinstance(payload, dict):
            raise RuntimeError("Lolicon API 返回格式无效")
        if payload.get("error"):
            raise RuntimeError(str(payload["error"]))
        return [self._normalize(item) for item in payload.get("data") or []]

    async def search(
        self,
        tag: str,
        *,
        count: int = 20,
        aspect_ratio: str = "",
        r18: int = 0,
    ) -> list[dict[str, Any]]:
        return await self.fetch(
            tag=tag, count=count, aspect_ratio=aspect_ratio, r18=r18
        )

    async def random(
        self, *, count: int = 20, aspect_ratio: str = "", r18: int = 0
    ) -> list[dict[str, Any]]:
        return await self.fetch(count=count, aspect_ratio=aspect_ratio, r18=r18)

    @staticmethod
    def _normalize(item: dict[str, Any]) -> dict[str, Any]:
        urls = item.get("urls") or {}
        pid = str(item.get("pid") or "")
        page = int(item.get("p") or 0)
        page_id = f"{pid}:{page}" if pid else ""
        tags = item.get("tags") or []
        return {
            "id": page_id,
            "pid": pid,
            "page": page,
            "title": str(item.get("title") or "无标题"),
            "user": {
                "id": str(item.get("uid") or ""),
                "name": str(item.get("author") or ""),
            },
            "x_restrict": 1 if item.get("r18") else 0,
            "width": item.get("width") or 0,
            "height": item.get("height") or 0,
            "tags": [{"name": str(tag)} for tag in tags],
            "ai_type": item.get("aiType", 0),
            "type": "illust",
            "meta_single_page": {
                "original_image_url": str(urls.get("original") or ""),
            },
            "image_urls": {
                "large": str(urls.get("regular") or ""),
                "medium": str(urls.get("small") or ""),
                "square_medium": str(urls.get("thumb") or urls.get("mini") or ""),
            },
            "_source": "lolicon",
        }

    async def close(self) -> None:
        self._closed = True
        session, self._session = self._session, None
        if session is not None and not session.closed:
            try:
                await session.close()
            except Exception as exc:
                logger.warning(
                    f"{LOG_PREFIX} Lolicon 客户端关闭失败: "
                    f"error_type={type(exc).__name__}"
                )


# ── 公开作品热度客户端 ────────────────────────────────────────────────

STATS_TIMEOUT = 3.0
MAX_STATS_BYTES = 256 * 1024
STAT_FIELDS = {
    "likeCount": "total_likes",
    "bookmarkCount": "total_bookmarks",
    "viewCount": "total_view",
}

@dataclass
class ArtworkStatsClient:
    proxy_url: str = field(default="", repr=False)
    _session: aiohttp.ClientSession | None = field(default=None, repr=False)
    _closed: bool = field(default=False, repr=False)
    _semaphore: asyncio.Semaphore = field(
        default_factory=lambda: asyncio.Semaphore(3), repr=False
    )

    def __post_init__(self) -> None:
        self.proxy_url = normalize_proxy_url(self.proxy_url)

    def _ensure_session(self) -> aiohttp.ClientSession:
        if self._closed:
            raise RuntimeError("作品热度客户端已关闭")
        if self._session is None or self._session.closed:
            self._session = create_http_session(
                self.proxy_url,
                headers={"User-Agent": "Mozilla/5.0", "Referer": "https://www.pixiv.net/"},
                cookie_jar=aiohttp.DummyCookieJar(),
            )
        return self._session

    async def fetch(self, illust_id: str) -> dict:
        identity = positive_id(illust_id)
        session = self._ensure_session()
        async with session.get(
            f"https://www.pixiv.net/ajax/illust/{identity}",
            allow_redirects=False,
            timeout=aiohttp.ClientTimeout(total=STATS_TIMEOUT),
        ) as response:
            if response.status != 200:
                raise ValueError("作品热度请求失败")
            data = bytearray()
            async for chunk in response.content.iter_chunked(16 * 1024):
                data.extend(chunk)
                if len(data) > MAX_STATS_BYTES:
                    raise ValueError("作品热度响应超限")
            payload = json.loads(data)
        body = payload.get("body") if isinstance(payload, dict) else None
        if (
            not isinstance(payload, dict)
            or payload.get("error") is not False
            or not isinstance(body, dict)
            or str(body.get("illustId")) != str(identity)
        ):
            raise ValueError("作品热度响应无效")
        return {
            target: body[source]
            for source, target in STAT_FIELDS.items()
            if type(body.get(source)) is int and body[source] >= 0
        }

    async def enrich(self, records: list[dict]) -> None:
        by_id: dict[str, list[dict]] = {}
        for record in records:
            by_id.setdefault(record["id"], []).append(record)

        async def update(identity, targets):
            async with self._semaphore:
                try:
                    stats = await self.fetch(identity)
                except Exception as exc:
                    logger.warning(
                        f"[GetPx] 作品热度补查失败: error_type={type(exc).__name__}"
                    )
                    return
                for target in targets:
                    target.update(stats)

        await asyncio.gather(*(update(key, value) for key, value in by_id.items()))

    async def close(self) -> None:
        self._closed = True
        session, self._session = self._session, None
        if session is not None and not session.closed:
            await session.close()
