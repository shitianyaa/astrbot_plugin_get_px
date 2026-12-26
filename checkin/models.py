from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo


SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")
CHECKIN_SNAPSHOT_SCHEMA_VERSION = 7
CHECKIN_SNAPSHOT_SCOPE = "checkin"
CHECKIN_SNAPSHOT_PLUGIN_NAME = "astrbot_plugin_get_px"

BASE_COIN_MIN = 50
BASE_COIN_MAX = 100
BASE_AFFECTION_MIN = 0.50
BASE_AFFECTION_MAX = 1.20
STREAK_STEP_DAYS = 7
STREAK_COIN_BONUS = 10
STREAK_COIN_BONUS_MAX = 50
STREAK_AFFECTION_BONUS = 0.10
STREAK_AFFECTION_BONUS_MAX = 0.50
BOOST_MULTIPLIER = 2.0
MIN_AFFECTION = -10.0

BOOST_PRODUCTS: dict[int, int] = {
    1: 200,
    3: 500,
    7: 1000,
}

ACHIEVEMENTS: dict[str, dict[str, Any]] = {
    "first_meeting": {"title": "初见旅人", "kind": "total", "threshold": 1},
    "streak_7": {"title": "七日同行", "kind": "streak", "threshold": 7},
    "total_30": {"title": "月下常客", "kind": "total", "threshold": 30},
    "total_100": {"title": "百日珍藏", "kind": "total", "threshold": 100},
    "total_365": {"title": "周年相守", "kind": "total", "threshold": 365},
    "total_1000": {"title": "千日物语", "kind": "total", "threshold": 1000},
}


@dataclass(frozen=True)
class CheckinProfile:
    user_id: str
    coins: int
    affection: float
    total_days: int
    streak_days: int
    last_checkin_date: str
    boost_start_date: str
    boost_until_date: str
    repeat_penalty_date: str
    repeat_penalty_total: float
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class CheckinRecord:
    date_key: str
    user_id: str
    username: str
    bot_name: str
    base_coins: int
    bonus_coins: int
    coins_reward: int
    base_affection: float
    bonus_affection: float
    affection_reward: float
    boost_active: bool
    boost_multiplier: float
    total_coins_after: int
    total_affection_after: float
    total_days_after: int
    streak_days_after: int
    note: str
    background_mode: str
    background_source: str
    background_illust_id: str
    background_title: str
    background_author: str
    created_at: str
    updated_at: str
    background_quality: str = ""
    event_key: str = ""
    event_label: str = ""
    greeting: str = ""
    greeting_source: str = "local"
    greeting_attribution: str = ""
    secondary_note: str = ""
    template_version: str = field(default_factory=lambda: get_checkin_theme("default").template_version)
    theme_id: str = "default"
    render_tier: str = "省流量"


@dataclass(frozen=True)
class CheckinResult:
    profile: CheckinProfile
    record: CheckinRecord | None
    duplicate: bool
    penalty_amount: float = 0.0
    penalty_total_today: float = 0.0


@dataclass(frozen=True)
class BoostPurchaseResult:
    success: bool
    profile: CheckinProfile
    days: int
    cost: int
    message: str


@dataclass(frozen=True)
class ThemePurchaseResult:
    success: bool
    profile: CheckinProfile
    theme_id: str
    cost: int
    already_owned: bool
    message: str


@dataclass(frozen=True)
class BackgroundRefreshResult:
    success: bool
    profile: CheckinProfile
    record: CheckinRecord | None
    cost: int
    message: str


@dataclass(frozen=True)
class CheckinUserPreference:
    user_id: str
    birthday_month: int
    birthday_day: int
    birthday_source: str
    qq_birthday_checked: bool
    selected_title_id: str
    created_at: str
    updated_at: str
    current_theme_id: str = "default"

    @property
    def birthday_label(self) -> str:
        if self.birthday_month <= 0 or self.birthday_day <= 0:
            return ""
        return f"{self.birthday_month:02d}-{self.birthday_day:02d}"


@dataclass(frozen=True)
class CheckinGlobalEvent:
    event_id: int
    event_type: str
    date_value: str
    name: str
    created_by: str
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class CoinSpendResult:
    success: bool
    profile: CheckinProfile
    cost: int
    message: str


class ActiveCoinHoldError(ValueError):
    """在途取图预留与当前调账或整库导入冲突。"""


@dataclass(frozen=True)
class CoinHoldResult:
    status: str  # "acquired" | "busy" | "insufficient"
    owner: str = ""
    reserved_count: int = 0
    reserved_coins: int = 0
    balance: int = 0
    available: int = 0
    message: str = ""


@dataclass(frozen=True)
class CardBackground:
    image_path: str = ""
    mode: str = ""
    source: str = ""
    illust_id: str = ""
    title: str = ""
    author: str = ""
    illust: dict[str, Any] | None = None
    quality: str = ""
    file_size: int = 0
    # 在线图复用内联结果。命中本地缓存时仅有 data_url，不持有临时文件。
    data_url: str | None = field(default=None, repr=False, compare=False)

    @property
    def pixiv_caption(self) -> str:
        if not self.illust_id:
            return ""
        label = self.title or "无标题"
        if self.author:
            label = f"{label} / {self.author}"
        return f"背景：{label} (ID: {self.illust_id})"


# ── 签到主题定义 ──────────────────────────────────────────────────────

DEFAULT_CHECKIN_THEME_ID = "default"

@dataclass(frozen=True)
class CheckinTheme:
    theme_id: str
    code: str
    name: str
    version: int
    description: str
    price: int
    enabled: bool = True
    kicker: str = ""
    seal: str = ""
    placeholder_title: str = ""
    aliases: tuple[str, ...] = ()

    @property
    def template_version(self) -> str:
        return f"{self.theme_id}:{self.version}"

    def template_dir(self, plugin_root: Path) -> Path:
        return plugin_root / "templates" / "checkin_themes" / self.theme_id

    def preview_path(self, plugin_root: Path) -> Path:
        return self.template_dir(plugin_root) / "preview.png"

CHECKIN_THEMES: dict[str, CheckinTheme] = {
    "default": CheckinTheme(
        theme_id="default",
        code="00",
        name="米白",
        version=2,
        description="默认米白主题",
        price=0,
    ),
    "blue": CheckinTheme(
        theme_id="blue",
        code="01",
        name="蓝晒",
        version=3,
        description="钴蓝平面与利萨如曲线印记主题",
        price=1500,
        kicker="蓝晒印记 · 每日签到",
        seal="蓝晒",
        placeholder_title="蓝晒未干",
        aliases=("浅蓝",),
    ),
    "red": CheckinTheme(
        theme_id="red",
        code="02",
        name="红黑",
        version=3,
        description="高对比红黑斜切视觉主题",
        price=1500,
    ),
    "yellow": CheckinTheme(
        theme_id="yellow",
        code="03",
        name="墨鲤",
        version=3,
        description="宣纸水墨双鲤与手绘水波主题",
        price=1500,
        kicker="墨鲤双游 · 水墨签到",
        seal="双鲤",
        placeholder_title="双鲤未惊",
        aliases=("黄黑", "双鲤"),
    ),
    "spring": CheckinTheme(
        theme_id="spring",
        code="04",
        name="新柳",
        version=2,
        description="新柳入春的青绿古风主题",
        price=1500,
        kicker="新柳入卷 · 春日签到",
        seal="春册",
        placeholder_title="春山未远",
    ),
    "summer": CheckinTheme(
        theme_id="summer",
        code="05",
        name="荷风",
        version=2,
        description="荷风送香的青碧夏日主题",
        price=1500,
        kicker="荷风送香 · 夏日签到",
        seal="夏册",
        placeholder_title="荷塘未满",
    ),
    "autumn": CheckinTheme(
        theme_id="autumn",
        code="06",
        name="丹枫",
        version=2,
        description="丹枫入卷的赭金秋日主题",
        price=1500,
        kicker="丹枫入卷 · 秋日签到",
        seal="秋册",
        placeholder_title="秋山未远",
    ),
    "winter": CheckinTheme(
        theme_id="winter",
        code="07",
        name="寒梅",
        version=2,
        description="疏梅映雪的墨蓝冬日主题",
        price=1500,
        kicker="疏梅映雪 · 冬日签到",
        seal="冬册",
        placeholder_title="雪意未浓",
    ),
}

def resolve_checkin_theme(value: object) -> CheckinTheme | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    normalized = raw.lower()
    direct = CHECKIN_THEMES.get(normalized)
    if direct is not None:
        return direct
    if normalized.isdigit():
        normalized = normalized.zfill(2)
    for theme in CHECKIN_THEMES.values():
        if normalized == theme.code or raw == theme.name or raw in theme.aliases:
            return theme
    return None

def get_checkin_theme(theme_id: object) -> CheckinTheme:
    return resolve_checkin_theme(theme_id) or CHECKIN_THEMES[DEFAULT_CHECKIN_THEME_ID]


# ── 签到卡渲染画质档位 ────────────────────────────────────────────────

CHECKIN_RENDER_TIER_ECONOMY = "省流量"
CHECKIN_RENDER_TIER_CLEAR = "清晰"
CHECKIN_RENDER_TIER_ULTIMATE = "极致"
DEFAULT_CHECKIN_RENDER_TIER = CHECKIN_RENDER_TIER_ECONOMY
CHECKIN_JPEG_QUALITY = 95

@dataclass(frozen=True)
class CheckinRenderTier:
    name: str
    background_quality: str
    scale_level: str | None
    expected_size: tuple[int, int]

CHECKIN_RENDER_TIERS: dict[str, CheckinRenderTier] = {
    CHECKIN_RENDER_TIER_ECONOMY: CheckinRenderTier(
        name=CHECKIN_RENDER_TIER_ECONOMY,
        background_quality="medium",
        scale_level=None,
        expected_size=(960, 540),
    ),
    CHECKIN_RENDER_TIER_CLEAR: CheckinRenderTier(
        name=CHECKIN_RENDER_TIER_CLEAR,
        background_quality="large",
        scale_level="high",
        expected_size=(1248, 702),
    ),
    CHECKIN_RENDER_TIER_ULTIMATE: CheckinRenderTier(
        name=CHECKIN_RENDER_TIER_ULTIMATE,
        background_quality="large",
        scale_level="ultra",
        expected_size=(1728, 972),
    ),
}

_TIER_ALIASES = {
    "economy": CHECKIN_RENDER_TIER_ECONOMY,
    "low": CHECKIN_RENDER_TIER_ECONOMY,
    "normal": CHECKIN_RENDER_TIER_ECONOMY,
    "clear": CHECKIN_RENDER_TIER_CLEAR,
    "high": CHECKIN_RENDER_TIER_CLEAR,
    "ultimate": CHECKIN_RENDER_TIER_ULTIMATE,
    "ultra": CHECKIN_RENDER_TIER_ULTIMATE,
}

_FALLBACK_ORDER = (
    CHECKIN_RENDER_TIER_ULTIMATE,
    CHECKIN_RENDER_TIER_CLEAR,
    CHECKIN_RENDER_TIER_ECONOMY,
)

def normalize_checkin_render_tier(value: object) -> str:
    raw = str(value or "").strip()
    if raw in CHECKIN_RENDER_TIERS:
        return raw
    return _TIER_ALIASES.get(raw.lower(), DEFAULT_CHECKIN_RENDER_TIER)

def validate_checkin_render_tier(value: object) -> str:
    raw = str(value or "").strip()
    if raw not in CHECKIN_RENDER_TIERS:
        raise ValueError(f"invalid check-in render tier: {raw!r}")
    return raw

def get_checkin_render_tier(value: object) -> CheckinRenderTier:
    return CHECKIN_RENDER_TIERS[normalize_checkin_render_tier(value)]

def checkin_render_fallbacks(value: object) -> tuple[CheckinRenderTier, ...]:
    normalized = normalize_checkin_render_tier(value)
    start = _FALLBACK_ORDER.index(normalized)
    return tuple(CHECKIN_RENDER_TIERS[name] for name in _FALLBACK_ORDER[start:])
