"""有界公开作品流，供只读查询和共享发图流程使用。"""

from __future__ import annotations

from dataclasses import dataclass, field, replace

from astrbot.api import logger

from .client import PixivPage
from .safety import (
    blocked_query_term,
    filter_blacklisted_illusts,
    filter_manga,
    get_service,
    read_search_options,
)
from .query import ArtworkQuery, ArtworkTarget, ImageSelection, QueryError


_GENERIC_SIMILARITY_TAGS = frozenset(
    {
        "女の子",
        "オリジナル",
        "イラスト",
        "r-15",
        "r-18",
        "aiイラスト",
        "ai生成",
        "ai",
        "girl",
        "original",
        "illustration",
        "digital",
        "fanart",
        "anime",
        "cute",
        "wallpaper",
        "壁紙",
    }
)


def source_order(plugin, pinned: str = "") -> tuple[str, ...]:
    """自动取源按首选顺序尝试，续页沿用已选来源。"""
    if pinned:
        return (pinned,)
    preferred = str(read_search_options(plugin).preferred_source or "Lolicon").lower()
    if preferred == "pixiv":
        return ("pixiv", "lolicon")
    if preferred != "lolicon":
        logger.warning("[GetPx] 首选图片源配置无效，使用默认顺序: preferred_source=lolicon")
    return ("lolicon", "pixiv")


def _extract_similarity_tags(item: dict) -> set[str]:
    tags: set[str] = set()
    for tag in item.get("tags") or []:
        if isinstance(tag, dict):
            for key in ("name", "translated_name"):
                val = str(tag.get(key) or "").strip().casefold()
                if val:
                    tags.add(val)
        elif isinstance(tag, str) and tag.strip():
            tags.add(tag.strip().casefold())
    return tags


def _tag_similarity_score(item: dict, seed_tags: set[str]) -> float:
    if not seed_tags:
        return 0.0
    overlap = _extract_similarity_tags(item) & seed_tags
    return sum(0.25 if tag in _GENERIC_SIMILARITY_TAGS else 1.0 for tag in overlap)


def _build_single_page_item(original: dict, target: ArtworkTarget) -> dict | None:
    pages = original.get("meta_pages") or []
    if target.page > (len(pages) if pages else 1):
        return None
    item = dict(
        original,
        id=target.key,
        pid=str(target.illust_id),
        _page=target.page,
    )
    if pages:
        page_data = pages[target.page - 1]
        urls = dict(page_data.get("image_urls") or {})
        item.update(
            image_urls=urls,
            meta_pages=[pages[target.page - 1]],
            meta_single_page={"original_image_url": urls.get("original", "")},
        )
        if target.page > 1:
            item.update(
                width=page_data.get("width"),
                height=page_data.get("height"),
            )
    return item


def artwork_record(item: dict) -> dict:
    identity = str(item.get("pid") or item.get("id") or "").partition(":")[0]
    result = {
        "id": identity,
        "title": str(item.get("title") or ""),
        "author": user_record(item.get("user") or {}),
        "tags": [
            str(t.get("name") or "")
            for t in item.get("tags") or []
            if isinstance(t, dict)
        ],
        "width": item.get("width", 0),
        "height": item.get("height", 0),
        "type": item.get("type", "illust"),
        "url": f"https://www.pixiv.net/artworks/{identity}",
    }
    if "_page" in item:
        result["page"] = item["_page"]
    elif item.get("_source") == "lolicon":
        result["page"] = item["page"] + 1
    if type(item.get("page_count")) is int and item["page_count"] > 0:
        result["page_count"] = item["page_count"]
    for key in ("total_view", "total_bookmarks", "create_date"):
        if key in item:
            result[key] = item[key]
    return result


def user_record(user: dict) -> dict:
    identity = str(user.get("id") or "")
    return {
        "id": identity,
        "name": str(user.get("name") or ""),
        "account": str(user.get("account") or ""),
        "url": f"https://www.pixiv.net/users/{identity}",
    }


@dataclass
class CandidateStream:
    plugin: object
    event: object
    query: ArtworkQuery
    policy: object
    selection: ImageSelection = field(default_factory=ImageSelection)
    delivery: bool = False
    continuation: dict | None = None
    started: bool = False
    exhausted: bool = False
    sampled: bool = False
    raw_count: int = 0
    filtered_count: int = 0
    target_results: list[dict] = field(default_factory=list)
    _seed_initialized: bool = False
    _seed_tags: set[str] = field(default_factory=set)
    _seed_other_pages: list[dict] = field(default_factory=list)

    def clone(self) -> CandidateStream:
        """复制流及所有可变容器，避免超时重试污染已发出的游标状态。"""
        return replace(
            self,
            target_results=list(self.target_results),
            _seed_tags=set(self._seed_tags),
            _seed_other_pages=list(self._seed_other_pages),
        )

    def _init_clients(self) -> None:
        initializer = getattr(self.plugin, "init_client", None) or getattr(
            self.plugin, "_init_client", None
        )
        if callable(initializer):
            initializer()

    def client(self):
        if get_service(self.plugin, "client") is None:
            self._init_clients()
        client = get_service(self.plugin, "client")
        if client is None:
            raise QueryError(
                "authentication_required", "此模式需要配置可用的 Pixiv 账号认证。"
            )
        return client

    async def filter(self, items: list[dict], *, dimensions: bool = True) -> list[dict]:
        candidates = items
        if read_search_options(self.plugin).filter_manga:
            candidates = filter_manga(candidates)
        candidates = filter_blacklisted_illusts(candidates, self.policy)
        return [
            item
            for item in candidates
            if item.get("type") != "ugoira"
            and item.get("visible") is not False
            and item.get("restrict", 0) in (0, "0", None)
            and (
                not dimensions
                or (self.delivery and item.get("_page", 1) > 1)
                or self.selection.matches_dimensions(
                    item.get("width"), item.get("height")
                )
            )
        ]

    async def _targets(self) -> PixivPage:
        items, details = [], {}
        for target in self.query.targets:
            if target.illust_id not in details:
                details[target.illust_id] = await self.client().public_detail(
                    target.illust_id
                )
            original = details[target.illust_id]
            status = "not_found"
            if original:
                if not await self.filter([original], dimensions=False):
                    status = "filtered"
                    self.filtered_count += 1
                else:
                    # 作品宽高描述首张；其他页面在 _build_single_page_item 中不沿用首张宽高。
                    item = _build_single_page_item(original, target)
                    if item is None:
                        status = "page_unavailable"
                    else:
                        items.append(item)
                        status = "candidate"
            self.target_results.append(target.summary(status))
        return PixivPage(items)

    async def _auto(self) -> PixivPage:
        sources = source_order(self.plugin)
        if (
            get_service(self.plugin, "lolicon_client") is None
            and get_service(self.plugin, "client") is None
        ):
            self._init_clients()
        failed = False
        for source in sources:
            client = get_service(
                self.plugin, "client" if source == "pixiv" else "lolicon_client"
            )
            if client is None or (source == "lolicon" and not client.available):
                continue
            try:
                if source == "pixiv":
                    query = replace(
                        self.query, mode="search" if self.query.tag else "recommended"
                    )
                    page = await client.query_page(query, self.continuation)
                else:
                    method = client.search if self.query.tag else client.random
                    args = (self.query.tag,) if self.query.tag else ()
                    page = PixivPage(
                        await method(
                            *args,
                            count=20,
                            r18=0 if self.policy.general_only_enabled else 2,
                        )
                    )
                self.sampled = source == "lolicon"
                if page.items:
                    # 首次确定来源后，续查固定该来源，不能跨源冒充下一页。
                    if source == "pixiv":
                        self.query = replace(
                            self.query,
                            mode="search" if self.query.tag else "recommended",
                        )
                    return page
            except Exception as exc:
                failed = True
                logger.warning(
                    f"[GetPx] 公开查询图片源失败: source={source} error_type={type(exc).__name__}"
                )
        if failed:
            raise QueryError("upstream_error", "可用图片源请求失败，未获取到候选。")
        return PixivPage([])

    async def _init_author_seed(self) -> None:
        if self._seed_initialized or self.query.mode != "author" or self.query.seed_artwork is None:
            return
        self._seed_initialized = True
        seed = await self.client().public_detail(self.query.seed_artwork)
        if seed is None or not await self.filter([seed], dimensions=False):
            raise QueryError("filtered", "种子作品不可用或未通过当前过滤。")
        raw_uid = (seed.get("user") or {}).get("id")
        if raw_uid is None or not str(raw_uid).isdigit():
            raise QueryError("upstream_error", "无法从种子作品获取作者信息。")
        seed_uid = int(raw_uid)
        if self.query.user_id is not None and self.query.user_id != seed_uid:
            raise QueryError("invalid_request", "指定作者与种子作品作者不一致。")
        if self.query.user_id is None:
            self.query = replace(self.query, user_id=seed_uid)
        self._seed_tags = _extract_similarity_tags(seed)
        if self.query.prefer_same_artwork_pages:
            pages = seed.get("meta_pages") or []
            total_pages = len(pages) if pages else int(seed.get("page_count") or 1)
            if total_pages > 1:
                for page_num in range(1, total_pages + 1):
                    if page_num == self.query.seed_page:
                        continue
                    target = ArtworkTarget(self.query.seed_artwork, page_num)
                    built = _build_single_page_item(seed, target)
                    if built is not None:
                        self._seed_other_pages.append(built)

    async def next_batch(self) -> list[dict]:
        if self.exhausted:
            return []
        if self.query.tag and blocked_query_term(self.query.tag, self.policy):
            raise QueryError("filtered", "关键词不符合当前内容安全要求。")
        if self.query.mode == "related" and not self.started:
            seed = await self.client().public_detail(self.query.illust_id)
            if seed is None or not await self.filter([seed], dimensions=False):
                raise QueryError("filtered", "关联作品的种子不可用或未通过当前过滤。")
        if self.query.mode == "author" and self.query.seed_artwork is not None:
            await self._init_author_seed()
            if self._seed_other_pages:
                batch = list(self._seed_other_pages)
                self._seed_other_pages.clear()
                self.raw_count += len(batch)
                filtered = await self.filter(batch)
                self.filtered_count += len(batch) - len(filtered)
                if filtered:
                    return filtered
        if self.query.mode == "artwork":
            page = await self._targets()
        elif self.query.mode == "auto":
            page = await self._auto()
        else:
            page = await self.client().query_page(self.query, self.continuation)
        if (
            self.started
            and page.next_params is not None
            and page.next_params == self.continuation
        ):
            raise QueryError("upstream_error", "图片源重复返回相同续页位置。")
        self.started = True
        self.continuation = page.next_params
        self.exhausted = page.next_params is None
        items = list(page.items)
        if self.query.mode == "author" and self.query.seed_artwork is not None:
            seed_str = str(self.query.seed_artwork)
            items = [
                item
                for item in items
                if str(item.get("pid") or item.get("id") or "").partition(":")[0] != seed_str
            ]
        self.raw_count += len(items)
        filtered = await self.filter(items)
        if self.query.mode == "author" and self._seed_tags and len(filtered) > 1:
            filtered = sorted(
                filtered,
                key=lambda item: _tag_similarity_score(item, self._seed_tags),
                reverse=True,
            )
        rejected = {str(item.get("id")) for item in items} - {
            str(item.get("id")) for item in filtered
        }
        for target in self.target_results:
            if ArtworkTarget(int(target["id"]), target["page"]).key in rejected:
                target["status"] = "filtered"
        self.filtered_count += len(items) - len(filtered)
        return filtered
