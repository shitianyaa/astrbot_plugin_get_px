from __future__ import annotations

import base64
import asyncio
from dataclasses import asdict, dataclass, field, replace
import time
from urllib.parse import urlsplit
from datetime import date
from functools import lru_cache
from html import escape
from pathlib import Path
from typing import Any, Iterable

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent

from ..async_utils import run_locked_io
from ..pixiv.downloader import cleanup
from .background import (
    CheckinBackgroundService,
    _checkin_background_mode_label,
    checkin_background_from_record,
    read_checkin_render_options,
    record_checkin_render_tier,
    resolve_dep,
)
from .cache import CARD_ARTWORK_MAX_BYTES, CARD_ARTWORK_MAX_EDGE, is_valid_card_jpeg
from .calendar import (
    CHECKIN_CALENDAR_HEIGHT,
    CHECKIN_CALENDAR_WIDTH,
    build_checkin_calendar_data,
    get_checkin_calendar_template,
)
from .content import CheckinContent, MILESTONES
from .models import (
    ACHIEVEMENTS,
    CHECKIN_JPEG_QUALITY,
    CardBackground as _CardBackground,
    CheckinProfile,
    CheckinRecord,
    DEFAULT_CHECKIN_RENDER_TIER,
    DEFAULT_CHECKIN_THEME_ID,
    checkin_render_fallbacks,
    get_checkin_render_tier,
    get_checkin_theme,
    normalize_checkin_render_tier,
)
from .rules import affection_level, boost_remaining_days, recorded_streak_event


LOG_PREFIX = "[GetPx]"
CHECKIN_CARD_WIDTH = 960
CHECKIN_CARD_HEIGHT = 540

_PLUGIN_ROOT = Path(__file__).resolve().parents[1]
_CSS_MARKER = "/*__CHECKIN_CARD_CSS__*/"
_FONT_DATA_MARKER = "__CHECKIN_CARD_FONT_DATA__"
_FONT_PATH = (
    _PLUGIN_ROOT
    / "templates"
    / "checkin_themes"
    / "default"
    / "fonts"
    / "LXGWWenKaiLite-GB2312.woff2"
)
_SEASON_SHARED_DIR = _PLUGIN_ROOT / "templates" / "checkin_themes" / "_shared"
_SEASON_ART_MARKER = "<!--__CHECKIN_CARD_ARTWORK__-->"
# 背景图以 base64 内联进模板后整体 POST 给 T2I 端点；原图过大时请求体可达
# 10MB 以上，远端网关会直接 504，签到卡随后因拿不到 JPEG 而全部降档失败。
# 因此超过阈值（边长或字节数）的艺术图先等比压缩再内联。
# 卡片与日历各自传入 max_edge，内联预算与背景缓存一致。
_DATA_URL_JPEG_QUALITY = 88
# 解码前的像素预算：超过后放弃该背景（回退占位图），避免原图解码撑爆内存。
_DATA_URL_MAX_PIXELS = 40_000_000


@lru_cache(maxsize=16)
def get_checkin_card_template(theme_id: str = DEFAULT_CHECKIN_THEME_ID) -> str:
    theme = get_checkin_theme(theme_id)
    template_dir = theme.template_dir(_PLUGIN_ROOT)
    custom_html_path = template_dir / "index.html"
    if custom_html_path.is_file():
        html = custom_html_path.read_text(encoding="utf-8")
        css = (template_dir / "style.css").read_text(encoding="utf-8")
    else:
        shared_html_path = _SEASON_SHARED_DIR / "index.html"
        shared_css_path = _SEASON_SHARED_DIR / "layout.css"
        html = shared_html_path.read_text(encoding="utf-8")
        if _SEASON_ART_MARKER not in html:
            raise RuntimeError(
                f"check-in card theme {theme.theme_id} is missing its artwork marker"
            )
        artwork_path = template_dir / "artwork.svg"
        artwork_markup = (
            artwork_path.read_text(encoding="utf-8").strip()
            if artwork_path.is_file()
            else ""
        )
        html = html.replace(_SEASON_ART_MARKER, artwork_markup)
        css = (
            shared_css_path.read_text(encoding="utf-8")
            + "\n\n"
            + (template_dir / "style.css").read_text(encoding="utf-8")
        )
    if _CSS_MARKER not in html:
        raise RuntimeError(
            f"check-in card theme {theme.theme_id} is missing its CSS marker"
        )
    if _FONT_DATA_MARKER not in css:
        raise RuntimeError(
            f"check-in card theme {theme.theme_id} is missing its font marker"
        )
    font_data = base64.b64encode(_FONT_PATH.read_bytes()).decode("ascii")
    css = css.replace(_FONT_DATA_MARKER, font_data)
    return html.replace(_CSS_MARKER, css)


class BackgroundEncodingError(ValueError):
    """已选择的背景无法内联，必须撤销选择或回退占位图。"""


@dataclass(frozen=True)
class CheckinCardViewModel:
    date_label: str
    title: str
    badges: tuple[str, ...]
    event_label: str
    username: str
    avatar_url: str
    user_title: str
    bot_name: str
    greeting: str
    greeting_source: str
    secondary_note: str
    coins_reward: int
    affection_reward: float
    boost_multiplier: float
    boost_status_text: str
    streak_days: int
    total_days: int
    coins_total: int
    affection_value: float
    affection_level: str
    affection_next_text: str
    milestone_next_text: str
    artwork_title: str
    artwork_author: str
    artwork_id: str
    artwork_url: str
    artwork_aspect_ratio: float | None


_NEXT_AFFECTION_LEVEL = {
    "排斥": "陌生",
    "陌生": "熟悉",
    "熟悉": "亲近",
    "亲近": "信赖",
    "信赖": "挚友",
}


def _one_line(value: object) -> str:
    return " ".join(str(value or "").split())


def _truncate_display(value: object, limit: int) -> str:
    text = _one_line(value)
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)] + "…"


def _date_label(date_key: str) -> str:
    weekdays = ("星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日")
    try:
        day = date.fromisoformat(date_key)
    except ValueError:
        return _one_line(date_key)
    return f"{date_key} · {weekdays[day.weekday()]}"


def _card_title(event_key: str, event_label: str) -> str:
    if event_key == "birthday":
        return "生日纪念"
    if event_key == "custom":
        return "纪念日相遇"
    if event_key == "milestone":
        return "签到纪念"
    if event_key == "streak":
        return "连续相遇"
    if event_label:
        return _truncate_display(event_label.removesuffix("节") + "相遇", 12)
    return "今日签到"


def _default_badges(record: CheckinRecord) -> tuple[str, ...]:
    badges: list[str] = []
    if record.total_days_after in MILESTONES and record.event_key != "milestone":
        badges.append(f"{record.total_days_after}天")
    elif (
        recorded_streak_event(record)
        and record.event_key != "streak"
    ):
        badges.append(f"连签{record.streak_days_after}天")
    return tuple(badges[:1])


def _affection_next_text(value: float, level: dict[str, Any]) -> str:
    next_value = level["next"]
    if next_value is None:
        return "已达最高关系等级"
    next_name = _NEXT_AFFECTION_LEVEL.get(str(level["name"]), "下一等级")
    return f"距离“{next_name}”还需 {max(0.0, float(next_value) - value):.2f}"


def _milestone_next_text(total_days: int) -> str:
    for definition in ACHIEVEMENTS.values():
        if definition["kind"] != "total":
            continue
        threshold = int(definition["threshold"])
        if threshold > total_days:
            return f"{definition['title']} · 还差 {threshold - total_days} 天"
    return "已解锁全部签到成就"


def _artwork_aspect_ratio(background: _CardBackground) -> float | None:
    illust = background.illust or {}
    try:
        width = float(illust.get("width") or 0)
        height = float(illust.get("height") or 0)
        if width > 0 and height > 0:
            return width / height
    except (TypeError, ValueError):
        pass
    return None


def build_checkin_card_view_model(
    *,
    profile: CheckinProfile,
    record: CheckinRecord,
    bot_name: str,
    avatar_url: str = "",
    background: _CardBackground | None = None,
    user_title: str = "",
    content: CheckinContent | None = None,
) -> CheckinCardViewModel:
    background = background or checkin_background_from_record(record)
    event_label = content.event_label if content else record.event_label
    greeting = content.greeting if content else record.greeting
    secondary_note = content.secondary_note if content else record.secondary_note
    title = content.title if content else _card_title(record.event_key, event_label)
    badges: Iterable[str] = content.badges if content else _default_badges(record)

    snapshot_affection = float(record.total_affection_after)
    level = affection_level(snapshot_affection)
    remaining = boost_remaining_days(profile, record.date_key)
    boost_status = ""
    if record.boost_active:
        boost_status = (
            f"加持剩余 {remaining} 天"
            if remaining > 0
            else f"好感度奖励 ×{record.boost_multiplier:g}"
        )

    artwork_url = (
        background.data_url
        if background.data_url is not None
        else _file_to_data_url(background.image_path)
    )
    if background.image_path and not artwork_url:
        raise BackgroundEncodingError("selected background could not be encoded")
    placeholder = background.mode == "fallback"
    # 重选后即使缺少署名也不能混入原群作品的信息。
    artwork_title = "" if placeholder else background.title
    artwork_author = "" if placeholder else background.author
    artwork_id = "" if placeholder else background.illust_id

    return CheckinCardViewModel(
        date_label=_date_label(record.date_key),
        title=_truncate_display(title, 12),
        badges=tuple(_truncate_display(badge, 8) for badge in badges)[:1],
        event_label=_one_line(event_label),
        username=_one_line(record.username or "访客"),
        avatar_url=_one_line(avatar_url),
        user_title=_truncate_display(user_title, 16),
        bot_name=_truncate_display(
            (record.greeting_attribution or "一言")
            if record.greeting_source == "hitokoto"
            else (bot_name or record.bot_name or "neko"),
            20,
        ),
        greeting=_truncate_display(greeting or record.note or "明天也要来哦", 44),
        greeting_source=_one_line(record.greeting_source or "local"),
        secondary_note=_truncate_display(secondary_note, 44),
        coins_reward=int(record.coins_reward),
        affection_reward=float(record.affection_reward),
        boost_multiplier=float(record.boost_multiplier or 1.0),
        boost_status_text=boost_status,
        streak_days=int(record.streak_days_after),
        total_days=int(record.total_days_after),
        coins_total=int(record.total_coins_after),
        affection_value=snapshot_affection,
        affection_level=str(level["name"]),
        affection_next_text=_affection_next_text(snapshot_affection, level),
        milestone_next_text=_milestone_next_text(int(record.total_days_after)),
        artwork_title=_truncate_display(artwork_title, 18),
        artwork_author=_truncate_display(artwork_author, 12),
        artwork_id=_truncate_display(artwork_id, 24),
        artwork_url=artwork_url,
        artwork_aspect_ratio=_artwork_aspect_ratio(background),
    )


def build_checkin_card_data(
    *,
    profile: CheckinProfile,
    record: CheckinRecord,
    bot_name: str,
    avatar_url: str = "",
    background: _CardBackground | None = None,
    user_title: str = "",
    content: CheckinContent | None = None,
    width: int = CHECKIN_CARD_WIDTH,
    height: int = CHECKIN_CARD_HEIGHT,
    background_refresh_cost: int = 100,
) -> dict[str, object]:
    if (width, height) != (CHECKIN_CARD_WIDTH, CHECKIN_CARD_HEIGHT):
        raise ValueError(
            f"check-in card canvas must be {CHECKIN_CARD_WIDTH}x{CHECKIN_CARD_HEIGHT}"
        )
    view_model = build_checkin_card_view_model(
        profile=profile,
        record=record,
        bot_name=bot_name,
        avatar_url=avatar_url,
        background=background,
        user_title=user_title,
        content=content,
    )
    data = asdict(view_model)
    for key, value in tuple(data.items()):
        if isinstance(value, str):
            data[key] = escape(value)
    data["badges"] = tuple(escape(badge) for badge in view_model.badges)
    theme = get_checkin_theme(getattr(record, "theme_id", DEFAULT_CHECKIN_THEME_ID))
    data.update(
        {
            "width": int(width),
            "height": int(height),
            "avatar_initial": escape((view_model.username or "?")[:1]),
            "affection_progress": int(
                affection_level(view_model.affection_value)["progress"]
            ),
            "affection_value_label": f"{view_model.affection_value:.2f}",
            "affection_reward_label": f"{view_model.affection_reward:.2f}",
            "boost_multiplier_label": f"{view_model.boost_multiplier:g}",
            "artwork_credit": escape(_artwork_credit(view_model)),
            "theme_code": escape(theme.code),
            "theme_name": escape(theme.name),
            "theme_kicker": escape(theme.kicker),
            "theme_seal": escape(theme.seal),
            "artwork_placeholder_title": escape(theme.placeholder_title),
            "background_refresh_cost": max(0, int(background_refresh_cost)),
        }
    )
    return data


def _artwork_credit(view_model: CheckinCardViewModel) -> str:
    if not any(
        (view_model.artwork_title, view_model.artwork_author, view_model.artwork_id)
    ):
        return "今日作品：暂无合适的竖向作品"
    title = view_model.artwork_title or "无标题"
    author = f" / {view_model.artwork_author}" if view_model.artwork_author else ""
    pixiv = f" · Pixiv {view_model.artwork_id}" if view_model.artwork_id else ""
    return f"今日作品：{title}{author}{pixiv}"


async def inline_online_background(background: _CardBackground) -> _CardBackground:
    """首次签到与刷新只编码一次，供渲染和缓存共同使用。"""
    data_url = await run_locked_io(_file_to_data_url, background.image_path)
    if not data_url:
        raise BackgroundEncodingError("selected background could not be encoded")
    return replace(background, data_url=data_url)


def _file_to_data_url(path: str, *, max_edge: int = CARD_ARTWORK_MAX_EDGE) -> str:
    """验证背景并限制内联体积；处理失败时返回空背景。"""
    if not path:
        return ""
    file_path = Path(path)
    if not file_path.is_file():
        return ""
    try:
        from io import BytesIO

        from PIL import Image as PILImage

        source_bytes = file_path.read_bytes()
        with PILImage.open(BytesIO(source_bytes)) as img:
            width, height = img.size
            mime_type = PILImage.MIME.get(str(img.format or "").upper(), "")
            if width <= 0 or height <= 0 or not mime_type.startswith("image/"):
                return ""
            img.verify()
        if (
            len(source_bytes) <= CARD_ARTWORK_MAX_BYTES
            and max(width, height) <= max_edge
        ):
            data = base64.b64encode(source_bytes).decode("ascii")
            return f"data:{mime_type};base64,{data}"
        data, compressed_bytes = _compress_artwork_for_card(
            source_bytes, max_edge=max_edge
        )
        logger.debug(
            f"{LOG_PREFIX} 签到背景图片已压缩: "
            f"original_bytes={len(source_bytes)} "
            f"compressed_bytes={compressed_bytes} "
            f"max_edge={max_edge}"
        )
        return data
    except Exception as e:
        logger.warning(
            f"{LOG_PREFIX} 签到背景图片处理失败: "
            f"error_type={type(e).__name__}"
        )
        return ""


def _artwork_keeps_alpha(img) -> bool:
    """透明图（RGBA/LA/PA，或带 transparency 信息的 P/RGB/L）保留透明通道。"""
    if img.mode in ("RGBA", "LA", "PA"):
        return True
    return "transparency" in img.info


def _artwork_to_srgb(img, keeps_alpha: bool):
    """重编码时应用 ICC 色彩配置，并保留已有 alpha。"""
    output_mode = "RGBA" if keeps_alpha else "RGB"
    profile = img.info.get("icc_profile")
    if not profile:
        return img.convert(output_mode)

    from io import BytesIO

    from PIL import ImageCms

    alpha = img.getchannel("A") if keeps_alpha else None
    if keeps_alpha:
        color = img.convert("L" if img.mode == "LA" else "RGB")
    else:
        color = img.convert("RGB") if img.mode == "P" else img
    prepared = ImageCms.profileToProfile(
        color,
        ImageCms.ImageCmsProfile(BytesIO(profile)),
        ImageCms.createProfile("sRGB"),
        outputMode="RGB",
    )
    if alpha is not None:
        prepared.putalpha(alpha)
    return prepared


def _compress_artwork_for_card(
    source_bytes: bytes, *, max_edge: int = CARD_ARTWORK_MAX_EDGE
) -> tuple[str, int]:
    """按目标边长和字节预算重编码背景，保留透明度、方向和 ICC 颜色。"""
    from io import BytesIO

    from PIL import Image as PILImage
    from PIL import ImageOps

    with PILImage.open(BytesIO(source_bytes)) as img:
        width, height = img.size
        if width * height > _DATA_URL_MAX_PIXELS:
            raise ValueError(f"artwork too large: {width}x{height}")
        if str(img.format or "").upper() == "JPEG":
            img.draft(img.mode, (max_edge, max_edge))
        keeps_alpha = _artwork_keeps_alpha(img)
        # 透明色必须先生成 alpha，否则重采样混色后不再匹配透明色。
        if keeps_alpha and img.mode not in ("RGBA", "LA"):
            img = img.convert("LA" if img.mode == "L" else "RGBA")
        img.thumbnail((max_edge, max_edge), PILImage.LANCZOS)
        img = ImageOps.exif_transpose(img)
        prepared = _artwork_to_srgb(img, keeps_alpha)
        mime = "png" if keeps_alpha else "jpeg"
        while True:
            buffer = BytesIO()
            if keeps_alpha:
                prepared.save(buffer, format="PNG", optimize=True)
            else:
                prepared.save(
                    buffer,
                    format="JPEG",
                    quality=_DATA_URL_JPEG_QUALITY,
                    optimize=True,
                )
            payload = buffer.getvalue()
            if len(payload) <= CARD_ARTWORK_MAX_BYTES:
                break
            if prepared.size == (1, 1):
                raise ValueError("artwork cannot fit inline byte budget")
            scale = (CARD_ARTWORK_MAX_BYTES / len(payload)) ** 0.5
            next_size = tuple(max(1, int(edge * scale)) for edge in prepared.size)
            logger.debug(
                f"{LOG_PREFIX} 签到背景图片超过编码预算，继续缩小: "
                f"encoded_bytes={len(payload)} byte_budget={CARD_ARTWORK_MAX_BYTES} "
                f"target_width={next_size[0]} target_height={next_size[1]}"
            )
            prepared = prepared.resize(next_size, PILImage.LANCZOS)
    encoded = base64.b64encode(payload).decode("ascii")
    return f"data:image/{mime};base64,{encoded}", len(payload)


# ── 卡片与日历渲染编排 ────────────────────────────────────────────────

# 日历极致档输出 2880×1620，背景按同一上限压缩，避免先缩到卡片尺寸再放大。
_CALENDAR_ARTWORK_MAX_EDGE = 2880

_ALLOWED_AVATAR_HOSTS = frozenset(
    {
        "thirdqq.qlogo.cn",
        "q.qlogo.cn",
        "q1.qlogo.cn",
    }
)


def _validate_qq_official_avatar_url(raw_url: str) -> str:
    """Validate Tencent QQ official avatar URLs without local DNS probing."""
    if (
        not raw_url
        or "\\" in raw_url
        or "#" in raw_url
        or any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw_url)
    ):
        return ""
    try:
        parsed = urlsplit(raw_url)
        port = parsed.port
    except ValueError:
        return ""
    host = (parsed.hostname or "").casefold()
    # Exact allowlist match also rejects IP literals and suffix/subdomain lookalikes.
    if (
        parsed.scheme.lower() != "https"
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
        or port not in (None, 443)
        or not parsed.netloc
        or "@" in parsed.netloc
        or parsed.netloc.endswith(":")
        or host not in _ALLOWED_AVATAR_HOSTS
    ):
        return ""
    return raw_url

def _calendar_background_data_url(path: str) -> str:
    return _file_to_data_url(path, max_edge=_CALENDAR_ARTWORK_MAX_EDGE)


@dataclass(frozen=True)
class CardRenderInputs:
    """一张卡的缓存查找、各档渲染和背景摘要共用同一份输入。"""

    avatar_source: str = field(repr=False)
    request_timeout: float
    background_refresh_cost: int


class CheckinRenderer:
    """Coordinate card/calendar rendering and delegate background ops."""

    def __init__(self, host, *, search_service=None, background_service=None):
        self.host = host
        self._backgrounds = (
            background_service
            if background_service is not None
            else CheckinBackgroundService(host, search_service=search_service)
        )

    def render_options(self):
        return read_checkin_render_options(self.host)

    def configured_render_tier(self) -> str:
        return normalize_checkin_render_tier(self.render_options().quality_tier)

    def _build_card_data(
        self,
        *,
        profile: CheckinProfile,
        record: CheckinRecord,
        background: _CardBackground | None,
        bot_name: str,
        avatar_url: str,
        user_title: str,
        background_refresh_cost: int,
    ) -> dict[str, object]:
        return build_checkin_card_data(
            profile=profile,
            record=record,
            bot_name=bot_name,
            avatar_url=avatar_url,
            background=background,
            user_title=user_title,
            background_refresh_cost=background_refresh_cost,
        )

    def avatar_url(self, event: AstrMessageEvent) -> str:
        platform = event.get_platform_name()
        if platform == "aiocqhttp":
            user_id = str(event.get_sender_id() or "")
            if user_id and user_id.isdigit():
                return f"https://q1.qlogo.cn/g?b=qq&nk={user_id}&s=640"
            return ""
        if platform in {"qq_official", "qq_official_webhook"}:
            get_extra = getattr(event, "get_extra", None)
            if not callable(get_extra):
                return ""
            try:
                value = get_extra("sender_avatar")
            except Exception as exc:
                logger.debug(
                    f"{LOG_PREFIX} 签到头像来源读取失败: "
                    f"platform={platform} error_type={type(exc).__name__}"
                )
                return ""
            if not isinstance(value, str):
                return ""
            validated = _validate_qq_official_avatar_url(value)
            if value and not validated:
                logger.debug(
                    f"{LOG_PREFIX} 签到头像地址未通过校验，使用昵称占位: "
                    f"platform={platform}"
                )
            return validated
        return ""

    def card_inputs(self, event: AstrMessageEvent, opts=None) -> CardRenderInputs:
        opts = opts if opts is not None else self.render_options()
        return CardRenderInputs(
            avatar_source=self.avatar_url(event) if opts.avatar_enabled else "",
            request_timeout=opts.request_timeout,
            background_refresh_cost=opts.background_refresh_cost,
        )

    async def _download_avatar_data_url(self, inputs: CardRenderInputs) -> str:
        if not inputs.avatar_source:
            return ""
        downloader = resolve_dep(self.host, "downloader")
        path = ""
        try:
            path, _size = await downloader.download(
                inputs.avatar_source,
                timeout=inputs.request_timeout,
                allow_redirects=False,
            )
            avatar_url = await asyncio.to_thread(_file_to_data_url, path)
            if not avatar_url:
                raise ValueError("invalid avatar image")
            return avatar_url
        except Exception as exc:
            logger.warning(
                f"{LOG_PREFIX} 签到头像获取失败，使用昵称占位: "
                f"error_type={type(exc).__name__}"
            )
            return ""
        finally:
            cleanup(path)

    async def prepare_card_data(
        self,
        event: AstrMessageEvent,
        *,
        profile: CheckinProfile,
        record: CheckinRecord,
        background: _CardBackground | None,
        bot_name: str,
        user_title: str = "",
        inputs: CardRenderInputs | None = None,
    ) -> dict[str, object]:
        """下载并内联单次渲染资源，供画质降级复用。"""
        inputs = inputs or self.card_inputs(event)
        avatar_url = await self._download_avatar_data_url(inputs)
        return await asyncio.to_thread(
            self._build_card_data,
            profile=profile,
            record=record,
            bot_name=bot_name,
            avatar_url=avatar_url,
            background=background,
            user_title=user_title,
            background_refresh_cost=inputs.background_refresh_cost,
        )

    def card_cache_key(
        self,
        event: AstrMessageEvent,
        *,
        profile: CheckinProfile,
        record: CheckinRecord,
        background: _CardBackground | None,
        bot_name: str,
        user_title: str = "",
        render_tier: str | None = None,
        policy=None,
        safety_identity=None,
        inputs: CardRenderInputs | None = None,
    ) -> str:
        """Compute the card cache key without downloading avatars or encoding artwork."""
        inputs = inputs or self.card_inputs(event)
        resolved_background = background or checkin_background_from_record(record)
        identity_background = _CardBackground(
            mode=resolved_background.mode,
            source=resolved_background.source,
            illust_id=resolved_background.illust_id,
            title=resolved_background.title,
            author=resolved_background.author,
            quality=resolved_background.quality,
        )
        view_model = self._build_card_data(
            profile=profile,
            record=record,
            bot_name=bot_name,
            avatar_url=inputs.avatar_source,
            background=identity_background,
            user_title=user_title,
            background_refresh_cost=inputs.background_refresh_cost,
        )
        view_model["background_mode"] = identity_background.mode
        view_model["background_source"] = identity_background.source
        render_spec = get_checkin_render_tier(
            render_tier or record_checkin_render_tier(record)
        )
        view_model["render_tier"] = render_spec.name
        view_model["resource_version"] = 3
        view_model["render_quality"] = CHECKIN_JPEG_QUALITY
        view_model["background_quality"] = str(
            resolved_background.quality or render_spec.background_quality
        )
        if safety_identity is not None:
            view_model["content_safety_policy"] = safety_identity
        elif policy is not None:
            view_model["content_safety_policy"] = policy.cache_identity()
        cache = resolve_dep(self.host, "checkin_cache")
        return cache.cache_key(
            date_key=record.date_key,
            user_id=record.user_id,
            template_version=get_checkin_theme(record.theme_id).template_version,
            view_model=view_model,
        )

    async def render_card(
        self,
        event: AstrMessageEvent,
        *,
        profile: CheckinProfile,
        record: CheckinRecord,
        background: _CardBackground | None,
        bot_name: str,
        user_title: str = "",
        render_tier: str | None = None,
        prepared_data: dict[str, object] | None = None,
    ) -> str:
        width = CHECKIN_CARD_WIDTH
        height = CHECKIN_CARD_HEIGHT
        render_spec = get_checkin_render_tier(
            render_tier or self.configured_render_tier()
        )
        data = (
            prepared_data
            if prepared_data is not None
            else await self.prepare_card_data(
                event,
                profile=profile,
                record=record,
                bot_name=bot_name,
                background=background,
                user_title=user_title,
            )
        )
        options = {
            "full_page": False,
            "type": "jpeg",
            "quality": CHECKIN_JPEG_QUALITY,
            "clip": {"x": 0, "y": 0, "width": width, "height": height},
            "viewport": {"width": width, "height": height},
            "animations": "disabled",
        }
        if render_spec.scale_level is not None:
            options["device_scale_factor_level"] = render_spec.scale_level
        html_render = resolve_dep(self.host, "html_render")
        return await html_render(
            get_checkin_card_template(getattr(record, "theme_id", "default")),
            data,
            return_url=False,
            options=options,
        )

    async def get_cached_card(
        self,
        event: AstrMessageEvent,
        *,
        cache,
        profile: CheckinProfile,
        record: CheckinRecord,
        background: _CardBackground | None,
        bot_name: str,
        user_title: str,
        preferred_tier: str,
        policy,
        safety_identity=None,
        inputs: CardRenderInputs | None = None,
    ) -> tuple[Path | None, str]:
        inputs = inputs or self.card_inputs(event)
        for spec in checkin_render_fallbacks(preferred_tier):
            cache_key = await asyncio.to_thread(
                self.card_cache_key,
                event,
                profile=profile,
                record=record,
                background=background,
                bot_name=bot_name,
                user_title=user_title,
                render_tier=spec.name,
                policy=policy,
                safety_identity=safety_identity,
                inputs=inputs,
            )
            cached = await asyncio.to_thread(
                cache.get,
                record.date_key,
                cache_key,
                expected_size=spec.expected_size,
            )
            if cached is not None:
                logger.debug(
                    f"{LOG_PREFIX} 签到卡缓存命中: 画质={spec.name} "
                    f"日期={record.date_key} 输出尺寸={spec.expected_size[0]}x{spec.expected_size[1]}"
                )
                return Path(cached), spec.name
            logger.debug(
                f"{LOG_PREFIX} 签到卡缓存未命中: 画质={spec.name} "
                f"日期={record.date_key} 输出尺寸={spec.expected_size[0]}x{spec.expected_size[1]}"
            )
        return None, normalize_checkin_render_tier(preferred_tier)

    async def render_card_with_fallback(
        self,
        event: AstrMessageEvent,
        *,
        profile: CheckinProfile,
        record: CheckinRecord,
        background: _CardBackground | None,
        bot_name: str,
        user_title: str = "",
        preferred_tier: str,
        cache=None,
        policy=None,
        safety_identity=None,
        inputs: CardRenderInputs | None = None,
    ) -> tuple[Path, str]:
        """复用资源逐档渲染；源背景编码失败交由调用方撤销作品选择。"""
        last_error: Exception | None = None
        fallback_specs = checkin_render_fallbacks(preferred_tier)
        inputs = inputs or self.card_inputs(event)
        prepared_data = None
        card_args = dict(
            profile=profile, record=record, background=background,
            bot_name=bot_name, user_title=user_title,
        )
        for tier_index, spec in enumerate(fallback_specs):
            renderer_source_path = ""
            render_succeeded = False
            started_at = time.monotonic()

            async def render_card_fn() -> str:
                nonlocal renderer_source_path, prepared_data
                if prepared_data is None:
                    prepared_data = await self.prepare_card_data(
                        event, **card_args, inputs=inputs
                    )
                renderer_source_path = await self.render_card(
                    event,
                    **card_args,
                    render_tier=spec.name,
                    prepared_data=prepared_data,
                )
                return renderer_source_path

            try:
                logger.debug(
                    f"{LOG_PREFIX} 签到卡开始渲染: 画质={spec.name} "
                    f"输出尺寸={spec.expected_size[0]}x{spec.expected_size[1]} "
                    f"背景模式={_checkin_background_mode_label(background)}"
                )
                if cache is None:
                    card_path = Path(await render_card_fn())
                    if not is_valid_card_jpeg(card_path, spec.expected_size):
                        width, height = spec.expected_size
                        raise ValueError(
                            f"renderer output must be a valid {width}x{height} JPEG"
                        )
                else:
                    key_args = dict(
                        **card_args, render_tier=spec.name, policy=policy,
                        safety_identity=safety_identity,
                    )
                    cache_key = self.card_cache_key(event, **key_args, inputs=inputs)
                    if inputs.avatar_source and prepared_data is None:
                        # 直接渲染（如付费刷新）也先查正常键。失败占位只发布到无头像键。
                        cached = await asyncio.to_thread(
                            cache.get, record.date_key, cache_key, expected_size=spec.expected_size
                        )
                        if cached is not None:
                            return Path(cached), spec.name
                        prepared_data = await self.prepare_card_data(
                            event, **card_args, inputs=inputs
                        )
                        if not prepared_data["avatar_url"]:
                            inputs = replace(inputs, avatar_source="")
                            cache_key = self.card_cache_key(event, **key_args, inputs=inputs)
                    card_path = Path(
                        await cache.store(
                            record.date_key,
                            cache_key,
                            render_card_fn,
                            expected_size=spec.expected_size,
                        )
                    )
                render_succeeded = True
                logger.info(
                    f"{LOG_PREFIX} 签到卡渲染完成：画质={spec.name} "
                    f"输出尺寸={spec.expected_size[0]}x{spec.expected_size[1]} "
                    f"耗时={int((time.monotonic() - started_at) * 1000)}ms"
                )
                return card_path, spec.name
            except BackgroundEncodingError:
                # 降画质不能修复被拒绝的源图，交回业务层撤销作品选择。
                raise
            except Exception as exc:
                last_error = exc
                has_lower_tier = tier_index + 1 < len(fallback_specs)
                logger.warning(
                    f"{LOG_PREFIX} 签到卡渲染失败: 画质={spec.name} "
                    f"输出尺寸={spec.expected_size[0]}x{spec.expected_size[1]} "
                    f"是否降档={'是' if has_lower_tier else '否'} "
                    f"错误类型={type(exc).__name__}"
                )
            finally:
                if cache is not None or not render_succeeded:
                    cleanup(renderer_source_path)
        raise RuntimeError("all check-in card render tiers failed") from last_error

    async def render_calendar(
        self,
        *,
        month: str,
        today_key: str,
        records,
        background: _CardBackground | None = None,
        events=(),
        render_tier: str | None = None,
    ) -> str:
        background_credit = ""
        if background is not None and getattr(background, "illust_id", ""):
            background_credit = getattr(background, "pixiv_caption", "") or ""
        # 读文件 + PIL 校验 + base64 可达数 MB，与视图组装一并放进线程池
        background_url = await asyncio.to_thread(
            _calendar_background_data_url,
            str(getattr(background, "image_path", "") or ""),
        )
        data = await asyncio.to_thread(
            build_checkin_calendar_data,
            month=month,
            today_key=today_key,
            records=records,
            background_url=background_url,
            background_credit=background_credit,
            events=events,
        )
        # 与签到卡同一缩放语义：clip/viewport 恒为设计画布 1600×900，
        # 输出分辨率由端点 device_scale_factor 决定（省流量无缩放、清晰 1.3x、极致 1.8x）
        render_spec = get_checkin_render_tier(
            render_tier or DEFAULT_CHECKIN_RENDER_TIER
        )
        options = {
            "full_page": True,
            "type": "jpeg",
            "quality": CHECKIN_JPEG_QUALITY,
            "clip": {
                "x": 0,
                "y": 0,
                "width": CHECKIN_CALENDAR_WIDTH,
                "height": CHECKIN_CALENDAR_HEIGHT,
            },
            "viewport": {
                "width": CHECKIN_CALENDAR_WIDTH,
                "height": CHECKIN_CALENDAR_HEIGHT,
            },
            "animations": "disabled",
        }
        if render_spec.scale_level is not None:
            options["device_scale_factor_level"] = render_spec.scale_level
        html_render = resolve_dep(self.host, "html_render")
        return await html_render(
            get_checkin_calendar_template(),
            data,
            return_url=False,
            options=options,
        )

    async def record_background(self, event: AstrMessageEvent, background: _CardBackground | None, *, owner: str = "") -> None:
        await self._backgrounds.record_background(event, background, owner=owner)

    async def restore_background(
        self, event: AstrMessageEvent, record: CheckinRecord, *, policy=None, saved=None
    ) -> _CardBackground:
        return await self._backgrounds.restore_background(
            event, record, policy=policy, saved=saved
        )

    async def prepare_background(
        self,
        event: AstrMessageEvent,
        record: CheckinRecord,
        *,
        claim_usage: bool = True,
        refresh_preview: bool = False,
        render_tier: str | None = None,
        policy=None,
        owner: str = "",
    ) -> _CardBackground | None:
        return await self._backgrounds.prepare_background(
            event,
            record,
            claim_usage=claim_usage,
            refresh_preview=refresh_preview,
            render_tier=render_tier,
            policy=policy,
            owner=owner,
        )

    def resolve_custom_background_path(self, value: str) -> Path | None:
        return self._backgrounds.resolve_custom_background_path(value)

    async def background_candidates(self, items, policy, used_ids: set[str], *, ratio: float, tolerance: float, allow_reuse: bool = False) -> tuple[list[dict], str]:
        return await self._backgrounds.background_candidates(
            items, policy, used_ids, ratio=ratio, tolerance=tolerance, allow_reuse=allow_reuse
        )

    async def background_allowed(self, illust: dict, illust_id: str, policy) -> bool:
        return await self._backgrounds.background_allowed(illust, illust_id, policy)

    async def download_pixiv_background(
        self,
        event: AstrMessageEvent,
        record: CheckinRecord,
        *,
        claim_usage: bool = True,
        preview_nonce: int = 0,
        preview_excluded_ids: set[str] | None = None,
        background_quality: str = "medium",
        _policy=None,
        owner: str = "",
    ) -> _CardBackground | None:
        return await self._backgrounds.download_pixiv_background(
            event,
            record,
            claim_usage=claim_usage,
            preview_nonce=preview_nonce,
            preview_excluded_ids=preview_excluded_ids,
            background_quality=background_quality,
            _policy=_policy,
            owner=owner,
        )

    async def download_background_for_tag(
        self,
        event: AstrMessageEvent,
        record: CheckinRecord,
        selected_tag: str,
        *,
        policy,
        claim_usage: bool,
        preview_nonce: int,
        preview_excluded_ids: set[str] | None,
        background_quality: str,
        owner: str = "",
    ) -> _CardBackground | None:
        return await self._backgrounds.download_background_for_tag(
            event,
            record,
            selected_tag,
            policy=policy,
            claim_usage=claim_usage,
            preview_nonce=preview_nonce,
            preview_excluded_ids=preview_excluded_ids,
            background_quality=background_quality,
            owner=owner,
        )

    async def save_page_cursor(self, event, source_key, state) -> None:
        await self._backgrounds.save_page_cursor(event, source_key, state)

    def background_tag_candidates(self, tag_config: object) -> list[str]:
        return self._backgrounds.background_tag_candidates(tag_config)

    async def claim_background_usage(self, event: AstrMessageEvent, illust_id: str, *, owner: str = "") -> bool:
        return await self._backgrounds.claim_background_usage(event, illust_id, owner=owner)

    async def release_background_usage(self, event: AstrMessageEvent, illust_id: str, *, owner: str = "") -> None:
        await self._backgrounds.release_background_usage(event, illust_id, owner=owner)

    async def release_background_claim(self, event: AstrMessageEvent, background: _CardBackground | None, *, owner: str = "") -> None:
        await self._backgrounds.release_background_claim(event, background, owner=owner)

    async def prepare_calendar_background(
        self,
        event: AstrMessageEvent,
        *,
        user_id: str,
        background_quality: str = "medium",
        policy=None,
    ) -> _CardBackground | None:
        return await self._backgrounds.prepare_calendar_background(
            event, user_id=user_id, background_quality=background_quality, policy=policy
        )

    async def background_used_ids(self, event: AstrMessageEvent) -> set[str]:
        return await self._backgrounds.background_used_ids(event)
