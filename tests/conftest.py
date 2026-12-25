"""统一包入口。存储、配置读取和业务流程使用实际实现，只替换外部服务。"""

import os
import sys
import tempfile
from itertools import count
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import pytest_asyncio
from PIL import Image

if (parent := str(Path(__file__).resolve().parents[2])) not in sys.path:
    sys.path.insert(0, parent)

# AstrBot 导入时即创建宿主配置。测试不读写工作区或已配置的宿主数据。
_host_root = tempfile.TemporaryDirectory(prefix="get-px-pytest-")
_previous_root = os.environ.get("ASTRBOT_ROOT")
os.environ["ASTRBOT_ROOT"] = _host_root.name

from astrbot_plugin_get_px.checkin.cache import CheckinCardCache
from astrbot_plugin_get_px.checkin.schema import upgrade_image_index_schema
from astrbot_plugin_get_px.checkin.store import CheckinStore
from astrbot_plugin_get_px.main import GetPxPlugin
from astrbot_plugin_get_px.pixiv.client import PixivPage
from astrbot_plugin_get_px.pixiv.delivery import DeliveryStatus
from astrbot_plugin_get_px.pixiv.usage import ImageIndexStore
from astrbot_plugin_get_px.tools.service import ImageToolService


def pytest_unconfigure():
    if _previous_root is None:
        os.environ.pop("ASTRBOT_ROOT", None)
    else:
        os.environ["ASTRBOT_ROOT"] = _previous_root
    _host_root.cleanup()


class Config(dict):
    def __init__(self):
        super().__init__(
            pixiv_source={
                "pixiv_refresh_token": "fixture",
                "preferred_image_source": "Pixiv",
                "max_count": 5,
                "p_coin_cost": 20,
                "forward_threshold": 5,
            },
            content_dedupe={
                "filter_manga": True,
                "global_safety_terms": [],
                "global_blacklisted_illust_ids": [],
                "safety_groups": [],
                "safety_rules_version": 1,
            },
            checkin_basic={"checkin_enabled": True, "checkin_bot_name": "neko"},
            checkin_shop={},
            runtime={"rate_limit_seconds": 0},
        )
        self.save_config = Mock()


@pytest.fixture
def fake_config():
    return Config()


class DatedStore(CheckinStore):
    date_key = "2026-06-24"

    def today_key(self):
        return self.date_key

    def now_iso(self):
        return f"{self.date_key}T12:00:00+08:00"


@pytest.fixture
def store(tmp_path):
    return DatedStore(tmp_path)


@pytest.fixture
def image_index(tmp_path):
    index = ImageIndexStore(tmp_path, schema_upgrader=upgrade_image_index_schema)
    yield index
    index.close()


@pytest.fixture
def illust_factory():
    def make(ident=1, **changes):
        return {
            "id": str(ident),
            "title": f"作品{ident}",
            "user": {"id": 12, "name": "Alice"},
            "width": 800,
            "height": 1200,
            "type": "illust",
            "tags": [],
            "x_restrict": 0,
            "page_count": 1,
            "image_urls": {"large": f"https://i.pximg.net/{ident}.jpg"},
            "meta_single_page": {
                "original_image_url": f"https://i.pximg.net/{ident}_p0.jpg",
            },
            **changes,
        }

    return make


@pytest.fixture
def event_factory():
    def make(user="10001", group="100", *, message=None, bot="bot"):
        extras = {}
        return SimpleNamespace(
            unified_msg_origin=f"{bot}:GroupMessage:{group}",
            get_sender_id=lambda: user,
            get_sender_name=lambda: "Alice",
            get_group_id=lambda: group,
            get_self_id=lambda: "999",
            get_platform_name=lambda: "aiocqhttp",
            plain_result=lambda text: SimpleNamespace(chain=[SimpleNamespace(text=text)]),
            chain_result=lambda chain: SimpleNamespace(chain=chain),
            get_extra=extras.get,
            set_extra=extras.__setitem__,
            send=AsyncMock(),
            stop_event=Mock(),
            bot=SimpleNamespace(),
            message_obj=SimpleNamespace(message=message or [], group_name="测试群"),
        )

    return make


_UNSET = object()


@pytest.fixture
def plugin_factory(tmp_path, fake_config, store, image_index, illust_factory):
    sequence = count()
    default_store = store
    default_image_index = image_index

    def make(
        *,
        items=3,
        config=None,
        store=_UNSET,
        image_index=_UNSET,
        client=_UNSET,
        downloader=_UNSET,
        checkin_cache=_UNSET,
        checkin_greeting=_UNSET,
        html_render=_UNSET,
    ):
        manager = SimpleNamespace(func_list=[])
        context = SimpleNamespace(
            add_llm_tools=lambda *tools: manager.func_list.extend(tools),
            get_llm_tool_manager=lambda: manager,
            get_all_providers=lambda: [],
            register_web_api=Mock(),
        )
        plugin = GetPxPlugin(context, config if config is not None else fake_config)
        plugin.data_dir = tmp_path
        plugin.checkin_store = default_store if store is _UNSET else store
        plugin.image_index = (
            default_image_index if image_index is _UNSET else image_index
        )
        plugin.checkin_cache = (
            CheckinCardCache(tmp_path / "checkin_card_cache")
            if checkin_cache is _UNSET
            else checkin_cache
        )
        plugin.checkin_greeting = (
            AsyncMock() if checkin_greeting is _UNSET else checkin_greeting
        )
        plugin.client = (
            SimpleNamespace(
                api=object(),
                query_page=AsyncMock(
                    return_value=PixivPage([illust_factory(i + 1) for i in range(items)])
                ),
                public_detail=AsyncMock(side_effect=illust_factory),
                illust_detail=AsyncMock(side_effect=illust_factory),
            )
            if client is _UNSET
            else client
        )

        def jpeg(size):
            path = tmp_path / f"fixture-{next(sequence)}.jpg"
            Image.new("RGB", size, "navy").save(path)
            return str(path)

        if downloader is _UNSET:
            def download(*args, **kwargs):
                path = jpeg((80, 120))
                return path, "original", Path(path).stat().st_size

            avatar = jpeg((80, 120))
            plugin.downloader = SimpleNamespace(
                download_for_send=AsyncMock(side_effect=download),
                download=AsyncMock(return_value=(avatar, Path(avatar).stat().st_size)),
                defer_cleanup=Mock(),
            )
        else:
            plugin.downloader = downloader

        plugin.html_render = (
            AsyncMock(side_effect=lambda *a, **kw: jpeg((960, 540)))
            if html_render is _UNSET
            else html_render
        )
        plugin.wire_services()
        return plugin

    return make


@pytest.fixture
def plugin(plugin_factory):
    return plugin_factory()


@pytest.fixture
def daily_event(plugin, store, event_factory, tmp_path):
    store.date_key = CheckinStore.today_key()
    plugin.config["checkin_basic"].update(
        checkin_avatar_enabled=False, checkin_greeting_mode="local"
    )

    def download(illust, quality, **kwargs):
        # 每个作品使用不同的像素，能识别“署名换了但仍然用了旧图”。
        pid = int(illust["id"].split(":")[0])
        path = tmp_path / f"download-{pid}.png"
        Image.new("RGB", (80, 120), (pid % 256, 33, 80)).save(path)
        return str(path), quality, path.stat().st_size

    plugin.downloader.download_for_send.side_effect = download

    def make(group="100"):
        event = event_factory(group=group)
        event.get_platform_name = lambda: "qq_official"
        return event

    return make


@pytest.fixture
def tool_context(event_factory):
    return SimpleNamespace(context=SimpleNamespace(event=event_factory()), tool_call_timeout=60)


@pytest.fixture
def sender(monkeypatch):
    send = AsyncMock(return_value=DeliveryStatus.CONFIRMED)
    monkeypatch.setattr("astrbot_plugin_get_px.pixiv.execution.send_once", send)
    return send


@pytest_asyncio.fixture
async def service(plugin, store, sender):
    await store.add_coins(user_id="10001", amount=100)
    tools = ImageToolService(plugin)
    try:
        yield tools
    finally:
        await tools.close()
