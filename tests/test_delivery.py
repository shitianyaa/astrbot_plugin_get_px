"""协议回执、计费事务、文件寿命和上游连接。"""

import asyncio
import socket
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, MagicMock, Mock

import aiohttp
from aiohttp_socks import ProxyConnector
from aiocqhttp.exceptions import ActionFailed
from astrbot.api.message_components import Image as Segment
from PIL import Image
import pytest

from astrbot_plugin_get_px.main import GetPxPlugin
from astrbot_plugin_get_px.pixiv import (
    PixivCommandService,
    PixivSafetyEvaluator,
    PixivSearchService,
)
from astrbot_plugin_get_px.pixiv.billing import CoinBillingService, ImageCharge
from astrbot_plugin_get_px.pixiv.client import PixivClient, PixivPage
from astrbot_plugin_get_px.pixiv.delivery import DeliveryNotSubmitted, DeliveryStatus, send_once
from astrbot_plugin_get_px.pixiv.discovery import DiscoveryService
from astrbot_plugin_get_px.pixiv.downloader import ImageDownloader, ImageSizeLimitError
from astrbot_plugin_get_px.pixiv.safety import (
    RuntimeOptionsSnapshot,
    SearchOptionsSnapshot,
    event_scope,
)
from astrbot_plugin_get_px.pixiv.client import LoliconClient
from astrbot_plugin_get_px.pixiv.network import (
    NETWORK_ERRORS,
    NetworkRouting,
    PROXY_ALL,
    PROXY_SKIP_LOLICON,
    create_http_session,
)
from astrbot_plugin_get_px.pixiv.query import ArtworkQuery, QueryError
from astrbot_plugin_get_px.pixiv.recent import RecentArtworkStore
from astrbot_plugin_get_px.pixiv.safety import ContentSafetyPolicy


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


@pytest.mark.parametrize(
    "status, charged, pending, cache_error",
    [
        (DeliveryStatus.CONFIRMED, True, False, False),
        (DeliveryStatus.ACCEPTED, True, True, False),
        (DeliveryStatus.TIMED_OUT, True, True, False),
        (DeliveryStatus.UNKNOWN, False, True, False),
        (DeliveryStatus.FAILED, False, False, False),
        # 最近作品缓存异常不能丢失计费、历史或协议端读文件窗口。
        (DeliveryStatus.CONFIRMED, True, False, True),
        (DeliveryStatus.TIMED_OUT, True, True, True),
        (DeliveryStatus.UNKNOWN, False, True, True),
    ],
)
async def test_delivery_controls_charge_claim_and_retry(
    service, tool_context, plugin, sender, store, image_index, monkeypatch,
    status, charged, pending, cache_error
):
    sender.return_value = status
    if cache_error:
        monkeypatch.setattr(plugin.recent_artworks, "record", Mock(side_effect=RuntimeError("cache")))
    args = {"mode": "artwork", "targets": [{"artwork": "1"}]}
    result = await service.image(tool_context, args)
    assert result["delivery"] == {status.value: 1}
    assert result["settlement"] == ("completed" if charged else "not_required")
    assert result["retry_allowed"] is (status is DeliveryStatus.FAILED)
    event = tool_context.context.event
    scope = event_scope(event)
    used = await image_index.get_used_illust_ids(scope)
    assert used == (set() if status is DeliveryStatus.FAILED else {"1"})
    assert bool(await image_index.get_used_illust_ids(scope, ignore_history=True)) is pending
    assert plugin.downloader.defer_cleanup.call_count == int(pending)
    recent = plugin.recent_artworks.resolve_for_event(event)["artworks"]
    assert bool(recent) is (not cache_error and status is not DeliveryStatus.FAILED)
    if status is not DeliveryStatus.FAILED:
        assert (await service.image(tool_context, args))["duplicate_call"]
    sender.assert_awaited_once()
    assert await store.get_balance_snapshot("10001") == (80 if charged else 100, 0)


async def test_forward_charges_each_image_in_one_submission(service, tool_context, store, sender):
    result = await service.image(tool_context, {"count": 2, "send_mode": "forward"})
    sender.assert_awaited_once()
    assert result["delivery"] == {"confirmed": 2}
    assert result["settlement"] == "completed"
    assert await store.get_balance_snapshot("10001") == (60, 0)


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
    plugin, service, tool_context, store, sender, event_factory, tmp_path, image_index, illust_factory
):
    standalone, *_ = _standalone_pixiv_setup(tmp_path, store, image_index, illust_factory)
    started, release = asyncio.Event(), asyncio.Event()
    spend = store.settle_image_hold

    async def settle(**kwargs):
        started.set()
        await release.wait()
        return await spend(**kwargs)

    store.settle_image_hold = AsyncMock(side_effect=settle)
    task = asyncio.create_task(service.image(tool_context, {}))
    try:
        await asyncio.wait_for(started.wait(), 3)
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        other = SimpleNamespace(context=SimpleNamespace(event=event_factory()), tool_call_timeout=60)
        busy = await service.image(other, {})
        assert not busy["delivery"] and "正在执行" in busy["message"]
        # 另一独立装配的服务也必须尊重同一钱包上的预留。
        with pytest.raises(QueryError) as conflict:
            await standalone.execute_search(event_factory(group="other"), "", "1")
        assert conflict.value.code == "busy"
        assert plugin.services.pixiv_search.has_active_paid_user("10001")
        assert await store.get_balance_snapshot("10001") == (100, 20)
        sender.assert_awaited_once()
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert not plugin.services.pixiv_search.has_active_paid_user("10001")
    assert not standalone.has_active_paid_user("10001")
    store.settle_image_hold.assert_awaited_once_with(user_id="10001", owner=ANY, actual_cost=20)
    assert (await store.find_profile("10001")).coins == 80


@pytest.mark.parametrize(
    "reason,tool",
    [("missing", True), ("no_wallet", False), ("no_user", False), ("read_error", False)],
)
async def test_paid_preflight_rejects_before_fetch_without_creating_user(
    plugin, store, event_factory, sender, monkeypatch, tool, reason
):
    event = event_factory(user=" " if reason == "no_user" else "new")
    if reason == "no_wallet":
        plugin.checkin_store = None
        plugin.wire_services()
    if reason == "read_error":
        monkeypatch.setattr(store, "acquire_image_hold", AsyncMock(side_effect=OSError("offline")))
    result = await plugin.services.pixiv_search.execute_search(event, "", "1", tool=tool)
    assert result.message and result.settlement == "not_required" and not result.delivery
    assert await store.find_profile(event.get_sender_id()) is None
    assert not store.has_active_image_hold(event.get_sender_id())
    plugin.client.query_page.assert_not_awaited()
    sender.assert_not_awaited()


async def test_command_rejects_entire_order_and_free_search_skips_wallet(
    plugin, store, event_factory, sender
):
    await store.add_coins(user_id="10001", amount=45)
    search = plugin.services.pixiv_search
    result = await search.execute_search(event_factory(), "", "3")
    assert "金币不足" in result.message and "60" in result.message
    assert await store.get_balance_snapshot("10001") == (45, 0)
    plugin.client.query_page.assert_not_awaited()
    plugin.config["pixiv_source"]["p_coin_cost"] = 0
    store.acquire_image_hold = AsyncMock(side_effect=AssertionError)
    event = event_factory()
    charge = await search.image_charge_for_event(event)
    assert charge.enabled and not charge.charging
    result = await search.execute_search(event, "", "1")
    assert result.delivery == {"confirmed": 1} and result.settlement == "not_required"
    store.acquire_image_hold.assert_not_awaited()


@pytest.mark.parametrize("stage", ["acquired", "fetch", "download", "build", "send"])
async def test_cancelled_search_releases_budget_and_preserves_uncertain_delivery(
    plugin, store, sender, event_factory, monkeypatch, stage
):
    await store.add_coins(user_id="10001", amount=100)
    search = plugin.services.pixiv_search
    entered, resume = asyncio.Event(), asyncio.Event()
    acquire = store.acquire_image_hold

    async def block(*args, **kwargs):
        hold = await acquire(**kwargs) if stage == "acquired" else None
        entered.set()
        await resume.wait()
        return hold

    if stage == "acquired":
        monkeypatch.setattr(store, "acquire_image_hold", block)
    elif stage == "fetch":
        plugin.client.query_page.side_effect = block
    elif stage == "download":
        plugin.downloader.download_for_send.side_effect = block
    else:
        sender.side_effect = [DeliveryStatus.CONFIRMED, DeliveryNotSubmitted()
                              if stage == "build" else asyncio.CancelledError()]
    task = asyncio.create_task(search.execute_search(event_factory(), "", "2"))
    if stage in ("acquired", "fetch", "download"):
        try:
            await asyncio.wait_for(entered.wait(), 3)
            assert await store.get_balance_snapshot("10001") == (100, 40)
            task.cancel()
            await asyncio.sleep(0)
            task.cancel()
        finally:
            resume.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 3)
    assert not search.has_active_paid_user("10001")
    assert await store.get_balance_snapshot("10001") == (80 if stage in ("build", "send") else 100, 0)
    assert plugin.downloader.defer_cleanup.called is (stage == "send")


async def test_concurrent_session_finish_shares_result_and_charges_unique_pages(store):
    await store.add_coins(user_id="u", amount=80)
    session = await CoinBillingService().begin_image_charge(
        ImageCharge(20, store), user_id="u", requested_count=3, allow_partial=False
    )
    session.mark_delivery(DeliveryStatus.ACCEPTED, ["9", "9:1"])
    session.mark_delivery(DeliveryStatus.CONFIRMED, ["9:1"])
    session.mark_delivery(DeliveryStatus.UNKNOWN, ["9:2"])
    first, second = await asyncio.gather(session.finish(), session.finish())
    assert first == second == await session.finish()
    assert first.status == "completed" and first.sent_count == 2 and first.cost == 40
    assert await store.get_balance_snapshot("u") == (40, 0)


async def test_minimal_wallet_is_busy_during_read_and_fails_closed():
    entered, resume = asyncio.Event(), asyncio.Event()
    profile = SimpleNamespace(coins=25)

    async def read(user):
        entered.set()
        await resume.wait()
        return profile

    wallet = SimpleNamespace(
        find_profile=read,
        spend_coins=AsyncMock(return_value=SimpleNamespace(success=False, message="拒绝扣款")),
    )
    billing = CoinBillingService()

    async def begin():
        return await billing.begin_image_charge(
            ImageCharge(20, wallet), user_id="u", requested_count=2, allow_partial=True
        )

    task = asyncio.create_task(begin())
    try:
        await asyncio.wait_for(entered.wait(), 3)
        with pytest.raises(QueryError) as busy:
            await begin()
        assert busy.value.code == "busy"
    finally:
        resume.set()
    session = await task
    assert session.effective_count == 1 and session.balance_limited
    session.mark_delivery(DeliveryStatus.CONFIRMED, ["1"])
    assert (await session.finish()).status == "failed"
    wallet.spend_coins.assert_awaited_once_with(user_id="u", cost=20)
    wallet.find_profile = AsyncMock(side_effect=OSError("offline"))
    assert not (await begin()).allowed
    assert not billing.has_active_user("u")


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


def _valid_jpeg_bytes(tmp_path) -> bytes:
    path = tmp_path / "fixture.jpg"
    Image.new("RGB", (8, 8), "navy").save(path)
    return path.read_bytes()


def _image_response(payload: bytes, *, status: int = 200):
    async def chunks(_size):
        yield payload

    return SimpleNamespace(
        status=status,
        content_length=len(payload),
        content=SimpleNamespace(iter_chunked=chunks),
    )


@pytest.mark.parametrize(
    "url,proxy_origins,allow_redirects,expect_referer",
    [
        ("https://thirdqq.qlogo.cn/qqapp/1/2/100", "", False, False),
        ("https://q1.qlogo.cn/g?b=qq&nk=1&s=640", ["https://q1.qlogo.cn"], False, False),
        ("https://example.invalid/pic.jpg", "", True, False),
        ("https://i.pximg.net/1_p0.jpg", "", True, True),
    ],
)
async def test_downloader_isolates_pixiv_referer_and_redirect_policy(
    tmp_path, url, proxy_origins, allow_redirects, expect_referer
):
    payload = _valid_jpeg_bytes(tmp_path)
    dl_dir = tmp_path / "dl"
    downloader = ImageDownloader(lolicon_image_proxy_origins=proxy_origins, temp_dir=dl_dir)
    session = session_for(_image_response(payload))
    downloader._ensure_session = Mock(return_value=session)

    path, size = await downloader.download(url, timeout=5, allow_redirects=allow_redirects)
    try:
        assert size == len(payload)
        call_kwargs = session.get.call_args.kwargs
        # 由下载器逐跳决策，禁止 aiohttp 自动跨域带走首跳请求头。
        assert call_kwargs["allow_redirects"] is False
        headers = call_kwargs["headers"]
        assert "User-Agent" in headers
        if expect_referer:
            assert headers.get("Referer") == "https://www.pixiv.net/"
        else:
            assert "Referer" not in headers
    finally:
        from pathlib import Path

        Path(path).unlink(missing_ok=True)


async def test_downloader_positional_call_and_proxy_origin_referer(tmp_path, illust_factory):
    payload = _valid_jpeg_bytes(tmp_path)
    dl_dir = tmp_path / "dl"
    downloader = ImageDownloader(
        lolicon_image_proxy_origins=["https://my-proxy.example"],
        temp_dir=dl_dir,
    )
    # 1. Backward-compatible positional 2-arg call on Pixiv host.
    session = session_for(_image_response(payload))
    downloader._ensure_session = Mock(return_value=session)
    path, size = await downloader.download("https://i.pximg.net/1_p0.jpg", 5)
    from pathlib import Path

    Path(path).unlink(missing_ok=True)
    assert size == len(payload)
    assert session.get.call_args.kwargs["headers"].get("Referer") == "https://www.pixiv.net/"
    assert session.get.call_args.kwargs["allow_redirects"] is False

    # 2. download_for_send sends Pixiv Referer to configured proxy origin, omits on arbitrary returned CDN.
    calls = []

    def make_get(url, **kwargs):
        calls.append((url, kwargs))
        cm = MagicMock()
        status = 404 if "my-proxy.example" in url else 200
        cm.__aenter__.return_value = _image_response(payload, status=status)
        return cm

    session2 = MagicMock(closed=False)
    session2.get.side_effect = make_get
    downloader._ensure_session = Mock(return_value=session2)
    work = illust_factory(_source="lolicon")
    path, quality, file_size = await downloader.download_for_send(
        work, "original", timeout=5, size_limit_bytes=0, log_context="proxy-header"
    )
    Path(path).unlink(missing_ok=True)
    assert quality == "original" and file_size == len(payload)
    assert calls[0][0] == "https://my-proxy.example/1_p0.jpg"
    assert calls[0][1]["headers"].get("Referer") == "https://www.pixiv.net/"
    assert calls[1][0] == "https://i.pximg.net/1_p0.jpg"
    assert calls[1][1]["headers"].get("Referer") == "https://www.pixiv.net/"

    calls.clear()
    other_work = illust_factory(
        _source="lolicon",
        image_urls={},
        meta_single_page={"original_image_url": "https://other-cdn.example/1_p0.jpg"},
    )
    path, _, _ = await downloader.download_for_send(
        other_work, "original", timeout=5, size_limit_bytes=0, log_context="other-cdn"
    )
    Path(path).unlink(missing_ok=True)
    assert calls[0][0] == "https://other-cdn.example/1_p0.jpg"
    assert "Referer" not in calls[0][1]["headers"]


@pytest.mark.parametrize("proxy", [False, True])
async def test_downloader_reselects_headers_on_every_redirect(tmp_path, illust_factory, proxy):
    # 真实 ClientSession 构造每一跳请求，内存中间件在建立连接前返回响应。
    seen = []
    payload = _valid_jpeg_bytes(tmp_path)
    redirects = ["../next.jpg", "//cdn.example.org/a.jpg", "https://i.pximg.net/final.jpg"]

    async def respond(request, handler):
        seen.append((str(request.url), request.headers.get("Referer")))
        response = MagicMock(
            status=302 if redirects else 200,
            headers={"Location": redirects.pop(0)} if redirects else {},
            url=request.url, connection=None, _connection=None, _raw_cookie_headers=(),
            content_length=len(payload), content=_image_response(payload).content,
        )
        response.__aenter__.return_value = response
        response.wait_for_close = AsyncMock()
        return response

    origin = "https://proxy.example" if proxy else "https://i.pximg.net"
    downloader = ImageDownloader(
        ["https://proxy.example", "https://cdn.example.org"] if not proxy else [origin],
        temp_dir=tmp_path,
    )
    async with aiohttp.ClientSession(middlewares=(respond,)) as session:
        downloader._session = session
        work = illust_factory(
            _source="lolicon" if proxy else "pixiv",
            meta_single_page={"original_image_url": "https://i.pximg.net/nested/start.jpg"},
        )
        path, quality, size = await downloader.download_for_send(
            work, "original", timeout=5, size_limit_bytes=0, log_context="redirect"
        )
    referer = "https://www.pixiv.net/"
    assert quality == "original" and size == len(payload)
    assert seen == [
        (origin + "/nested/start.jpg", referer),
        (origin + "/next.jpg", referer),
        ("https://cdn.example.org/a.jpg", None),
        ("https://i.pximg.net/final.jpg", referer),
    ]
    assert (tmp_path / path).read_bytes() == payload


async def test_redirect_loop_and_deadline_close_previous_response(tmp_path, monkeypatch):
    from astrbot_plugin_get_px.pixiv import downloader as module

    response = SimpleNamespace(status=307, headers={"Location": "/again"})
    session = session_for(response)
    downloader = ImageDownloader(temp_dir=tmp_path)
    downloader._session = session
    with pytest.raises(RuntimeError, match="重定向次数过多"):
        await downloader.download("https://i.pximg.net/start", 5)
    assert session.get.call_count == module.MAX_REDIRECTS
    assert session.get.return_value.__aexit__.await_count == module.MAX_REDIRECTS
    session.reset_mock()
    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=Mock(side_effect=[0, 0, 3, 6])))
    with pytest.raises(asyncio.TimeoutError):
        await downloader.download("https://i.pximg.net/start", 5)
    assert [c.kwargs["timeout"].total for c in session.get.call_args_list] == [5, 2]
    assert session.get.return_value.__aexit__.await_count == 2
    assert not list(tmp_path.iterdir())


async def test_redirect_rejects_malformed_and_disallowed_locations(tmp_path):
    downloader = ImageDownloader(temp_dir=tmp_path)
    for bad_location in ("http://[::1", "file:///etc/passwd", "https://user:pass@i.pximg.net/a.jpg"):
        bad_session = session_for(SimpleNamespace(status=302, headers={"Location": bad_location}))
        downloader._session = bad_session
        with pytest.raises(RuntimeError, match="重定向地址无效"):
            await downloader.download("https://i.pximg.net/start", 5)
        assert bad_session.get.return_value.__aexit__.await_count == 1
    assert not list(tmp_path.iterdir())


async def test_downloader_rejects_redirect_when_disabled(tmp_path):
    downloader = ImageDownloader(temp_dir=tmp_path)
    session = session_for(
        SimpleNamespace(
            status=302,
            headers={"Location": "https://evil.example/a.jpg"},
            content_length=0,
        )
    )
    downloader._ensure_session = Mock(return_value=session)
    with pytest.raises(RuntimeError, match="HTTP 302"):
        await downloader.download(
            "https://thirdqq.qlogo.cn/qqapp/1/2/100",
            timeout=5,
            allow_redirects=False,
        )
    assert session.get.call_count == 1
    assert session.get.call_args.kwargs["allow_redirects"] is False
    assert not list(tmp_path.iterdir())


def _standalone_pixiv_setup(tmp_path, store, image_index, illust_factory, *, token_configured=True, rate_limit=0, use_framework_send=False):
    img_path = tmp_path / "standalone.jpg"
    Image.new("RGB", (80, 120), "navy").save(img_path)
    size = img_path.stat().st_size
    search_opts = SearchOptionsSnapshot(
        preferred_source="Pixiv",
        pixiv_token_configured=token_configured,
        pixiv_token_fingerprint="fp-v1" if token_configured else "",
        max_count=3,
        p_coin_cost=20,
        forward_threshold=5,
        image_quality="original",
        auto_downgrade_original_mb=10.0,
        filter_manga=True,
        lolicon_exclude_ai=True,
        request_timeout=30.0,
    )
    runtime_opts = RuntimeOptionsSnapshot(
        rate_limit_seconds=rate_limit,
        network_proxy_url="",
        onebot_use_framework_send=use_framework_send,
    )
    safety_service = SimpleNamespace(
        resolve=AsyncMock(return_value=ContentSafetyPolicy()),
        global_policy=AsyncMock(return_value=ContentSafetyPolicy()),
    )
    client = SimpleNamespace(
        api=object(),
        query_page=AsyncMock(return_value=PixivPage([illust_factory(1), illust_factory(2)])),
        public_detail=AsyncMock(side_effect=illust_factory),
    )
    downloader = SimpleNamespace(
        download_for_send=AsyncMock(return_value=(str(img_path), "original", size)),
        defer_cleanup=Mock(),
    )
    recent = RecentArtworkStore()
    diagnostics = Mock()
    search_service = PixivSearchService(
        client=client,
        lolicon_client=SimpleNamespace(available=False),
        downloader=downloader,
        image_index=image_index,
        safety_service=safety_service,
        wallet=store,
        recent_artworks=recent,
        diagnostics=diagnostics,
        search_options=lambda: search_opts,
        runtime_options=lambda: runtime_opts,
        checkin_enabled_for=AsyncMock(return_value=(True, "")),
    )
    return search_service, client, downloader, recent, safety_service


async def test_standalone_command_uses_injected_wallet_and_delivery_host(
    tmp_path, store, image_index, illust_factory, event_factory, sender
):
    await store.add_coins(user_id="10001", amount=100)
    search, _, _, recent, _ = _standalone_pixiv_setup(
        tmp_path, store, image_index, illust_factory, use_framework_send=True
    )
    event = event_factory()
    replies = [reply async for reply in PixivCommandService(search).handle(event, "artwork", "1")]
    assert replies == []
    sender.assert_awaited_once()
    delivery_host = sender.await_args.kwargs["plugin"]
    assert delivery_host._cfg_bool("onebot_use_framework_send", False) is True
    assert delivery_host._onebot_diagnostics is search.diagnostics
    assert recent.resolve_for_event(event)["artworks"]
    assert await store.get_balance_snapshot("10001") == (80, 0)
    event.send.assert_awaited_once()
    assert "消耗 20 金币" in event.send.await_args.args[0].chain[0].text


async def test_standalone_command_token_guard_rate_limit_and_discovery_fingerprint(
    tmp_path, store, image_index, illust_factory, event_factory, sender
):
    await store.add_coins(user_id="10001", amount=100)
    no_token_service, *_ = _standalone_pixiv_setup(
        tmp_path, store, image_index, illust_factory, token_configured=False
    )
    cmd_no_token = PixivCommandService(no_token_service)
    replies = [reply async for reply in cmd_no_token.handle(event_factory(), "ranking", "周")]
    assert replies and "Pixiv Token" in replies[0].chain[0].text
    sender.assert_not_awaited()

    search_service, _client, _dl, _recent, safety_service = _standalone_pixiv_setup(
        tmp_path, store, image_index, illust_factory, token_configured=True, rate_limit=10
    )
    cmd_service = PixivCommandService(search_service)
    event = event_factory()
    assert not [reply async for reply in cmd_service.handle(event, "ranking", "周 1")]
    limited = [reply async for reply in cmd_service.handle(event, "auto", "cat")]
    assert limited and "请求太频繁" in limited[0].chain[0].text
    assert sender.await_count == 1

    # DiscoveryService works directly on standalone PixivSearchService and binds via fingerprint.
    discovery = DiscoveryService(search_service)
    try:
        policy = await search_service.safety_policy(event)
        fp1 = await discovery.binding(event, policy)
        search_service._search_options_reader = lambda: SearchOptionsSnapshot(
            preferred_source="Pixiv",
            pixiv_token_configured=True,
            pixiv_token_fingerprint="fp-v2",
        )
        fp2 = await discovery.binding(event, policy)
        assert fp1 != fp2
    finally:
        await discovery.stats_client.close()

    # PixivSafetyEvaluator fails closed when safety service raises or is absent.
    evaluator = PixivSafetyEvaluator(safety_service=safety_service)
    safety_service.resolve.side_effect = OSError("boom")
    with pytest.raises(RuntimeError, match="内容安全服务暂不可用"):
        await evaluator.resolve_policy(event)
    with pytest.raises(RuntimeError, match="内容安全服务暂不可用"):
        await PixivSafetyEvaluator().resolve_policy(event)

    # Standalone execute_search accepts explicit Pixiv query without Star plugin.
    no_limit_service, *_ = _standalone_pixiv_setup(
        tmp_path, store, image_index, illust_factory, rate_limit=0
    )
    outcome = await no_limit_service.execute_search(
        event_factory(), "cat", "1", query=ArtworkQuery(mode="search", tag="cat")
    )
    assert outcome.delivery == {"confirmed": 1}
