"""模型公开查询的输入边界；不接受任意网络地址或账号凭据。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
import math
import re
from urllib.parse import parse_qs, urlsplit

from PIL import Image

from .downloader import MAX_DOWNLOAD_BYTES

MODES = ("auto", "search", "recommended", "ranking", "author", "related", "artwork")
RANKINGS = (
    "day",
    "week",
    "month",
    "week_rookie",
    "week_original",
    "day_male",
    "day_female",
)
SEARCH_TARGETS = ("partial_match_for_tags", "exact_match_for_tags", "title_and_caption")
QUERY_KEYS = frozenset(
    {
        "mode",
        "tag",
        "search_target",
        "sort",
        "start_date",
        "end_date",
        "ranking_mode",
        "date",
        "user_id",
        "illust_id",
        "targets",
        "seed_artwork",
        "seed_page",
        "prefer_same_artwork_pages",
    }
)


class QueryError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def positive_id(value: object, *, artwork: bool = False) -> int:
    if type(value) is int and value > 0:
        return value
    if isinstance(value, str):
        if artwork and value.startswith("https://"):
            try:
                parsed = urlsplit(value)
            except ValueError as exc:
                raise QueryError("invalid_request", "需要正整数 ID 或标准 Pixiv 作品链接。") from exc
            match = re.fullmatch(
                r"/(?:[a-z]{2}/)?artworks/([1-9][0-9]*)/?", parsed.path
            )
            if (
                parsed.netloc in ("www.pixiv.net", "pixiv.net")
                and match
                and not parsed.query
                and not parsed.fragment
            ):
                return int(match[1])
        if re.fullmatch(r"[1-9][0-9]{0,19}", value):
            return int(value)
    raise QueryError("invalid_request", "需要正整数 ID 或标准 Pixiv 作品链接。")


@dataclass(frozen=True)
class ArtworkTarget:
    illust_id: int
    page: int = 1

    @property
    def key(self) -> str:
        return (
            str(self.illust_id)
            if self.page == 1
            else f"{self.illust_id}:{self.page - 1}"
        )

    def summary(self, status: str) -> dict:
        return {"id": str(self.illust_id), "page": self.page, "status": status}


@dataclass(frozen=True)
class ArtworkQuery:
    mode: str = "auto"
    tag: str = ""
    search_target: str = "partial_match_for_tags"
    sort: str = "date_desc"
    start_date: str | None = None
    end_date: str | None = None
    ranking_mode: str = "day"
    date: str | None = None
    user_id: int | None = None
    illust_id: int | None = None
    targets: tuple[ArtworkTarget, ...] = ()
    seed_artwork: int | None = None
    seed_page: int = 1
    prefer_same_artwork_pages: bool = True

    @classmethod
    def from_args(cls, args: dict) -> ArtworkQuery:
        values = {key: value for key, value in args.items() if key in QUERY_KEYS}
        mode = values.get("mode", "auto")
        if not isinstance(mode, str) or mode not in MODES:
            raise QueryError("invalid_request", "取图模式无效。")
        allowed = {
            "auto": {"tag"},
            "search": {"tag", "search_target", "sort", "start_date", "end_date"},
            "ranking": {"ranking_mode", "date"},
            "author": {"user_id", "seed_artwork", "seed_page", "prefer_same_artwork_pages"},
            "related": {"illust_id"},
            "artwork": {"targets"},
            "recommended": set(),
        }[mode]
        if set(values) - allowed - {"mode"}:
            raise QueryError("invalid_request", "参数与取图模式不匹配。")
        tag = values.get("tag", "")
        if not isinstance(tag, str) or len(tag) > 48 or any(ord(c) < 32 for c in tag):
            raise QueryError(
                "invalid_request", "标签必须为不含控制字符的短文本，最多48字符。"
            )
        values["tag"] = tag.strip()
        if mode == "search" and not tag.strip():
            raise QueryError("invalid_request", "搜索模式需要非空关键词。")
        if values.get("search_target", SEARCH_TARGETS[0]) not in SEARCH_TARGETS:
            raise QueryError("invalid_request", "搜索匹配方式无效。")
        if values.get("sort", "date_desc") not in ("date_desc", "date_asc"):
            raise QueryError("invalid_request", "只支持最新或最早排序。")
        if values.get("ranking_mode", "day") not in RANKINGS:
            raise QueryError("invalid_request", "榜单类型无效。")
        for key in ("start_date", "end_date", "date"):
            if key in values:
                value = values[key]
                if not isinstance(value, str) or not re.fullmatch(
                    r"\d{4}-\d{2}-\d{2}", value
                ):
                    raise QueryError("invalid_request", "日期需为 YYYY-MM-DD。")
                try:
                    date.fromisoformat(value)
                except ValueError as exc:
                    raise QueryError("invalid_request", "日期不存在。") from exc
        if values.get("start_date", "") > values.get("end_date", "9999-12-31"):
            raise QueryError("invalid_request", "开始日期不能晚于结束日期。")
        if mode == "author":
            if "user_id" not in values and "seed_artwork" not in values:
                raise QueryError("invalid_request", "作者模式需要提供 user_id 或 seed_artwork。")
            if "user_id" in values:
                values["user_id"] = positive_id(values.get("user_id"), artwork=False)
            if "seed_artwork" in values:
                values["seed_artwork"] = positive_id(values.get("seed_artwork"), artwork=True)
            elif "seed_page" in values or "prefer_same_artwork_pages" in values:
                raise QueryError("invalid_request", "seed_page 和 prefer_same_artwork_pages 需搭配 seed_artwork 使用。")
            if "seed_page" in values:
                page = values["seed_page"]
                if type(page) is not int or page < 1:
                    raise QueryError("invalid_request", "seed_page 必须为大于等于 1 的正整数。")
            if "prefer_same_artwork_pages" in values:
                if type(values["prefer_same_artwork_pages"]) is not bool:
                    raise QueryError("invalid_request", "prefer_same_artwork_pages 必须为布尔值。")
        elif mode == "related":
            values["illust_id"] = positive_id(values.get("illust_id"), artwork=True)
        if mode == "artwork":
            raw = values.get("targets")
            if not isinstance(raw, list) or not 1 <= len(raw) <= 20:
                raise QueryError("invalid_request", "指定作品列表需要1至20项目标。")
            targets = []
            for item in raw:
                if not isinstance(item, dict) or set(item) - {"artwork", "page"}:
                    raise QueryError(
                        "invalid_request", "作品目标只接受 artwork 和 page。"
                    )
                page = item.get("page", 1)
                if type(page) is not int or page < 1:
                    raise QueryError("invalid_request", "作品页码从1开始。")
                target = ArtworkTarget(
                    positive_id(item.get("artwork"), artwork=True), page
                )
                if target not in targets:
                    targets.append(target)
            values["targets"] = tuple(targets)
        return cls(**values)


# ── 共享常量 ──────────────────────────────────────────────────────────

AIOCQHTTP_PLATFORM = "aiocqhttp"
MAX_IMAGE_COUNT = 20


# ── 分页续查参数校验 ──────────────────────────────────────────────────

_EXTRA_FIELDS = {
    "illust_recommended": {
        "max_bookmark_id_for_recommend": "cursor",
        "min_bookmark_id_for_recent_illust": "cursor",
        "viewed": "ids",
        "bookmark_illust_ids": "ids",
        "include_ranking_label": "bool",
        "include_ranking_illusts": "bool",
        "include_privacy_policy": "bool",
    },
    "illust_related": {"seed_illust_ids": "ids", "viewed": "ids"},
}

def _fields(method: str) -> dict[str, str]:
    return {"offset": "integer", **_EXTRA_FIELDS.get(method, {})}

def _integer(value: object) -> int:
    if type(value) is int and 0 <= value < 10**20:
        return value
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,20}", value):
        return int(value)
    raise ValueError("分页整数无效")

def validate_continuation(method: str, params: object) -> dict:
    """归一化字段类型；推荐书签位置是有界游标，不假定都是作品整数ID。"""
    fields = _fields(method)
    if not isinstance(params, dict) or not params or set(params) - fields.keys():
        raise ValueError("分页参数与接口不匹配")
    result = {}
    for key, value in params.items():
        kind = fields[key]
        if kind == "ids":
            if not isinstance(value, list) or not 1 <= len(value) <= 1024:
                raise ValueError("分页作品列表无效")
            result[key] = [_integer(item) for item in value]
        elif kind == "cursor" and isinstance(value, str) and not re.fullmatch(r"[0-9]{1,20}", value):
            if not 1 <= len(value) <= 256 or not value.isascii() or not value.isprintable():
                raise ValueError("分页游标无效")
            result[key] = value
        elif kind == "bool":
            if type(value) is bool:
                result[key] = value
            elif isinstance(value, str) and value.casefold() in ("true", "false"):
                result[key] = value.casefold() == "true"
            else:
                raise ValueError("分页显示标记无效")
        else:
            result[key] = _integer(value)
    if not any(fields[key] != "bool" for key in result):
        raise ValueError("图片源未返回续页位置")
    return result

def _array_values(params: dict, key: str) -> list[str] | None:
    indexed = []
    for name, values in params.items():
        if name == key + "[]" or not name.startswith(key + "["):
            continue
        match = re.fullmatch(re.escape(key) + r"\[([0-9]{1,4})\]", name)
        if not match or len(values) != 1:
            raise ValueError("分页数组下标无效")
        indexed.append((int(match[1]), values[0]))
    plain = [params[name] for name in (key, key + "[]") if name in params]
    if indexed:
        indexed.sort()
        if plain or len(indexed) > 1024 or any(index != position for position, (index, _) in enumerate(indexed)):
            raise ValueError("分页数组下标不连续或形式混合")
        return [value for _, value in indexed]
    if len(plain) > 1:
        raise ValueError("分页数组形式混合")
    # SDK也会将种子／书签列表编码成逗号分隔的field[]。
    return [item for value in plain[0] for item in value.split(",")] if plain else None

def parse_continuation(value: object, endpoint: str, method: str) -> dict | None:
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise QueryError("upstream_error", "图片源返回的续页信息无效。")
    try:
        parsed, expected = urlsplit(value), urlsplit(endpoint)
        if (parsed.scheme != "https" or parsed.netloc != expected.netloc
                or parsed.path != expected.path or parsed.fragment):
            raise ValueError("续页地址与接口不匹配")
        params = parse_qs(parsed.query, keep_blank_values=True, max_num_fields=4096)
        result = {}
        for key, kind in _fields(method).items():
            values = _array_values(params, key) if kind == "ids" else params.get(key)
            if values is None:
                continue
            if kind == "ids":
                result[key] = values
            else:
                if len(values) != 1:
                    raise ValueError("分页单值字段重复")
                if kind == "cursor" and values[0] == "":
                    continue
                result[key] = values[0]
        return validate_continuation(method, result)
    except ValueError as exc:
        raise QueryError("upstream_error", "图片源返回的续页参数或地址无效。") from exc


# ── 尺寸与文件筛选约束 ────────────────────────────────────────────────

SELECTION_PARAMETERS = frozenset({
    "orientation", "aspect_ratio", "ratio_tolerance",
    "min_width", "min_height", "max_size_mib",
})

@dataclass(frozen=True)
class ImageSelection:
    """本次取图的附加约束；不修改画质、安全规则或管理员配置。"""

    orientation: str = "any"
    aspect_ratio: float | None = None
    ratio_tolerance: float = 0.1
    min_width: int = 0
    min_height: int = 0
    max_size_mib: float | None = None

    @classmethod
    def from_args(cls, args: dict) -> ImageSelection:
        orientation = args.get("orientation", "any")
        if not isinstance(orientation, str) or orientation not in (
            "any", "landscape", "portrait", "square",
        ):
            raise ValueError("方向必须为 any、landscape、portrait 或 square")
        for key in ("min_width", "min_height"):
            if key in args and (type(args[key]) is not int or args[key] < 0):
                raise ValueError("最小宽高必须为非负整数")
        for key in ("aspect_ratio", "ratio_tolerance", "max_size_mib"):
            if key not in args:
                continue
            value = args[key]
            try:
                finite = type(value) in (int, float) and math.isfinite(value)
            except OverflowError:
                finite = False
            if not finite or value < 0 or (key != "ratio_tolerance" and value == 0):
                raise ValueError("比例与大小必须为有限正数，容差可为零")
        if "ratio_tolerance" in args and "aspect_ratio" not in args:
            raise ValueError("比例容差需要同时指定宽高比")
        if (
            "aspect_ratio" in args
            and "ratio_tolerance" in args
            and args["ratio_tolerance"] >= args["aspect_ratio"]
        ):
            raise ValueError("比例容差必须小于目标宽高比")
        if "max_size_mib" in args and args["max_size_mib"] < 1 / (1024 * 1024):
            raise ValueError("文件大小上限不能小于一个字节")
        values = {key: args[key] for key in SELECTION_PARAMETERS if key in args}
        if "aspect_ratio" in args and "ratio_tolerance" not in args:
            values["ratio_tolerance"] = min(0.1, args["aspect_ratio"] / 2)
        return cls(**values)

    @property
    def dimensions_required(self) -> bool:
        return (
            self.orientation != "any" or self.aspect_ratio is not None
            or self.min_width > 0 or self.min_height > 0
        )

    @property
    def active(self) -> bool:
        return self.dimensions_required or self.max_size_mib is not None

    def matches_dimensions(self, width: object, height: object) -> bool:
        if not self.dimensions_required:
            return True
        if type(width) is not int or type(height) is not int or width <= 0 or height <= 0:
            return False
        if width < self.min_width or height < self.min_height:
            return False
        if self.orientation == "landscape" and width <= height:
            return False
        if self.orientation == "portrait" and width >= height:
            return False
        if self.orientation == "square" and width != height:
            return False
        if self.aspect_ratio is not None:
            ratio = width / height
            return (
                self.aspect_ratio - self.ratio_tolerance
                <= ratio <= self.aspect_ratio + self.ratio_tolerance
            )
        return True

    def matches_file(self, path: str) -> bool:
        if not self.dimensions_required:
            return True
        # 只读取下载文件头的尺寸，不解码画面或调用视觉模型。
        with Image.open(path) as image:
            return self.matches_dimensions(*image.size)

    def size_limit_bytes(self, admin_limit_bytes: int) -> int:
        if self.max_size_mib is None:
            return admin_limit_bytes
        limit = (
            min(admin_limit_bytes, MAX_DOWNLOAD_BYTES)
            if admin_limit_bytes > 0 else MAX_DOWNLOAD_BYTES
        )
        # 先收紧到硬上限再换算，避免极大的有限输入乘法溢出。
        requested_bytes = int(
            min(self.max_size_mib, MAX_DOWNLOAD_BYTES / (1024 * 1024)) * 1024 * 1024
        )
        return min(limit, requested_bytes)
