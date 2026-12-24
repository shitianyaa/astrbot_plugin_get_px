"""协议回执、计费事务、文件寿命和上游连接。"""

import asyncio
import socket
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import aiohttp
from aiohttp_socks import ProxyConnector
from aiocqhttp.exceptions import ActionFailed
from astrbot.api.message_components import Image as Segment
from PIL import Image
import pytest

from astrbot_plugin_get_px.main import GetPxPlugin
from astrbot_plugin_get_px.pixiv.client import PixivClient
from astrbot_plugin_get_px.pixiv.delivery import DeliveryStatus, send_once
from astrbot_plugin_get_px.pixiv.discovery import DiscoveryService
from astrbot_plugin_get_px.pixiv.downloader import ImageDownloader, ImageSizeLimitError
from astrbot_plugin_get_px.pixiv.lolicon import LoliconClient
from astrbot_plugin_get_px.pixiv.network import (
    NETWORK_ERRORS,
    NetworkRouting,
    PROXY_ALL,
    PROXY_SKIP_LOLICON,
    create_http_session,
)
from astrbot_plugin_get_px.pixiv.query import QueryError


pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize(
    "receipt, expected",
    [
        ({"message_id": 1}, DeliveryStatus.CONFIRMED),
        (None, DeliveryStatus.ACCEPTED),
        (TimeoutError(), DeliveryStatus.TIMED_OUT),
        (RuntimeError("ambiguous"), DeliveryStatus.UNKNOWN),
        (ActionFailed({"retcode": 1200, "message": "Timeout: NTEvent sendMsg"}), DeliveryStatus.TIMED_OUT),
        (None, DeliveryStatus.FAILED),
    ],
)
async def test_only_one_submission_for_ambiguous_outcomes(tmp_path, event_factory, receipt, expected):
    path = tmp_path / "page.jpg"
    if expected is not DeliveryStatus.FAILED:
        Image.new("RGB", (8, 8)).save(path)
    event = event_factory()
    event.bot.call_action = AsyncMock(side_effect=[receipt])
    status = await send_once(event, [Segment.fromFileSystem(str(path))], context="test")
    assert status is expected
    assert event.bot.call_action.await_count == int(expected is not DeliveryStatus.FAILED)
    event.send.assert_not_awaited()


async def test_explicit_path_error_switches_to_inline_once(tmp_path, event_factory):
    path = tmp_path / "page.png"
    Image.new("RGB", (8, 8)).save(path)
    event = event_factory()
    error = ActionFailed({"status": "failed", "retcode": 1200, "message": "路径不存在"})
    event.bot.call_action = AsyncMock(side_effect=[error, {"message_id": 42}])
    assert await send_once(event, [Segment.fromFileSystem(str(path))], context="test") is DeliveryStatus.CONFIRMED
    first, retry = event.bot.call_action.await_args_list
    assert first.kwargs["message"][0]["data"]["file"] == path.resolve().as_uri()
    assert retry.kwargs["message"][0]["data"]["file"].startswith("base64://")


@pytest.mark.parametrize("mode", ["single", "forward"])
@pytest.mark.parametrize(
    "status, charged, pending",
    [
        (DeliveryStatus.CONFIRMED, True, False),
        (DeliveryStatus.ACCEPTED, True, True),
        (DeliveryStatus.TIMED_OUT, True, True),
        (DeliveryStatus.UNKNOWN, False, True),
        (DeliveryStatus.FAILED, False, False),
    ],
)
async def test_delivery_controls_charge_claim_and_retry(
    service, tool_context, plugin, sender, store, image_index, status, charged, pending, mode
):
    sender.return_value = status
    result = await service.image(tool_context, {"mode": "artwork", "targets": [{"artwork": "1"}], "send_mode": mode})
    assert result["delivery"] == {status.value: 1}
    assert result["settlement"] == ("completed" if charged else "not_required")
    assert result["retry_allowed"] is (status is DeliveryStatus.FAILED)
    scope = plugin._event_scope(tool_context.context.event)
    used = await image_index.get_used_illust_ids(scope)
    assert used == (set() if status is DeliveryStatus.FAILED else {"1"})
    assert bool(await image_index.get_used_illust_ids(scope, ignore_history=True)) is pending
    assert plugin.downloader.defer_cleanup.called is pending
    if status is not DeliveryStatus.FAILED:
        repeated = await service.image(tool_context, {"mode": "artwork", "targets": [{"artwork": "1"}]})
        assert repeated["duplicate_call"]
    sender.assert_awaited_once()
    assert (await store.find_profile("10001")).coins == (80 if charged else 100)


@pytest.mark.parametrize("entry", ["command", "tool"])
async def test_mixed_batch_bills_original_price(plugin, service, tool_context, store, sender, entry):
    outcomes = iter([DeliveryStatus.CONFIRMED, DeliveryStatus.TIMED_OUT, DeliveryStatus.FAILED])

    async def deliver(*args, **kwargs):
        plugin.config["pixiv_source"]["p_coin_cost"] = 95
        plugin.config["checkin_basic"]["checkin_enabled"] = False
        return next(outcomes)

    sender.side_effect = deliver
    if entry == "command":
        assert not [reply async for reply in plugin.cmd_p(tool_context.context.event, "cat 3")]
    else:
        result = await service.image(tool_context, {"count": 3, "send_mode": "single"})
        assert result["delivery"] == {"confirmed": 1, "timed_out": 1, "failed": 1}
        assert result["settlement"] == "completed"
    assert sender.await_count == 3
    assert (await store.find_profile("10001")).coins == 60


async def test_paid_user_lock_survives_repeated_cancellation(
    plugin, service, tool_context, store, sender, event_factory
):
    started, release = asyncio.Event(), asyncio.Event()
    spend = store.spend_coins

    async def settle(**kwargs):
        started.set()
        await release.wait()
        return await spend(**kwargs)

    store.spend_coins = AsyncMock(side_effect=settle)
    task = asyncio.create_task(service.image(tool_context, {}))
    try:
        await asyncio.wait_for(started.wait(), 3)
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        other = SimpleNamespace(context=SimpleNamespace(event=event_factory()), tool_call_timeout=60)
        busy = await service.image(other, {})
        assert not busy["delivery"] and "正在执行" in busy["message"]
        assert plugin._paid_image_users == {"10001"}
        sender.assert_awaited_once()
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert not plugin._paid_image_users
    store.spend_coins.assert_awaited_once_with(user_id="10001", cost=20)
    assert (await store.find_profile("10001")).coins == 80


def session_for(response):
    session = MagicMock(closed=False)
    session.get.return_value.__aenter__.return_value = response
    return session


@pytest.mark.parametrize("declared", [11, None])
@pytest.mark.parametrize("hard", [True, False])
async def test_size_cap_stops_stream_and_removes_partial_file(tmp_path, monkeypatch, declared, hard):
    consumed = []

    async def chunks(size):
        for chunk in (b"12345", b"678901", b"unread"):
            consumed.append(chunk)
            yield chunk

    response = SimpleNamespace(status=200, content_length=declared, content=SimpleNamespace(iter_chunked=chunks))
    downloader = ImageDownloader(temp_dir=tmp_path)
    downloader._ensure_session = Mock(return_value=session_for(response))
    if hard:
        monkeypatch.setattr("astrbot_plugin_get_px.pixiv.downloader.MAX_DOWNLOAD_BYTES", 10)
    with pytest.raises(RuntimeError if hard else ImageSizeLimitError):
        await downloader.download("https://example.invalid/a.jpg", timeout=5, size_limit_bytes=0 if hard else 10)
    assert len(consumed) == (0 if declared else 2)
    assert not list(tmp_path.iterdir())


async def test_strict_quality_allows_proxy_retry_but_no_smaller_image(illust_factory):
    dl = ImageDownloader(lolicon_image_proxy_origins=["https://i.pixiv.re"])
    work = illust_factory(_source="lolicon")
    dl.download = AsyncMock(side_effect=RuntimeError("HTTP 404"))

    async def fetch():
        await dl.download_for_send(
            work,
            "original",
            timeout=5,
            size_limit_bytes=0,
            log_context="test",
            allow_quality_fallback=False,
        )

    with pytest.raises(RuntimeError):
        await fetch()
    assert [call.args[0] for call in dl.download.await_args_list] == [
        "https://i.pixiv.re/1_p0.jpg",
        "https://i.pximg.net/1_p0.jpg",
    ]
    dl.download.reset_mock()
    dl.download.side_effect = ImageSizeLimitError("oversize")
    with pytest.raises(ImageSizeLimitError):
        await fetch()
    dl.download.assert_awaited_once()
    work["meta_single_page"] = {}
    dl.download.reset_mock()
    with pytest.raises(RuntimeError, match="无可下载 URL"):
        await fetch()
    dl.download.assert_not_awaited()


async def test_deferred_cleanup_survives_restart_and_skips_unrelated_files(tmp_path, monkeypatch):
    path = tmp_path / "get_px_pending.jpg"
    unrelated = tmp_path / "other.jpg"
    for file in (path, unrelated):
        file.write_bytes(b"fixture")
    dl = ImageDownloader(temp_dir=tmp_path)
    dl.defer_cleanup(str(path))
    await dl.close()
    assert path.exists()
    restarted = ImageDownloader(temp_dir=tmp_path)
    sleep = AsyncMock()
    monkeypatch.setattr("astrbot_plugin_get_px.pixiv.downloader.asyncio.sleep", sleep)
    await restarted.resume_cleanup()
    await asyncio.gather(*tuple(restarted._cleanup_tasks))
    assert 590 <= sleep.await_args.args[0] <= 600
    assert not path.exists() and unrelated.exists()
    await restarted.close()


async def test_lolicon_and_tags_and_limit():
    client = LoliconClient()
    response = SimpleNamespace(status=200, json=AsyncMock(return_value={"data": []}))
    session = session_for(response)
    client._session = session
    await client.search("洛茜 黑丝", count=2)
    assert [v for k, v in session.get.call_args.kwargs["params"] if k == "tag"] == ["洛茜", "黑丝"]
    with pytest.raises(ValueError):
        await client.search("一 二 三 四")
    session.get.assert_called_once()


async def test_auto_source_falls_back_but_explicit_search_does_not(plugin, service, tool_context):
    plugin.config["pixiv_source"]["preferred_image_source"] = "Lolicon"
    plugin.lolicon_client = SimpleNamespace(available=True, search=AsyncMock(side_effect=TimeoutError()))
    result = await service.image(tool_context, {"tag": "cat"})
    assert result["delivery"] == {"confirmed": 1}
    plugin.lolicon_client.search.assert_awaited_once()
    assert plugin.client.query_page.await_args.args[0].tag == "cat"
    plugin.client.query_page.side_effect = RuntimeError("unavailable")
    failed = await service.image(tool_context, {"mode": "search", "tag": "dog"})
    assert not failed["delivery"]
    plugin.lolicon_client.search.assert_awaited_once()


@pytest.mark.parametrize(
    "url,mode",
    [
        ("", PROXY_ALL),
        ("http://user:pass@127.0.0.1:10808", PROXY_ALL),
        ("socks5h://127.0.0.1:10808", PROXY_SKIP_LOLICON),
    ],
)
async def test_plugin_routes_api_images_stats_and_greetings(url, mode, monkeypatch):
    from pixivpy_async import AppPixivAPI

    monkeypatch.setattr(AppPixivAPI, "login", AsyncMock())
    plugin = GetPxPlugin(
        SimpleNamespace(),
        {
            "pixiv_source": {"pixiv_refresh_token": "fixture"},
            "runtime": {"network_proxy_url": url, "network_proxy_mode": mode},
        },
    )
    plugin._init_client()
    routing = plugin.network_routing
    expected = url.replace("socks5h://", "socks5://")
    assert routing.proxy_url == expected
    assert "user:pass" not in repr(routing)
    assert plugin.client.proxy_url == expected
    await plugin.client.ensure_logged_in()
    assert plugin.client.api.conn_opt["proxy"] == (expected or None)
    assert plugin.client.api.conn_opt["env"] is False
    discovery = DiscoveryService(plugin)
    clients = [plugin.downloader, plugin.checkin_greeting, discovery.stats_client]
    try:
        for client in clients:
            assert client.proxy_url == expected
            session = client._ensure_session()
            assert session.trust_env is False
            assert isinstance(session.connector, ProxyConnector) is bool(expected)
        lolicon_session = plugin.lolicon_client._ensure_session()
        expected_lolicon = "" if mode == PROXY_SKIP_LOLICON else expected
        assert routing.lolicon_proxy_url == expected_lolicon
        assert plugin.lolicon_client.proxy_url == expected_lolicon
        assert isinstance(lolicon_session.connector, ProxyConnector) is bool(expected_lolicon)
        assert lolicon_session.trust_env is False
    finally:
        await discovery.stats_client.close()
        await plugin.client.close()
        await plugin.lolicon_client.close()
        await plugin.downloader.close()
        await plugin.checkin_greeting.close()
    assert all(client._session is None or client._session.closed for client in clients)


@pytest.mark.parametrize(
    "url",
    [
        "https://user:secret@localhost:10808",
        "http://localhost:0",
        "socks4://localhost:10808",
        "http://localhost:10808/path",
    ],
)
async def test_invalid_proxy_rejected_without_credentials(url):
    with pytest.raises(ValueError) as error:
        NetworkRouting(url)
    assert "secret" not in str(error.value)


async def test_proxy_failure_does_not_reach_direct_destination():
    direct_calls = []

    async def direct(reader, writer):
        direct_calls.append(await reader.read(1024))
        writer.close()
        await writer.wait_closed()

    server = await asyncio.start_server(direct, "127.0.0.1", 0)
    with socket.socket() as unavailable:
        unavailable.bind(("127.0.0.1", 0))
        proxy_port = unavailable.getsockname()[1]
    try:
        async with create_http_session(f"http://127.0.0.1:{proxy_port}") as session:
            with pytest.raises(NETWORK_ERRORS):
                await session.get(
                    f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/",
                    timeout=aiohttp.ClientTimeout(total=1),
                )
        assert direct_calls == []
    finally:
        server.close()
        await server.wait_closed()


async def test_pixiv_not_found_is_distinct_from_expired_token_and_timeout():
    class Missing(Exception):
        status = 404

    async def hang(identity):
        await asyncio.Event().wait()

    responses = [
        Missing(),
        {"error": {"message": "illust_not_found"}},
        {"error": {"message": "OAuth failed"}},
        RuntimeError("token expired"),
    ]
    api = SimpleNamespace(illust_detail=AsyncMock(side_effect=responses), close=AsyncMock())
    client = PixivClient("fixture", request_timeout=0.02)
    client._api, client._cached_token, client._expires_at = api, "fixture", float("inf")
    assert await client.illust_detail(42) is None
    assert await client.public_detail(42) is None
    with pytest.raises(QueryError) as error:
        await client.public_detail(42)
    assert error.value.code == "upstream_error"
    with pytest.raises(RuntimeError, match="token expired"):
        await client.illust_detail(42)
    api.illust_detail.side_effect = hang
    with pytest.raises(TimeoutError):
        await client.illust_detail(42)
    assert client._active_calls == 0
    await client.close()
    api.close.assert_awaited_once()
    assert client.api is None
    with pytest.raises(RuntimeError, match="已关闭"):
        await client.ensure_logged_in()
