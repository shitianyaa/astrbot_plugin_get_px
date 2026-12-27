"""QQ 签到头像来源校验、默认图识别与尺寸切换。"""

import hashlib
from urllib.parse import unquote_plus, urlsplit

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


# qlogo.cn 缺图时也可能返回 HTTP 200。只认已知原图，避免误判相似的自定义头像。
_QQ_DEFAULT_AVATAR_SHA256 = {
    (40, 40): "d3b86c828178ce7a598e86eb74c8dc1b1c3948f9cbd01aece8eeb3915a7dcc06",
    (100, 100): "20005763993af7e0ed37add100182e29c804d48f439befe320c3b817e25b2afa",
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
    expected = _QQ_DEFAULT_AVATAR_SHA256.get(size)
    return expected is not None and hashlib.sha256(data).hexdigest() == expected
