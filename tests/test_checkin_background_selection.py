import json
import asyncio
import sys
import tempfile
import time
import unittest

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from astrbot_plugin_get_px.checkin import background as checkin_background  # noqa: E402
from astrbot_plugin_get_px.checkin.artwork import (  # noqa: E402
    CHECKIN_PREVIEW_BACKGROUND_TTL_SECONDS,
)
from astrbot_plugin_get_px.checkin.card import CardBackground  # noqa: E402
from astrbot_plugin_get_px.pixiv.index import ImageIndexStore  # noqa: E402
from astrbot_plugin_get_px.main import GetPxPlugin  # noqa: E402

def _new_plugin():
    from astrbot_plugin_get_px.pixiv.safety import ContentSafetyPolicy
    plugin = object.__new__(GetPxPlugin)
    plugin._content_safety_policy = AsyncMock(return_value=ContentSafetyPolicy())
    return plugin



class FakeEvent:
    def get_group_id(self):
        return "20001"

    def get_sender_id(self):
        return "10001"


class FakePixivClient:
    def __init__(self, pages, search_pages=None):
        self.pages = pages
        self.search_pages = search_pages or {}
        self.recommended_offsets = []
        self.search_calls = []

    async def query_page(self, query, continuation=None):
        from astrbot_plugin_get_px.pixiv.client import PixivPage
        offset = (continuation or {}).get("offset", 0)
        if query.mode == "search":
            self.search_calls.append((query.tag, offset))
            pages = {position: values for (tag, position), values in self.search_pages.items() if tag == query.tag}
        else:
            self.recommended_offsets.append(offset)
            pages = self.pages
        next_positions = sorted(position for position in pages if position > offset)
        return PixivPage(list(pages.get(offset, [])), {"offset": next_positions[0]} if next_positions else None)


class FakeDownloader:
    def __init__(self):
        self.illust_ids = []
        self.qualities = []
        self.downgrade_limits = []

    async def download_for_send(
        self,
        illust,
        background_quality,
        timeout,
        size_limit_bytes,
        log_context,
    ):
        self.illust_ids.append(str(illust["id"]))
        self.qualities.append(background_quality)
        self.downgrade_limits.append(size_limit_bytes)
        return f"picked_{illust['id']}.jpg", background_quality, 123


def _illust(illust_id: int, *, width: int = 750, height: int = 1000) -> dict:
    return {
        "id": str(illust_id),
        "title": f"title-{illust_id}",
        "type": "illust",
        "x_restrict": 0,
        "width": width,
        "height": height,
        "user": {"name": "artist"},
        "tags": [{"name": "background"}],
    }


class CheckinBackgroundSelectionTest(unittest.IsolatedAsyncioTestCase):
    def test_restored_pixiv_page_uses_page_qualified_id(self):
        illust = {
            "id": "123",
            "meta_pages": [
                {"image_urls": {"original": "https://example/0.jpg"}},
                {"image_urls": {"original": "https://example/1.jpg"}},
            ],
        }

        selected = GetPxPlugin._select_pixiv_detail_page(illust, 1)

        self.assertIsNotNone(selected)
        self.assertEqual(selected["id"], "123:1")
        self.assertEqual(len(selected["meta_pages"]), 1)
        self.assertEqual(
            selected["meta_single_page"]["original_image_url"],
            "https://example/1.jpg",
        )

    def test_split_config_tags_accepts_common_delimiters(self):
        self.assertEqual(
            GetPxPlugin._split_config_tags(
                "alpha\uff0cbeta、gamma;delta\uff1bepsilon\nzeta"
            ),
            ["alpha", "beta", "gamma", "delta", "epsilon", "zeta"],
        )

    def test_greeting_schema_defaults_to_hitokoto(self):
        schema_path = Path(__file__).resolve().parents[1] / "_conf_schema.json"
        schema = json.loads(schema_path.read_text(encoding="utf-8"))

        basic = schema["checkin_basic"]["items"]["greeting"]["items"]
        self.assertEqual(basic["checkin_greeting_mode"]["default"], "hitokoto")
        self.assertEqual(
            basic["checkin_greeting_mode"]["options"],
            ["local", "hitokoto", "ai"],
        )
        categories = basic["checkin_hitokoto_categories"]
        self.assertEqual(categories["type"], "list")
        self.assertEqual(categories["default"], ["全部"])
        self.assertIn("动画", categories["options"])
        self.assertIn("诗词", categories["options"])

    def test_checkin_artwork_ratio_uses_fixed_closed_portrait_range(self):
        self.assertEqual(
            getattr(checkin_background, "CHECKIN_ARTWORK_TARGET_RATIO", None), 0.75
        )
        self.assertEqual(
            getattr(checkin_background, "CHECKIN_ARTWORK_TOLERANCE", None), 0.20
        )

        for ratio in (0.60, 0.75, 0.90):
            with self.subTest(ratio=ratio):
                self.assertTrue(
                    checkin_background.aspect_ratio_matches(
                        _illust(1, width=round(ratio * 100), height=100),
                        0.75,
                        0.20,
                    )
                )

        for ratio in (0.59, 1.0, 1.77):
            with self.subTest(ratio=ratio):
                self.assertFalse(
                    checkin_background.aspect_ratio_matches(
                        _illust(1, width=round(ratio * 100), height=100),
                        0.75,
                        0.20,
                    )
                )

    async def test_invalid_custom_background_falls_back_to_pixiv(self):
        with tempfile.TemporaryDirectory() as tmp:
            plugin = _new_plugin()
            plugin.config = {
                "checkin_background_mode": "custom",
                "checkin_custom_background": str(Path(tmp) / "missing.jpg"),
            }

            async def fake_download(
                event,
                record,
                *,
                claim_usage=True,
                preview_nonce=0,
                preview_excluded_ids=None,
                background_quality="medium",
                _policy=None,
            ):
                self.assertTrue(claim_usage)
                return CardBackground(
                    image_path="picked.jpg",
                    mode="pixiv_daily",
                    source="pixiv:recommended",
                    illust_id="42",
                )

            plugin._download_checkin_pixiv_background = fake_download

            background = await plugin._prepare_checkin_background(
                FakeEvent(),
                SimpleNamespace(date_key="2026-05-26", user_id="10001"),
            )

            self.assertEqual(background.mode, "pixiv_daily")
            self.assertEqual(background.illust_id, "42")

    async def test_preview_background_refreshes_for_five_minutes_without_index_writes(
        self,
    ):
        with tempfile.TemporaryDirectory() as tmp:
            plugin = _new_plugin()
            plugin.config = {
                "checkin_background_mode": "pixiv_daily",
                "pixiv_refresh_token": "token",
                "filter_manga": True,
                "image_quality": "large",
                "request_timeout": 30.0,
                "auto_downgrade_original_mb": 3.0,
            }
            plugin.image_index = ImageIndexStore(tmp)
            plugin.downloader = FakeDownloader()
            plugin.client = FakePixivClient({0: [_illust(70), _illust(71)]})
            record = SimpleNamespace(date_key="2026-07-12", user_id="10001")

            try:
                first = await plugin._prepare_checkin_background(
                    FakeEvent(),
                    record,
                    claim_usage=False,
                    refresh_preview=True,
                )
                second = await plugin._prepare_checkin_background(
                    FakeEvent(),
                    record,
                    claim_usage=False,
                    refresh_preview=True,
                )
                plugin._checkin_preview_background_ids["10001"] = [
                    (illust_id, created_at - 301.0)
                    for illust_id, created_at in plugin._checkin_preview_background_ids[
                        "10001"
                    ]
                ]
                third = await plugin._prepare_checkin_background(
                    FakeEvent(),
                    record,
                    claim_usage=False,
                    refresh_preview=True,
                )

                self.assertNotEqual(first.illust_id, second.illust_id)
                self.assertIn(third.illust_id, {"70", "71"})
                self.assertEqual(
                    len(plugin._checkin_preview_background_ids["10001"]), 1
                )
                self.assertEqual(
                    await plugin.image_index.get_used_illust_ids(
                        "group:20001", "pixiv:recommended", feature="checkin"
                    ),
                    set(),
                )
                self.assertEqual(plugin.client.recommended_offsets, [0, 0, 0])
                self.assertEqual(plugin.downloader.qualities, ["medium"] * 3)
                self.assertEqual(plugin.downloader.downgrade_limits, [0] * 3)
            finally:
                plugin.image_index.close()

    async def test_preview_background_prunes_expired_users(self):
        plugin = _new_plugin()
        plugin.config = {"checkin_background_mode": "pixiv_daily"}
        plugin._checkin_preview_background_ids = {
            "expired": [("1", 0.0)],
        }
        plugin._download_checkin_pixiv_background = AsyncMock(
            return_value=CardBackground(mode="fallback", source="fallback")
        )

        with patch(
            "astrbot_plugin_get_px.checkin.artwork.time.monotonic",
            return_value=CHECKIN_PREVIEW_BACKGROUND_TTL_SECONDS + 1.0,
        ):
            await plugin._prepare_checkin_background(
                FakeEvent(),
                SimpleNamespace(date_key="2026-07-12", user_id="10001"),
                claim_usage=False,
                refresh_preview=True,
            )

        self.assertNotIn("expired", plugin._checkin_preview_background_ids)

    async def test_checkin_background_tries_remaining_configured_tags(self):
        with tempfile.TemporaryDirectory() as tmp:
            plugin = _new_plugin()
            plugin.config = {
                "pixiv_refresh_token": "token",
                "filter_manga": True,
                "checkin_background_tag": "empty\uff0cavailable",
                "request_timeout": 30.0,
            }
            plugin.image_index = ImageIndexStore(tmp)
            plugin.downloader = FakeDownloader()
            plugin.client = FakePixivClient(
                {}, search_pages={("available", 0): [_illust(72)]}
            )
            try:
                with patch(
                    "astrbot_plugin_get_px.checkin.artwork.random.shuffle",
                    side_effect=lambda tags: None,
                ):
                    background = await plugin._download_checkin_pixiv_background(
                        FakeEvent(),
                        SimpleNamespace(date_key="2026-07-12", user_id="10001"),
                        claim_usage=False,
                        preview_nonce=1,
                    )
                self.assertIsNotNone(background)
                self.assertEqual(background.source, "pixiv:search:available")
                self.assertEqual(
                    plugin.client.search_calls,
                    [("empty", 0), ("available", 0)],
                )
            finally:
                plugin.image_index.close()

    async def test_checkin_background_skips_page_used_by_index(self):
        with tempfile.TemporaryDirectory() as tmp:
            plugin = _new_plugin()
            plugin.config = {
                "pixiv_refresh_token": "token",
                "filter_manga": True,
                "image_quality": "large",
                "request_timeout": 30.0,
                "auto_downgrade_original_mb": 3.0,
            }
            plugin.image_index = ImageIndexStore(tmp)
            plugin.downloader = FakeDownloader()
            plugin.client = FakePixivClient(
                {
                    0: [_illust(i) for i in range(20)],
                    20: [_illust(20), _illust(21)],
                }
            )

            try:
                for illust_id in range(20):
                    await plugin.image_index.record_usage(
                        scope="group:20001",
                        source_key="pixiv:recommended",
                        illust_id=str(illust_id),
                        feature="checkin",
                        user_id="10001",
                    )

                background = await plugin._download_checkin_pixiv_background(
                    FakeEvent(),
                    SimpleNamespace(date_key="2026-05-26", user_id="10001"),
                )

                self.assertIsNotNone(background)
                self.assertEqual(background.illust_id, "20")
                self.assertEqual(plugin.client.recommended_offsets, [0, 20])
            finally:
                plugin.image_index.close()

    async def test_checkin_background_claim_can_be_released(self):
        with tempfile.TemporaryDirectory() as tmp:
            plugin = _new_plugin()
            plugin.config = {
                "pixiv_refresh_token": "token",
                "filter_manga": True,
                "image_quality": "large",
                "request_timeout": 30.0,
                "auto_downgrade_original_mb": 3.0,
            }
            plugin.image_index = ImageIndexStore(tmp)
            plugin.downloader = FakeDownloader()
            plugin.client = FakePixivClient({0: [_illust(30)]})

            try:
                background = await plugin._download_checkin_pixiv_background(
                    FakeEvent(),
                    SimpleNamespace(date_key="2026-05-26", user_id="10001"),
                )

                self.assertIsNotNone(background)
                self.assertEqual(
                    await plugin.image_index.get_used_illust_ids(
                        "group:20001", "pixiv:recommended", feature="checkin"
                    ),
                    {"30"},
                )

                await plugin._release_checkin_background_claim(FakeEvent(), background)

                self.assertEqual(
                    await plugin.image_index.get_used_illust_ids(
                        "group:20001", "pixiv:recommended", feature="checkin"
                    ),
                    set(),
                )
            finally:
                plugin.image_index.close()

    async def test_cancelled_background_download_releases_claim(self):
        class CancelledDownloader(FakeDownloader):
            async def download_for_send(self, *args, **kwargs):
                raise asyncio.CancelledError

        with tempfile.TemporaryDirectory() as tmp:
            plugin = _new_plugin()
            plugin.config = {
                "pixiv_refresh_token": "token",
                "filter_manga": True,
                "request_timeout": 30.0,
            }
            plugin.image_index = ImageIndexStore(tmp)
            plugin.downloader = CancelledDownloader()
            plugin.client = FakePixivClient({0: [_illust(31)]})

            try:
                with self.assertRaises(asyncio.CancelledError):
                    await plugin._download_checkin_pixiv_background(
                        FakeEvent(),
                        SimpleNamespace(date_key="2026-05-26", user_id="10001"),
                    )
                self.assertEqual(
                    await plugin.image_index.get_used_illust_ids(
                        "group:20001", "pixiv:recommended", feature="checkin"
                    ),
                    set(),
                )
            finally:
                plugin.image_index.close()

    async def test_landscape_only_page_advances_to_portrait_page(self):
        with tempfile.TemporaryDirectory() as tmp:
            plugin = _new_plugin()
            plugin.config = {
                "pixiv_refresh_token": "token",
                "filter_manga": True,
                "image_quality": "large",
                "request_timeout": 30.0,
                "auto_downgrade_original_mb": 3.0,
            }
            plugin.image_index = ImageIndexStore(tmp)
            plugin.downloader = FakeDownloader()
            plugin.client = FakePixivClient(
                {
                    0: [_illust(i, width=1600, height=900) for i in range(20)],
                    20: [_illust(20)],
                }
            )

            try:
                background = await plugin._download_checkin_pixiv_background(
                    FakeEvent(),
                    SimpleNamespace(date_key="2026-05-26", user_id="10001"),
                )

                self.assertIsNotNone(background)
                self.assertEqual(background.illust_id, "20")
                self.assertEqual(plugin.client.recommended_offsets, [0, 20])
                self.assertEqual(plugin.downloader.illust_ids, ["20"])
            finally:
                plugin.image_index.close()

    async def test_pixiv_fallback_resumes_from_persisted_cursor(self):
        with tempfile.TemporaryDirectory() as tmp:
            plugin = _new_plugin()
            plugin.config = {
                "filter_manga": True,
                "request_timeout": 30.0,
            }
            plugin.image_index = ImageIndexStore(tmp)
            plugin.downloader = FakeDownloader()
            plugin.client = FakePixivClient(
                {
                    40: [
                        _illust(40 + i, width=1600, height=900)
                        for i in range(20)
                    ],
                    60: [_illust(60)],
                }
            )
            try:
                await plugin.image_index.save_page_cursor(
                    "group:20001", "pixiv:recommended", {"offset": 40}, feature="checkin"
                )

                background = await plugin._download_checkin_pixiv_background(
                    FakeEvent(),
                    SimpleNamespace(date_key="2026-05-26", user_id="10001"),
                )

                self.assertIsNotNone(background)
                self.assertEqual(background.illust_id, "60")
                self.assertEqual(plugin.client.recommended_offsets, [40, 60])
            finally:
                plugin.image_index.close()

    async def test_lolicon_background_restore_uses_pixiv_page_when_token_exists(self):
        class DetailClient(FakePixivClient):
            def __init__(self):
                super().__init__({})
                self.detail_calls = []

            async def illust_detail(self, illust_id):
                self.detail_calls.append(illust_id)
                return {
                    "id": illust_id,
                    "title": "title",
                    "x_restrict": 0,
                    "width": 750,
                    "height": 1000,
                    "user": {"name": "artist"},
                    "meta_pages": [
                        {"image_urls": {"original": "page-0.jpg"}},
                        {"image_urls": {"original": "page-1.jpg"}},
                    ],
                }

        class RecordingDownloader(FakeDownloader):
            def __init__(self):
                super().__init__()
                self.last_illust = None

            async def download_for_send(self, illust, *args, **kwargs):
                self.last_illust = illust
                return await super().download_for_send(illust, *args, **kwargs)

        with tempfile.TemporaryDirectory() as tmp:
            plugin = _new_plugin()
            plugin.config = {
                "pixiv_refresh_token": "token",
                "request_timeout": 30.0,
            }
            plugin.image_index = ImageIndexStore(tmp)
            plugin.client = DetailClient()
            plugin.downloader = RecordingDownloader()
            record = SimpleNamespace(
                background_mode="pixiv_daily",
                background_source="lolicon:random",
                background_illust_id="123:1",
                background_title="title",
                background_author="artist",
            )
            try:
                background = await plugin._restore_checkin_background(
                    FakeEvent(), record
                )

                self.assertEqual(plugin.client.detail_calls, [123])
                self.assertEqual(
                    plugin.downloader.last_illust["meta_single_page"][
                        "original_image_url"
                    ],
                    "page-1.jpg",
                )
                self.assertEqual(background.illust_id, "123:1")
                self.assertEqual(background.mode, "pixiv_daily")
            finally:
                plugin.image_index.close()

    async def test_all_landscape_pages_use_fallback_without_downloading(self):
        with tempfile.TemporaryDirectory() as tmp:
            plugin = _new_plugin()
            plugin.config = {
                "pixiv_refresh_token": "token",
                "filter_manga": True,
                "image_quality": "large",
                "request_timeout": 30.0,
                "auto_downgrade_original_mb": 3.0,
            }
            plugin.image_index = ImageIndexStore(tmp)
            plugin.downloader = FakeDownloader()
            plugin.client = FakePixivClient(
                {
                    offset: [
                        _illust(offset + i, width=1600, height=900) for i in range(20)
                    ]
                    for offset in (0, 20, 40, 60, 80)
                }
            )

            try:
                background = await plugin._prepare_checkin_background(
                    FakeEvent(),
                    SimpleNamespace(date_key="2026-05-26", user_id="10001"),
                )

                self.assertEqual(background.mode, "fallback")
                self.assertEqual(plugin.client.recommended_offsets, [0, 20, 40, 60, 80])
                self.assertEqual(plugin.downloader.illust_ids, [])
            finally:
                plugin.image_index.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("tagged_used", [False, True])
async def test_cold_checkin_tag_falls_back_to_untagged_with_same_rules(tmp_path, tagged_used):
    from astrbot_plugin_get_px.pixiv.safety import ContentSafetyPolicy

    plugin = _new_plugin()
    plugin.config = {"checkin_background_tag": "cold", "filter_manga": True}
    plugin._content_safety_policy.return_value = ContentSafetyPolicy(
        custom_terms=("blocked",), blacklisted_illust_ids=("3",),
    )
    plugin.image_index = ImageIndexStore(tmp_path)
    plugin.downloader = FakeDownloader()
    plugin.client = FakePixivClient(
        {0: [
            _illust(1), dict(_illust(2), x_restrict=1), _illust(3),
            _illust(4, width=1600, height=900),
            dict(_illust(5), tags=[{"name": "blocked"}]), _illust(6),
        ]},
        search_pages={("cold", 0): [_illust(1)]} if tagged_used else {},
    )
    try:
        await plugin.image_index.record_usage(
            scope="group:20001", source_key="other-tag", illust_id="1", feature="checkin",
        )
        background = await plugin._prepare_checkin_background(
            FakeEvent(), SimpleNamespace(date_key="2026-11-15", user_id="10001"),
        )
        assert background.illust_id == "6"
        assert plugin.downloader.illust_ids == ["6"]
        assert plugin.client.recommended_offsets == [0]
        assert len(plugin.client.search_calls) == 1
        assert await plugin.image_index.get_used_illust_ids("group:20001", "any", feature="checkin") == {"1", "6"}
        assert not await plugin.image_index.get_used_illust_ids("group:20001", "any")
        plugin._content_safety_policy.assert_awaited_once()
    finally:
        plugin.image_index.close()


@pytest.mark.asyncio
async def test_all_tags_and_untagged_fallback_remain_bounded_and_use_placeholder(tmp_path):
    plugin = _new_plugin()
    plugin.config = {"checkin_background_tag": "alpha,beta", "filter_manga": True}
    plugin.image_index = ImageIndexStore(tmp_path)
    plugin.downloader = FakeDownloader()
    plugin.client = FakePixivClient({
        offset: [_illust(offset + i, width=1600, height=900) for i in range(20)]
        for offset in (0, 20, 40, 60, 80)
    })
    try:
        with patch("astrbot_plugin_get_px.checkin.artwork.random.shuffle", side_effect=lambda tags: tags.reverse()):
            background = await plugin._prepare_checkin_background(
                FakeEvent(), SimpleNamespace(date_key="2026-11-15", user_id="10001"),
            )
        assert background.mode == "fallback"
        assert plugin.client.search_calls == [("beta", 0), ("alpha", 0)]
        assert plugin.client.recommended_offsets == [0, 20, 40, 60, 80]
        assert not plugin.downloader.illust_ids
        assert not await plugin.image_index.get_used_illust_ids("group:20001", "any", feature="checkin")
    finally:
        plugin.image_index.close()


@pytest.mark.asyncio
async def test_untagged_preview_keeps_recent_exclusions_without_claiming_usage(tmp_path):
    plugin = _new_plugin()
    plugin.config = {"checkin_background_tag": "cold", "filter_manga": True}
    plugin.image_index = ImageIndexStore(tmp_path)
    plugin.downloader = FakeDownloader()
    plugin.client = FakePixivClient({0: [_illust(1), _illust(2)]})
    plugin._checkin_preview_background_ids = {"10001": [("1", time.monotonic())]}
    try:
        background = await plugin._prepare_checkin_background(
            FakeEvent(), SimpleNamespace(date_key="2026-11-15", user_id="10001"),
            claim_usage=False, refresh_preview=True,
        )
        assert background.illust_id == "2"
        assert plugin.downloader.illust_ids == ["2"]
        assert not await plugin.image_index.get_used_illust_ids("group:20001", "any", feature="checkin")
        assert not plugin.image_index._get_conn().execute("SELECT 1 FROM source_page_cursor").fetchone()
    finally:
        plugin.image_index.close()


@pytest.mark.asyncio
async def test_preview_normalizes_lolicon_first_page_recent_exclusions(tmp_path):
    plugin = _new_plugin()
    plugin.config = {"filter_manga": True}
    plugin.image_index = ImageIndexStore(tmp_path)
    plugin.downloader = FakeDownloader()
    plugin.client = FakePixivClient({0: [dict(_illust(123), id="123:0", pid="123")]})
    record = SimpleNamespace(date_key="2026-11-15", user_id="10001")
    try:
        first = await plugin._prepare_checkin_background(FakeEvent(), record, claim_usage=False, refresh_preview=True)
        second = await plugin._prepare_checkin_background(FakeEvent(), record, claim_usage=False, refresh_preview=True)
        assert first.illust_id == "123:0" and second.mode == "fallback"
        assert plugin.downloader.illust_ids == ["123:0"]
    finally:
        plugin.image_index.close()


@pytest.mark.asyncio
async def test_checkin_empty_pages_preserve_next_position_after_batch_budget(tmp_path):
    plugin = _new_plugin()
    plugin.config = {"filter_manga": True}
    plugin.image_index = ImageIndexStore(tmp_path)
    plugin.downloader = FakeDownloader()
    plugin.client = FakePixivClient({**{offset: [] for offset in (0, 30, 60, 90, 120)}, 150: [_illust(6)]})
    record = SimpleNamespace(date_key="2026-11-15", user_id="10001")
    try:
        first = await plugin._prepare_checkin_background(FakeEvent(), record)
        assert first.mode == "fallback"
        assert await plugin.image_index.get_page_cursor("group:20001", "pixiv:recommended", feature="checkin") == {"offset": 150}
        second = await plugin._prepare_checkin_background(FakeEvent(), record)
        assert second.illust_id == "6"
        assert plugin.client.recommended_offsets == [0, 30, 60, 90, 120, 150]
    finally:
        plugin.image_index.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("candidate_count", [1, 2])
async def test_checkin_last_candidate_success_saves_next_page_and_terminal_reset(tmp_path, candidate_count):
    plugin = _new_plugin()
    plugin.config = {"filter_manga": True}
    plugin.image_index = ImageIndexStore(tmp_path)
    plugin.downloader = FakeDownloader()
    plugin.downloader.download_for_send = AsyncMock(side_effect=
        [OSError("fixture download failure")] * (candidate_count - 1)
        + [("picked.jpg", "medium", 123)] * 2
    )
    plugin.client = FakePixivClient({
        30: [_illust(value) for value in range(1, candidate_count + 1)],
        60: [_illust(9)],
    })
    record = SimpleNamespace(date_key="2026-11-15", user_id="10001")
    await plugin.image_index.save_page_cursor("group:20001", "pixiv:recommended", {"offset": 30}, feature="checkin")
    try:
        first = await plugin._prepare_checkin_background(FakeEvent(), record)
        assert first.illust_id in {str(value) for value in range(1, candidate_count + 1)}
        assert await plugin.image_index.get_page_cursor("group:20001", "pixiv:recommended", feature="checkin") == {"offset": 60}
        second = await plugin._prepare_checkin_background(FakeEvent(), record)
        assert second.illust_id == "9"
        assert await plugin.image_index.get_page_cursor("group:20001", "pixiv:recommended", feature="checkin") is None
        assert plugin.client.recommended_offsets == [30, 60]
    finally:
        plugin.image_index.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("candidate_count,success_attempt,preview", [(2, 1, False), (9, 8, False), (1, 1, True)])
async def test_checkin_success_preserves_cursor_with_candidates_remaining_or_preview(tmp_path, candidate_count, success_attempt, preview):
    plugin = _new_plugin()
    plugin.config = {"filter_manga": True}
    plugin.image_index = ImageIndexStore(tmp_path)
    plugin.downloader = FakeDownloader()
    plugin.downloader.download_for_send = AsyncMock(side_effect=
        [OSError("fixture download failure")] * (success_attempt - 1)
        + [("picked.jpg", "medium", 123)]
    )
    start = 0 if preview else 30
    plugin.client = FakePixivClient({start: [_illust(value) for value in range(1, candidate_count + 1)], 60: [_illust(99)]})
    await plugin.image_index.save_page_cursor("group:20001", "pixiv:recommended", {"offset": 30}, feature="checkin")
    try:
        background = await plugin._prepare_checkin_background(
            FakeEvent(), SimpleNamespace(date_key="2026-11-15", user_id="10001"),
            claim_usage=not preview, refresh_preview=preview,
        )
        assert background.mode == "pixiv_daily"
        assert await plugin.image_index.get_page_cursor("group:20001", "pixiv:recommended", feature="checkin") == {"offset": 30}
        assert plugin.client.recommended_offsets == [start]
        assert plugin.downloader.download_for_send.await_count == success_attempt
    finally:
        plugin.image_index.close()


@pytest.mark.asyncio
async def test_cancelled_cursor_save_releases_downloaded_background_and_claim(tmp_path):
    plugin = _new_plugin()
    plugin.config = {"filter_manga": True}
    plugin.image_index = ImageIndexStore(tmp_path)
    plugin.client = FakePixivClient({0: [_illust(1)], 30: [_illust(2)]})
    path = tmp_path / "picked.jpg"
    path.write_bytes(b"fixture")
    plugin.downloader = SimpleNamespace(download_for_send=AsyncMock(return_value=(str(path), "medium", 123)))
    plugin._save_checkin_page_cursor = AsyncMock(side_effect=asyncio.CancelledError)
    try:
        with pytest.raises(asyncio.CancelledError):
            await plugin._prepare_checkin_background(FakeEvent(), SimpleNamespace(date_key="2026-11-15", user_id="10001"))
        assert not path.exists()
        assert not await plugin.image_index.get_used_illust_ids("group:20001", "any", feature="checkin")
    finally:
        plugin.image_index.close()


if __name__ == "__main__":
    unittest.main()
