"""QQ 签到头像来源校验、默认图识别与尺寸切换。"""

import hashlib
from io import BytesIO
from urllib.parse import unquote_plus, urlsplit

from PIL import Image

_ALLOWED_AVATAR_HOSTS = frozenset(
    {
        "thirdqq.qlogo.cn",
        "q.qlogo.cn",
        "q1.qlogo.cn",
    }
)


def validate_qq_avatar_url(raw_url: str) -> str:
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


# 腾讯 qlogo.cn 在目标尺寸缺失或无自定义头像时，会以 HTTP 200 返回固定的默认企鹅图。
# 按原始文件与解码像素双重 SHA-256 精确识别，避免误判用户自行上传的 40x40 / 100x100 小图。
_QQ_DEFAULT_AVATAR_RAW_SHA256 = frozenset(
    {
        # 40x40 默认企鹅（1512 字节 JPEG；s=640/140/40/0 及 /qqapp/.../640 等缺失时返回）
        "d3b86c828178ce7a598e86eb74c8dc1b1c3948f9cbd01aece8eeb3915a7dcc06",
        # 100x100 默认企鹅（4208 字节 JPEG；s=100 及 /qqapp/.../100 缺失时返回）
        "20005763993af7e0ed37add100182e29c804d48f439befe320c3b817e25b2afa",
    }
)
_QQ_DEFAULT_AVATAR_RGB_SHA256_BY_SIZE = {
    (40, 40): "170bd4549b909d9d3c02b65e332dfb2bfae2bdee771cbda3818abfe57ed14e75",
    (100, 100): "1da43e8593f1f4e31e97ed27a4cdc4c2118018aea12c9babc25809fdba633906",
}
_QQ_AVATAR_FALLBACK_SOURCE_SIZES = frozenset(
    {"0", "1", "2", "3", "4", "5", "40", "140", "640"}
)
_QQ_AVATAR_QUERY_SIZE_PARAM_BY_PATH = {
    "/g": "s",
    "/bqqthird": "s",
    "/headimg_dl": "spec",
}


def qq_avatar_fallback_url(raw_url: str) -> str:
    """仅替换一个明确的尺寸字段，保留签名和其他查询参数的原始编码。"""
    if not validate_qq_avatar_url(raw_url):
        return ""
    parsed = urlsplit(raw_url)
    param = _QQ_AVATAR_QUERY_SIZE_PARAM_BY_PATH.get(parsed.path)
    if param:
        parts = parsed.query.split("&")
        matches = [
            i for i, part in enumerate(parts)
            if unquote_plus(part.partition("=")[0]) == param
        ]
        if len(matches) != 1:
            return ""
        i = matches[0]
        key, _, size = parts[i].partition("=")
        if key != param or size not in _QQ_AVATAR_FALLBACK_SOURCE_SIZES:
            return ""
        parts[i] = f"{param}=100"
        return parsed._replace(query="&".join(parts)).geturl()

    # qqapp 使用 appid/openid，ek_qqapp 也有单段令牌形式。
    segments = parsed.path.split("/")
    if not all(segments[1:]) or segments[-1] not in _QQ_AVATAR_FALLBACK_SOURCE_SIZES:
        return ""
    match segments:
        case ["", "qqapp" | "ek_qqapp", _, _, _] | ["", "ek_qqapp", _, _]:
            segments[-1] = "100"
            return parsed._replace(path="/".join(segments)).geturl()
        case _:
            return ""


def is_default_qq_avatar(data: bytes, size: tuple[int, int]) -> bool:
    """先匹配腾讯原图，再兼容只改变封装、像素完全相同的图片。"""
    expected = _QQ_DEFAULT_AVATAR_RGB_SHA256_BY_SIZE.get(size)
    if expected is None:
        return False
    if hashlib.sha256(data).hexdigest() in _QQ_DEFAULT_AVATAR_RAW_SHA256:
        return True
    with Image.open(BytesIO(data)) as image:
        return hashlib.sha256(image.convert("RGB").tobytes()).hexdigest() == expected
