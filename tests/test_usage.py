"""固定时间窗口、占用所有权和实际 SDK 分页参数。"""

import asyncio
from contextlib import closing
from datetime import datetime
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import urlencode

from pixivpy_async import AppPixivAPI
import pytest

from astrbot_plugin_get_px.checkin.schema import upgrade_image_index_schema
from astrbot_plugin_get_px.pixiv import PixivSearchService, usage
from astrbot_plugin_get_px.pixiv.client import PixivClient, PixivPage
from astrbot_plugin_get_px.pixiv.safety import SearchOptionsSnapshot
from astrbot_plugin_get_px.pixiv.usage import ImageIndexStore
from astrbot_plugin_get_px.pixiv.query import ArtworkQuery, QueryError

pytestmark = pytest.mark.asyncio


def freeze(index, value):
    now = datetime.fromisoformat(value)
    index.today_key = lambda: now.date().isoformat()
    index.now_iso = lambda: now.isoformat(timespec="seconds")


@pytest.fixture
def index(image_index):
    freeze(image_index, "2026-11-15T23:55:00+08:00")
    return image_index


async def record(index, feature="normal", identity="42", **kwargs):
    await index.record_usage(scope="group:1", illust_id=identity, feature=feature, **kwargs)


async def claim(index, feature="normal_pending", identity="42", **kwargs):
    return await index.claim_usage(scope="group:1", illust_id=identity, feature=feature, **kwargs)


async def test_ordinary_window_is_rolling_across_midnight_and_shared_across_sources(index):
    await record(index, identity="42:0")
    freeze(index, "2026-11-16T00:04:59+08:00")
    assert await index.get_used_illust_ids("group:1") == {"42"}
    assert not await claim(index, identity="42")
    freeze(index, "2026-11-16T00:05:00+08:00")
    assert await index.get_used_illust_ids("group:1") == set()
    assert await claim(index)


async def test_checkin_uses_two_beijing_dates_and_has_independent_history(index):
    await record(index, feature="checkin")
    assert await index.get_used_illust_ids("group:1") == set()
    assert await claim(index)
    freeze(index, "2026-11-16T23:59:59+08:00")
    assert await index.get_used_illust_ids("group:1", feature="checkin") == {"42"}
    assert not await claim(index, feature="checkin_pending")
    freeze(index, "2026-11-17T00:00:00+08:00")
    assert not await index.get_used_illust_ids("group:1", feature="checkin")
    assert await claim(index, feature="checkin_pending")


async def test_ordinary_history_does_not_block_checkin_or_other_sessions(index):
    await record(index)
    assert await claim(index, feature="checkin_pending")
    assert await index.claim_usage(scope="group:2", illust_id="42", feature="normal_pending")
    assert not await claim(index)


async def test_explicit_history_exception_does_not_ignore_another_page_pending(index):
    await record(index)
    assert await claim(index, ignore_history=True)
    assert not await claim(index, ignore_history=True, identity="42:0")
    assert await claim(index, identity="42:1")


async def test_shared_pixiv_command_and_lolicon_tool_history(
    plugin, service, tool_context, event_factory, illust_factory, sender
):
    assert usage.usage_id("42:0") == usage.usage_id(42) == "42"
    assert usage.usage_id("42:1") == "42:1"
    plugin.client.query_page.return_value.items = [illust_factory(42)]
    assert not [reply async for reply in plugin.cmd_pr(event_factory(), "周")]
    plugin.config["pixiv_source"]["preferred_image_source"] = "Lolicon"
    batch = [illust_factory(f"{i}:0", pid=str(i), _source="lolicon") for i in (42, 43)]
    plugin.lolicon_client = SimpleNamespace(available=True, search=AsyncMock(return_value=batch))
    result = await service.image(tool_context, {"tag": "cat", "count": 2})
    assert result["delivery"] == {"confirmed": 1}
    assert not [reply async for reply in plugin.cmd_pd(event_factory(), "42")]
    calls = plugin.downloader.download_for_send.await_args_list
    assert [call.args[0]["id"] for call in calls] == ["42", "43:0", "42"]
    assert sender.await_count == 3


async def test_concurrent_sources_and_connections_claim_the_same_identity_once(index, tmp_path):
    other = ImageIndexStore(tmp_path)
    freeze(other, index.now_iso())
    try:
        results = await asyncio.gather(claim(index), claim(other, identity="42:0"))
        assert sorted(results) == [False, True]
    finally:
        other.close()


async def test_cleanup_preserves_checkin_while_expiring_normal_history_and_pending(index):
    await record(index, identity="1")
    await record(index, feature="checkin", identity="2")
    assert await claim(index, identity="3")
    assert await claim(index, feature="checkin_pending", identity="4")
    freeze(index, "2026-11-16T00:10:00+08:00")
    await index.cleanup_old_days()
    assert await index.get_used_illust_ids("group:1") == set()
    assert await index.get_used_illust_ids("group:1", feature="checkin") == {"2", "4"}


@pytest.mark.parametrize("old_cleanup", ["release", "record"])
async def test_expired_request_cannot_release_a_new_owners_claim(index, old_cleanup):
    freeze(index, "2026-11-15T12:00:00+08:00")
    assert await claim(index, owner="first-request")
    freeze(index, "2026-11-15T12:09:59+08:00")
    assert not await claim(index, owner="second-request")
    freeze(index, "2026-11-15T12:10:00+08:00")
    assert await claim(index, owner="second-request")
    page = dict(scope="group:1", illust_id="42", feature="normal_pending")
    if old_cleanup == "release":
        await index.release_usage(**page, owner="first-request")
    else:
        await record(index, owner="first-request")
    assert not await claim(index, owner="third-request", ignore_history=True)
    await index.release_usage(**page, owner="second-request")
    assert await claim(index, owner="third-request", ignore_history=True)


async def test_cursor_business_isolation_and_rolling_day_expiry(index):
    scope, key = "group:1", "pixiv:search:洛茜 黑丝"
    conn = index._get_conn()
    conn.execute(
        "INSERT INTO source_page_cursor (scope, source_key, page_offset, updated_at) VALUES (?, ?, ?, ?)",
        (scope, key, 90, index.now_iso()),
    )
    conn.commit()
    assert await index.get_page_cursor(scope, key) is None
    assert await index.get_page_cursor(scope, key, feature="checkin") is None
    await record(index)
    await record(index, feature="checkin")
    await index.save_page_cursor(scope, key, {"offset": 30})
    await index.save_page_cursor(scope, key, {"offset": 60}, feature="checkin")
    freeze(index, "2026-11-16T00:05:00+08:00")
    assert not await index.get_used_illust_ids(scope)
    assert await index.get_used_illust_ids(scope, feature="checkin") == {"42"}
    for feature, expected in (("normal", 30), ("checkin", 60)):
        assert await index.get_page_cursor(scope, key, feature=feature) == {"offset": expected}
    freeze(index, "2026-11-16T23:54:59+08:00")
    for feature, expected in (("normal", 30), ("checkin", 60)):
        assert await index.get_page_cursor(scope, key, feature=feature) == {"offset": expected}
    freeze(index, "2026-11-16T23:55:00+08:00")
    assert await index.get_page_cursor(scope, key) is None
    assert await index.get_page_cursor(scope, key, feature="checkin") is None
    await index.cleanup_old_days()
    assert conn.execute("SELECT COUNT(*) FROM source_page_cursor").fetchone()[0] == 0
    assert await index.get_used_illust_ids(scope, feature="checkin") == {"42"}
    await index.save_page_cursor(scope, key, {"offset": 60}, feature="checkin")
    await index.save_page_cursor(scope, key, {"offset": 30})
    await index.reset_page_cursor(scope, key)
    assert await index.get_page_cursor(scope, key) is None
    assert await index.get_page_cursor(scope, key, feature="checkin") == {"offset": 60}


@pytest.mark.parametrize("failure_at", ["cursor", "marker"])
async def test_one_time_reset_rolls_back_records_and_marker_on_failure(index, failure_at):
    await record(index)
    await index.save_page_cursor("group:1", "old", {"offset": 30})
    conn = index._get_conn()
    conn.execute("PRAGMA user_version = 0")
    conn.commit()

    def authorize(action, name, value, *_):
        deleting = action == sqlite3.SQLITE_DELETE and name == "source_page_cursor"
        marking = action == sqlite3.SQLITE_PRAGMA and name == "user_version" and value is not None
        denied = deleting if failure_at == "cursor" else marking
        return sqlite3.SQLITE_DENY if denied else sqlite3.SQLITE_OK

    conn.set_authorizer(authorize)
    try:
        with pytest.raises(sqlite3.DatabaseError):
            usage.reset_legacy_state_once(conn)
    finally:
        conn.set_authorizer(None)
    assert not conn.in_transaction
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM image_usage").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM source_page_cursor").fetchone()[0] == 1
    await index.add_blacklist_illust(illust_id="99")
    assert usage.reset_legacy_state_once(conn) == (1, 1)
    assert not await index.get_used_illust_ids("group:1")
    assert await index.get_page_cursor("group:1", "old") is None
    await record(index, identity="2")
    assert usage.reset_legacy_state_once(conn) is None
    assert await index.get_used_illust_ids("group:1") == {"2"}
    assert (await index.list_blacklist_illusts())[0]["illust_id"] == "99"


async def legacy_index(tmp_path):
    index = ImageIndexStore(tmp_path)
    await index.record_usage(scope="group:1", illust_id="1", feature="normal")
    await index.claim_usage(scope="group:1", illust_id="2", feature="checkin_pending")
    await index.add_blacklist_illust(illust_id="99")
    await index.save_page_cursor("group:1", "pixiv:recommended", {"offset": 60})
    path = index._db_path
    index.close()
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute(
            "CREATE TABLE old_cursor (scope TEXT NOT NULL, source_key TEXT NOT NULL, page_offset INTEGER NOT NULL, updated_at TEXT NOT NULL, PRIMARY KEY(scope,source_key))"
        )
        conn.execute(
            "INSERT INTO old_cursor SELECT scope,source_key,page_offset,updated_at FROM source_page_cursor"
        )
        conn.execute("DROP TABLE source_page_cursor")
        conn.execute("ALTER TABLE old_cursor RENAME TO source_page_cursor")
        conn.execute("PRAGMA user_version=1")
    return path


async def test_v1_upgrade_preserves_history_pending_blacklist_and_legacy_offset(tmp_path):
    path = await legacy_index(tmp_path)
    with closing(
        ImageIndexStore(tmp_path, schema_upgrader=upgrade_image_index_schema)
    ) as index:
        assert index._get_conn().execute("PRAGMA user_version").fetchone()[0] == 2
        assert await index.get_used_illust_ids("group:1") == {"1"}
        assert await index.get_used_illust_ids("group:1", feature="checkin") == {"2"}
        assert (await index.list_blacklist_illusts())[0]["illust_id"] == "99"
        assert await index.get_page_cursor("group:1", "pixiv:recommended") == {"offset": 60}
        await index.save_page_cursor("group:1", "pixiv:recommended", {"max_bookmark_id_for_recommend": 123})
    backups = list((tmp_path / "image_index_migration_backups").glob("*.sqlite3"))
    assert len(backups) == 1
    with closing(sqlite3.connect(backups[0])) as backup:
        assert backup.execute("PRAGMA user_version").fetchone()[0] == 1
        assert backup.execute("SELECT COUNT(*) FROM image_usage").fetchone()[0] == 2
        assert "page_params" not in {
            row[1] for row in backup.execute("PRAGMA table_info(source_page_cursor)")
        }
    with closing(
        ImageIndexStore(path.parent, schema_upgrader=upgrade_image_index_schema)
    ) as index:
        assert await index.get_page_cursor("group:1", "pixiv:recommended") == {
            "max_bookmark_id_for_recommend": 123
        }
        assert len(list((tmp_path / "image_index_migration_backups").glob("*.sqlite3"))) == 1


async def test_marker_failure_rolls_back_cursor_column_and_preserves_records(tmp_path):
    path = await legacy_index(tmp_path)
    with closing(sqlite3.connect(path)) as conn, conn:

        def authorize(action, key, value, *_):
            if action == sqlite3.SQLITE_PRAGMA and key == "user_version" and value is not None:
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        conn.set_authorizer(authorize)
        try:
            with pytest.raises(sqlite3.DatabaseError):
                upgrade_image_index_schema(conn, path)
        finally:
            conn.set_authorizer(None)
        assert not conn.in_transaction
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM image_usage").fetchone()[0] == 2
        assert "page_params" not in {row[1] for row in conn.execute("PRAGMA table_info(source_page_cursor)")}
        upgrade_image_index_schema(conn, path)
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 2


@pytest.mark.parametrize("bad", [{"url": "https://example.test"}, {"offset": -1}, {"offset": True}])
async def test_invalid_cursor_never_replaces_saved_position(index, bad):
    key = ("group:1", "pixiv:recommended")
    await index.save_page_cursor(*key, {"offset": 30})
    with pytest.raises(ValueError):
        await index.save_page_cursor(*key, bad)
    assert await index.get_page_cursor(*key) == {"offset": 30}


async def test_recommended_real_sdk_continuation_and_endpoint_validation(index):
    sdk = AppPixivAPI()
    sdk.access_token = "fixture"
    endpoint = "https://app-api.pixiv.net/v1/illust/recommended"
    params = {
        "offset": "30",
        "max_bookmark_id_for_recommend": "opaque-v1_abc",
        "viewed[0]": "12",
        "bookmark_illust_ids[]": "21,22",
        "include_ranking_label": "false",
    }
    sdk.req = AsyncMock(
        side_effect=[
            {"illusts": [{"id": 1}], "next_url": endpoint + "?" + urlencode(params)},
            {"illusts": [{"id": 2}], "next_url": None},
            {"illusts": [], "next_url": "https://example.test/v1/illust/recommended?offset=1"},
        ]
    )
    client = PixivClient("fixture")
    client._api, client._cached_token, client._expires_at = sdk, "fixture", float("inf")
    query = ArtworkQuery(mode="recommended")
    key = ("group:1", "pixiv:recommended")
    try:
        first = await client.query_page(query)
        await index.save_page_cursor(*key, first.next_params)
        second = await client.query_page(query, await index.get_page_cursor(*key))
        assert second.items == [{"id": 2}] and second.next_params is None
        request = sdk.req.await_args.kwargs
        assert request["url"] == endpoint and request["headers"]["Authorization"] == "Bearer fixture"
        assert params.items() <= {k: str(v) for k, v in request["params"].items()}.items()
        with pytest.raises(QueryError) as error:
            await client.query_page(query)
        assert error.value.code == "upstream_error" and sdk.req.await_count == 3
    finally:
        await client.close()


async def test_standalone_search_service_cursor_isolation_and_fallback(
    index, event_factory, illust_factory
):
    scope = "group:1"
    await index.save_page_cursor(scope, "pixiv:search:cat", {"offset": 30}, feature="normal")
    await index.save_page_cursor(scope, "pixiv:search:cat", {"offset": 60}, feature="checkin")
    pixiv_client = SimpleNamespace(
        api=object(),
        query_page=AsyncMock(
            side_effect=[
                PixivPage([illust_factory(10)], {"offset": 60}),
                PixivPage([]),
                PixivPage([]),
            ]
        ),
    )
    lolicon_client = SimpleNamespace(
        available=True,
        search=AsyncMock(return_value=[illust_factory(20, _source="lolicon")]),
    )
    service = PixivSearchService(
        client=pixiv_client,
        lolicon_client=lolicon_client,
        image_index=index,
        search_options=lambda: SearchOptionsSnapshot(
            preferred_source="Pixiv",
            pixiv_token_configured=True,
            pixiv_token_fingerprint="fp",
        ),
    )
    event = event_factory(group="1")
    items, count, key = await service.fetch_source_candidates(event, "cat", feature="normal")
    assert [item["id"] for item in items] == ["10"] and count == 1 and key == "pixiv:search:cat"
    assert pixiv_client.query_page.await_args.args[1] == {"offset": 30}
    # Checkin cursor remained untouched.
    assert await index.get_page_cursor(scope, "pixiv:search:cat", feature="checkin") == {"offset": 60}

    # Empty Pixiv page resets normal cursor to home, retries offset=0, then falls back to Lolicon.
    items, count, key = await service.fetch_source_candidates(event, "cat", feature="normal")
    assert [item["id"] for item in items] == ["20"] and count == 1 and key == "lolicon:search:cat"
    assert await index.get_page_cursor(scope, "pixiv:search:cat", feature="normal") is None
    assert await index.get_page_cursor(scope, "pixiv:search:cat", feature="checkin") == {"offset": 60}
    lolicon_client.search.assert_awaited_once()
