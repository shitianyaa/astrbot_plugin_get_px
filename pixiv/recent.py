"""会话最近普通发图记录与引用消息反查（仅内存中维护，明确排除签到）。"""

from __future__ import annotations

from collections import OrderedDict, deque
from copy import deepcopy
from dataclasses import dataclass, field
import re
import time

from .catalog import artwork_record
from .safety import ContentSafetyPolicy, matched_illustration_term


_MAX_SESSIONS = 256
_MAX_BATCHES_PER_SESSION = 20
_MAX_EXCLUDED_IDS_PER_SESSION = 64
# 仅匹配普通发图固定格式，避免误匹配签到卡的“背景：... (ID: ...)”或普通聊天文本。
_NORMAL_CAPTION_ID_PATTERN = re.compile(
    r"🎨\s+[^\r\n]*?\(ID:\s*([1-9]\d*)(?::(\d+))?\)"
)
_CHECKIN_CAPTION_PATTERN = re.compile(r"背景：[^\r\n]*?\(ID:\s*[1-9]\d*\)")
_MAX_TAGS_IN_SUMMARY = 12


def summarize_sent_artwork(illust: dict, *, index: int) -> dict:
    """将已提交的普通发图作品投影为公开摘要，不含直链或本地路径。"""
    raw_id = str(illust.get("id") or "")
    pid = str(illust.get("pid") or raw_id.partition(":")[0] or "")
    if "_page" in illust and isinstance(illust.get("_page"), int) and illust["_page"] >= 1:
        page = illust["_page"]
    elif illust.get("_source") == "lolicon" and isinstance(illust.get("page"), int):
        page = illust["page"] + 1
    elif ":" in raw_id and raw_id.partition(":")[2].isdigit():
        page = int(raw_id.partition(":")[2]) + 1
    else:
        page = 1

    user = illust.get("user") if isinstance(illust.get("user"), dict) else {}
    tags: list[str] = []
    for tag in illust.get("tags") or []:
        if isinstance(tag, dict):
            name = str(tag.get("name") or "").strip()
        else:
            name = str(tag or "").strip()
        if name and name not in tags:
            tags.append(name)
            if len(tags) >= _MAX_TAGS_IN_SUMMARY:
                break

    summary: dict = {
        "index": index,
        "id": pid,
        "page": page,
        "title": str(illust.get("title") or ""),
        "author": {
            "id": str(user.get("id") or ""),
            "name": str(user.get("name") or ""),
        },
        "tags": tags,
        "source": str(illust.get("_source") or "pixiv"),
    }
    page_count = illust.get("page_count")
    if type(page_count) is int and page_count > 0:
        summary["page_count"] = page_count
    return summary


def recent_candidates(artworks: list[dict], policy: ContentSafetyPolicy):
    """先过滤缓存摘要；策略变化时必须取得安全的新详情才可返回。"""
    identity = policy.cache_identity()
    blocked = set(policy.blacklisted_illust_ids)
    for cached in artworks:
        item = cached.copy()
        previous = item.pop("_safety_identity", None)
        changed = previous is not None and previous != identity
        needs_detail = bool(item.pop("needs_detail", False))
        pid = str(item.get("id") or "").partition(":")[0]
        if pid and pid in blocked:
            continue
        if not needs_detail:
            summary = {
                "id": pid,
                "title": item.get("title", ""),
                "tags": [
                    {"name": tag} if isinstance(tag, str) else tag
                    for tag in (item.get("tags") or [])
                ],
            }
            if matched_illustration_term(summary, policy):
                continue
        yield item, needs_detail or changed, changed


def with_recent_detail(item: dict, detail: dict) -> dict:
    """仅更新已复核的公开字段，保留消息中的作品页。"""
    record = artwork_record(detail)
    author = record["author"]
    result = {
        **item,
        "title": record["title"],
        "author": {"id": author["id"], "name": author["name"]},
        "tags": record["tags"][:_MAX_TAGS_IN_SUMMARY],
        "source": "pixiv",
    }
    if "page_count" in record:
        result["page_count"] = record["page_count"]
    return result


def _reindex(artworks: list[dict]) -> list[dict]:
    normalized = []
    for idx, item in enumerate(artworks, start=1):
        copy = deepcopy(item)
        copy["index"] = idx
        normalized.append(copy)
    return normalized


@dataclass
class _RecentBatch:
    sent_at: float
    artworks: list[dict]
    message_ids: set[str] = field(default_factory=set)
    safety_identity: dict | None = None


def _extract_reply_info(event) -> tuple[bool, str, str]:
    """从当前事件中提取 (是否存在 Reply, message_id, 文本内容)。"""
    msg_obj = getattr(event, "message_obj", None)
    chain = getattr(msg_obj, "message", None)
    if not isinstance(chain, (list, tuple)):
        return False, "", ""
    for seg in chain:
        if type(seg).__name__ != "Reply":
            continue
        reply_id = str(getattr(seg, "id", "") or "").strip()
        texts: list[str] = []
        raw_text = getattr(seg, "text", None)
        if isinstance(raw_text, str) and raw_text.strip():
            texts.append(raw_text)
        sub_chain = getattr(seg, "chain", None)
        if isinstance(sub_chain, (list, tuple)):
            for child in sub_chain:
                child_text = getattr(child, "text", None)
                if isinstance(child_text, str) and child_text.strip():
                    texts.append(child_text)
        return True, reply_id, "\n".join(texts)
    return False, "", ""


class RecentArtworkStore:
    """按完整 UMO 保存最近普通发图记录，供引用反查与同作者连发使用。"""

    def __init__(
        self,
        *,
        max_sessions: int = _MAX_SESSIONS,
        max_batches: int = _MAX_BATCHES_PER_SESSION,
    ) -> None:
        self._max_sessions = max_sessions
        self._max_batches = max_batches
        self._sessions: OrderedDict[str, deque[_RecentBatch]] = OrderedDict()
        self._excluded_message_ids: OrderedDict[str, deque[str]] = OrderedDict()

    def record(
        self,
        session: str,
        artworks: list[dict],
        *,
        message_ids: tuple[str, ...] = (),
        safety_identity: dict | None = None,
    ) -> None:
        if not session or not artworks:
            return
        batches = self._sessions.get(session)
        if batches is None:
            batches = deque(maxlen=self._max_batches)
            self._sessions[session] = batches
        else:
            self._sessions.move_to_end(session)
        while len(self._sessions) > self._max_sessions:
            self._sessions.popitem(last=False)
        clean_ids = {str(mid).strip() for mid in message_ids if str(mid or "").strip()}
        batches.append(
            _RecentBatch(
                sent_at=time.monotonic(),
                artworks=deepcopy(artworks),
                message_ids=clean_ids,
                safety_identity=deepcopy(safety_identity) if safety_identity is not None else None,
            )
        )

    def record_excluded_message(self, session: str, message_id: str) -> None:
        """记录签到卡等非普通发图消息 ID，避免被引用时回落或误识别。"""
        clean_session = str(session or "").strip()
        clean_mid = str(message_id or "").strip()
        if not clean_session or not clean_mid:
            return
        excluded = self._excluded_message_ids.get(clean_session)
        if excluded is None:
            excluded = deque(maxlen=_MAX_EXCLUDED_IDS_PER_SESSION)
            self._excluded_message_ids[clean_session] = excluded
        else:
            self._excluded_message_ids.move_to_end(clean_session)
        while len(self._excluded_message_ids) > self._max_sessions:
            self._excluded_message_ids.popitem(last=False)
        if clean_mid not in excluded:
            excluded.append(clean_mid)

    def resolve_for_event(self, event, *, limit: int = 5) -> dict:
        session = str(getattr(event, "unified_msg_origin", "") or "").strip()
        safe_limit = max(1, min(int(limit), 10))
        has_reply, reply_id, reply_text = _extract_reply_info(event)
        batches = self._sessions.get(session)
        excluded_ids = self._excluded_message_ids.get(session)

        if reply_id and excluded_ids and reply_id in excluded_ids:
            return {"matched_by": "none", "artworks": []}

        if reply_id and batches:
            for batch in reversed(batches):
                if reply_id in batch.message_ids:
                    items = []
                    for artwork in batch.artworks[:safe_limit]:
                        copied = deepcopy(artwork)
                        if batch.safety_identity is not None:
                            copied["_safety_identity"] = deepcopy(batch.safety_identity)
                        items.append(copied)
                    return {
                        "matched_by": "reply_message_id",
                        "artworks": _reindex(items),
                    }

        if reply_text:
            if _CHECKIN_CAPTION_PATTERN.search(reply_text) and not _NORMAL_CAPTION_ID_PATTERN.search(reply_text):
                return {"matched_by": "none", "artworks": []}
            found = []
            seen: set[tuple[str, int]] = set()
            for match in _NORMAL_CAPTION_ID_PATTERN.finditer(reply_text):
                pid = match.group(1)
                raw_page = match.group(2)
                page = int(raw_page) + 1 if raw_page is not None else 1
                key = (pid, page)
                if key in seen:
                    continue
                seen.add(key)
                # 优先从本会话缓冲补全元数据，否则返回最小 ID+页码供上层补查详情。
                cached, batch_safety_identity = self._find_in_batches(batches, pid, page)
                if cached is not None:
                    copied = deepcopy(cached)
                    if batch_safety_identity is not None:
                        copied["_safety_identity"] = deepcopy(batch_safety_identity)
                    found.append(copied)
                else:
                    found.append(
                        {
                            "index": len(found) + 1,
                            "id": pid,
                            "page": page,
                            "needs_detail": True,
                        }
                    )
                if len(found) >= safe_limit:
                    break
            if found:
                return {"matched_by": "reply_text_id", "artworks": _reindex(found)}

        # 事件明确带了 Reply 但未命中普通发图时，不得回落到无关的最近普通发图。
        if has_reply:
            return {"matched_by": "none", "artworks": []}

        if batches:
            collected: list[dict] = []
            seen_recent: set[tuple[str, int]] = set()
            for batch in reversed(batches):
                for artwork in reversed(batch.artworks):
                    key = (str(artwork.get("id") or ""), int(artwork.get("page") or 1))
                    if not key[0] or key in seen_recent:
                        continue
                    seen_recent.add(key)
                    copied = deepcopy(artwork)
                    if batch.safety_identity is not None:
                        copied["_safety_identity"] = deepcopy(batch.safety_identity)
                    collected.append(copied)
                    if len(collected) >= safe_limit:
                        break
                if len(collected) >= safe_limit:
                    break
            if collected:
                # 恢复发送先后顺序，便于用户按“第 1 张 / 第 2 张”自然指代。
                collected.reverse()
                return {
                    "matched_by": "recent_session",
                    "artworks": _reindex(collected),
                }

        return {"matched_by": "none", "artworks": []}

    @staticmethod
    def _find_in_batches(
        batches: deque[_RecentBatch] | None, pid: str, page: int
    ) -> tuple[dict | None, dict | None]:
        if not batches:
            return None, None
        for batch in reversed(batches):
            for artwork in batch.artworks:
                if artwork.get("id") == pid and artwork.get("page") == page:
                    return artwork, batch.safety_identity
        return None, None

    def clear(self) -> None:
        self._sessions.clear()
        self._excluded_message_ids.clear()
