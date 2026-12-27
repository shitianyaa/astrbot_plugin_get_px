"""阶段 2 依赖边界、选项快照与显式装配契约测试。"""

from __future__ import annotations

import ast
import asyncio
from contextlib import closing
import hashlib
from pathlib import Path
import runpy
import sys
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from astrbot.api.star import Star

from astrbot_plugin_get_px.checkin import card as card_module
from astrbot_plugin_get_px.checkin.application import CheckinQueryService, CheckinService
from astrbot_plugin_get_px.checkin.cache import CardBackground as CacheCardBackground
from astrbot_plugin_get_px.checkin.card import CheckinRenderer
from astrbot_plugin_get_px.checkin.commands import CheckinCommandService
from astrbot_plugin_get_px.checkin.models import CardBackground as ModelsCardBackground
from astrbot_plugin_get_px.checkin.schema import upgrade_image_index_schema
from astrbot_plugin_get_px.checkin.shop import CheckinShopService
from astrbot_plugin_get_px.checkin.store import CheckinStore
from astrbot_plugin_get_px.main import GetPxPlugin, ServiceBindings
from astrbot_plugin_get_px.pixiv import (
    PixivCommandService,
    PixivSafetyEvaluator,
    PixivSearchService,
)
from astrbot_plugin_get_px.pixiv.billing import CoinBillingService
from astrbot_plugin_get_px.pixiv.query import MAX_IMAGE_COUNT, QueryError
from astrbot_plugin_get_px.pixiv.usage import ImageIndexStore


PLUGIN_ROOT = Path(__file__).resolve().parents[1]


def _checkin_imports_in(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    violations: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "checkin" or ".checkin" in alias.name or alias.name.startswith("checkin."):
                    violations.append(f"{path.name}:{node.lineno}: import {alias.name}")
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if module == "checkin" or module.startswith("checkin.") or ".checkin" in module:
                violations.append(f"{path.name}:{node.lineno}: from {'.' * node.level}{module}")
            elif node.level >= 2 and any(alias.name == "checkin" for alias in node.names):
                violations.append(f"{path.name}:{node.lineno}: from {'.' * node.level}{module} import checkin")
    return violations


def test_pixiv_package_has_no_checkin_imports():
    pixiv_dir = PLUGIN_ROOT / "pixiv"
    py_files = sorted(pixiv_dir.rglob("*.py"))
    assert py_files
    violations = [item for path in py_files for item in _checkin_imports_in(path)]
    assert violations == []


def test_quality_probe_imports_without_rendering(monkeypatch):
    monkeypatch.setattr(sys, "path", sys.path.copy())
    probe = runpy.run_path(str(PLUGIN_ROOT / "scripts/probe_checkin_t2i_quality.py"))
    assert probe["CardBackground"] is ModelsCardBackground


def test_card_background_lives_in_models_and_cache_imports_from_models():
    assert ModelsCardBackground is CacheCardBackground
    assert not hasattr(card_module, "CardBackground")
    assert ModelsCardBackground.__module__ == "astrbot_plugin_get_px.checkin.models"

    cache_path = PLUGIN_ROOT / "checkin" / "cache.py"
    tree = ast.parse(cache_path.read_text(encoding="utf-8"), filename=str(cache_path))
    card_background_sources = [
        (node.level, node.module)
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom)
        and any(alias.name == "CardBackground" for alias in node.names)
    ]
    assert card_background_sources == [(1, "models")]


@pytest.mark.asyncio
async def test_image_index_fresh_db_without_schema_upgrader_then_upgrades_cleanly(tmp_path):
    with closing(ImageIndexStore(tmp_path)) as index:
        assert index._get_conn().execute("PRAGMA user_version").fetchone()[0] == 1
        assert await index.claim_usage(
            scope="group:1", illust_id="1001", feature="normal_pending", owner="req-1"
        )
        await index.record_usage(
            scope="group:1", illust_id="1001", feature="normal", owner="req-1"
        )
        assert await index.get_used_illust_ids("group:1") == {"1001"}
        await index.save_page_cursor("group:1", "pixiv:recommended", {"offset": 30})
        assert await index.get_page_cursor("group:1", "pixiv:recommended") == {"offset": 30}

    with closing(
        ImageIndexStore(tmp_path, schema_upgrader=upgrade_image_index_schema)
    ) as upgraded:
        assert upgraded._get_conn().execute("PRAGMA user_version").fetchone()[0] == 2
        assert await upgraded.get_used_illust_ids("group:1") == {"1001"}
        assert await upgraded.get_page_cursor("group:1", "pixiv:recommended") == {"offset": 30}
    assert not list((tmp_path / "image_index_migration_backups").glob("*.sqlite3"))


def test_plugin_factory_injects_doubles_and_wires_services(plugin_factory):
    custom_store = object()
    custom_index = object()
    custom_client = object()
    custom_downloader = object()
    custom_cache = object()
    custom_greeting = object()
    custom_render = object()

    plugin = plugin_factory(
        store=custom_store,
        image_index=custom_index,
        client=custom_client,
        downloader=custom_downloader,
        checkin_cache=custom_cache,
        checkin_greeting=custom_greeting,
        html_render=custom_render,
    )
    assert isinstance(plugin.services, ServiceBindings)
    assert plugin.services.checkin_store is custom_store
    assert plugin.services.image_index is custom_index
    assert plugin.services.client is custom_client
    assert plugin.services.downloader is custom_downloader
    assert plugin.services.checkin_cache is custom_cache
    assert plugin.services.checkin_greeting is custom_greeting
    assert plugin.services.html_render is custom_render

    none_plugin = plugin_factory(store=None, image_index=None)
    assert none_plugin.checkin_store is None
    assert none_plugin.image_index is None
    assert none_plugin.services.checkin_store is None
    assert none_plugin.services.image_index is None

    replacement_client = object()
    none_plugin.client = replacement_client
    refreshed = none_plugin.wire_services()
    assert refreshed is none_plugin.services
    assert refreshed.client is replacement_client


class Registry:
    """模拟 AstrBot 按路由或工具名替换，允许宿主写入后才抛错。"""

    def __init__(self):
        self.registered_web_apis = [("/foreign", object(), ["GET"], "foreign")]
        self.func_list = [SimpleNamespace(name="foreign")]
        self.fail = None
        self.route_calls = 0

    def get_llm_tool_manager(self):
        return self

    def register_web_api(self, route, handler, methods, desc):
        self.route_calls += 1
        entry = (route, handler, methods, desc)
        for i, current in enumerate(self.registered_web_apis):
            if current[0] == route and current[2] == methods:
                self.registered_web_apis[i] = entry
                break
        else:
            self.registered_web_apis.append(entry)
        if self.fail == "route" and self.route_calls % 22 == 6:
            raise RuntimeError("route")

    def add_llm_tools(self, *tools):
        for i, tool in enumerate(tools):
            self.func_list[:] = [t for t in self.func_list if t.name != tool.name]
            self.func_list.append(tool)
            if self.fail == "tool" and i == 1:
                raise RuntimeError("tool")

    def identities(self):
        return ([id(row) for row in self.registered_web_apis], [id(t) for t in self.func_list])


@pytest.fixture
def registry(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "astrbot_plugin_get_px.main.StarTools.get_data_dir",
        lambda name: tmp_path / name,
    )
    monkeypatch.setattr(GetPxPlugin, "_refresh_holiday_calendar", AsyncMock())
    return Registry()


@pytest.mark.asyncio
async def test_initialize_wires_services_and_terminate_clears_bindings(
    tmp_path, fake_config, registry
):
    plugin = GetPxPlugin(registry, fake_config)
    assert plugin.services is None
    baseline = registry.identities()

    try:
        await plugin.initialize()
        assert isinstance(plugin.services, ServiceBindings)
        assert plugin.services.data_dir == tmp_path / "astrbot_plugin_get_px"
        assert plugin.services.image_index is plugin.image_index
        assert plugin.services.checkin_store is plugin.checkin_store
        assert plugin.services.pixiv_search.billing is plugin.services.pixiv_billing
        assert plugin.services.image_tools is plugin.image_tools
        assert plugin.image_index._get_conn().execute("PRAGMA user_version").fetchone()[0] == 2

        first_bindings = plugin.services
        assert plugin.wire_services() == first_bindings
        assert len(registry.registered_web_apis) == 23 and len(registry.func_list) == 7
        await plugin.initialize()
        assert registry.route_calls == 22
    finally:
        await asyncio.gather(plugin.terminate(), plugin.terminate())
    assert plugin.services is None
    assert registry.identities() == baseline
    fake_config["checkin_basic"]["checkin_enabled"] = False
    await plugin.initialize()
    try:
        assert len(registry.registered_web_apis) == 23 and len(registry.func_list) == 5
        assert plugin.services.checkin_greeting is not first_bindings.checkin_greeting
        assert plugin.services.pixiv_billing is not first_bindings.pixiv_billing
        assert not plugin.services.checkin_greeting._closed
        assert not plugin.services.diagnostics._closed
    finally:
        await plugin.terminate()
    assert registry.identities() == baseline and plugin.services is None


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["policy", "settle"])
async def test_terminate_drains_search_before_closing_dependencies(
    plugin, store, sender, event_factory, monkeypatch, stage
):
    await store.add_coins(user_id="10001", amount=100)
    search = plugin.services.pixiv_search
    entered, resume = asyncio.Event(), asyncio.Event()
    original = store.settle_image_hold

    async def pause(*args, **kwargs):
        entered.set()
        await resume.wait()
        return await original(**kwargs)

    if stage == "policy":
        monkeypatch.setattr(search, "_checkin_enabled_reader", pause)
    else:
        monkeypatch.setattr(store, "settle_image_hold", pause)
    plugin.client.close = AsyncMock()
    plugin.downloader.close = AsyncMock()
    closing = asyncio.Event()
    close = search.close

    async def start_close():
        closing.set()
        await close()

    monkeypatch.setattr(search, "close", start_close)
    running = asyncio.create_task(search.execute_search(event_factory(), "", "1"))
    await asyncio.wait_for(entered.wait(), 3)
    closing_task = asyncio.create_task(plugin.terminate())
    try:
        await asyncio.wait_for(closing.wait(), 3)
        if stage == "settle":
            assert not closing_task.done() and plugin.checkin_store is store
            plugin.downloader.close.assert_not_awaited()
        with pytest.raises(QueryError) as stopped:
            await search.execute_search(event_factory(), "", "1")
        assert stopped.value.code == "unavailable"
    finally:
        resume.set()
        await asyncio.wait_for(closing_task, 3)
    assert running.cancelled() and plugin.services is None
    assert await store.get_balance_snapshot("10001") == (80 if stage == "settle" else 100, 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["route", "tool", "wiring"])
async def test_failed_initialization_preserves_older_instance_and_allows_reload(
    registry, fake_config, monkeypatch, stage
):
    baseline = registry.identities()
    old = GetPxPlugin(registry, fake_config)
    plugin = GetPxPlugin(registry, fake_config)
    await old.initialize()
    try:
        before = registry.identities()
        registry.fail = stage
        index_close = Mock()
        real_close = ImageIndexStore.close

        def close(index):
            index_close(index)
            real_close(index)

        with monkeypatch.context() as overrides:
            overrides.setattr(ImageIndexStore, "close", close)
            if stage == "wiring":
                overrides.setattr(plugin, "wire_services", Mock(side_effect=RuntimeError(stage)))
            overrides.setattr(plugin._onebot_diagnostics, "close", AsyncMock(side_effect=OSError()))
            with pytest.raises(RuntimeError, match=stage):
                await plugin.initialize()
            index_close.assert_called_once()
            assert index_close.call_args.args[0]._conn is None
        assert registry.identities() == before
        assert registry.route_calls == {"wiring": 22, "route": 28, "tool": 44}[stage]
        assert plugin._holiday_refresh_task is plugin.services is plugin.image_index is None
        assert plugin.image_tools is plugin.client is plugin.lolicon_client is None
        assert not plugin.plugin_web_api._registered_routes

        registry.fail = None
        await plugin.initialize()
        active = registry.identities()
        assert len(active[0]) == 23 and len(active[1]) == 7
        await old.terminate()
        assert registry.identities() == active
        assert all(t.active for t in registry.func_list[1:])
    finally:
        await old.terminate()
        await plugin.terminate()
    assert registry.identities() == baseline


@pytest.mark.asyncio
async def test_cancelled_initialization_closes_late_index(registry, fake_config, monkeypatch):
    plugin = GetPxPlugin(registry, fake_config)
    baseline = registry.identities()
    entered, resume = threading.Event(), threading.Event()
    created = []

    def create(*args, **kwargs):
        index = ImageIndexStore(*args, **kwargs)
        created.append(index)
        entered.set()
        assert resume.wait(5)
        return index

    monkeypatch.setattr("astrbot_plugin_get_px.main.ImageIndexStore", create)
    task = asyncio.create_task(plugin.initialize())
    try:
        assert await asyncio.to_thread(entered.wait, 3)
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
    finally:
        resume.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert created[0]._conn is None
    assert plugin.client is plugin.lolicon_client is plugin.image_index is None
    assert registry.identities() == baseline


@pytest.mark.asyncio
async def test_option_readers_expose_typed_snapshots_without_raw_token(
    plugin_factory, fake_config, event_factory
):
    fake_config["pixiv_source"].pop("forward_threshold", None)
    fake_config["pixiv_source"]["send_as_forward"] = False
    fake_config["pixiv_source"]["pixiv_refresh_token"] = "secret-token-value"
    fake_config["checkin_basic"]["checkin_greeting_mode"] = "INVALID"
    fake_config["checkin_basic"]["checkin_hitokoto_categories"] = ["动画", "文学"]

    plugin = plugin_factory(config=fake_config)
    search_opts = plugin.search_options()
    assert search_opts.pixiv_token_configured is True
    assert search_opts.pixiv_token_fingerprint == hashlib.sha256(
        b"secret-token-value"
    ).hexdigest()
    assert "secret-token-value" not in repr(search_opts)
    assert search_opts.forward_threshold == MAX_IMAGE_COUNT

    checkin_opts = plugin.checkin_options()
    assert checkin_opts.enabled is True
    assert checkin_opts.bot_name == "neko"
    assert checkin_opts.greeting_mode == "hitokoto"
    assert checkin_opts.hitokoto_categories == ("动画", "文学")

    render_opts = plugin.checkin_render_options()
    assert render_opts.background_mode == "pixiv_daily"
    assert not hasattr(render_opts, "pixiv_token_configured")
    assert "secret-token-value" not in repr(render_opts)

    runtime_opts = plugin.runtime_options()
    assert runtime_opts.rate_limit_seconds == 0

    assert plugin.reward_settings() == checkin_opts.rewards
    event = event_factory()
    policy = await plugin.safety_policy(event)
    assert policy.general_only_enabled is True
    assert await plugin.checkin_enabled_for(event) == (True, "")


def _forbidden_imports_in(path: Path, forbidden: tuple[str, ...]) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    violations: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                parts = alias.name.split(".")
                if any(name in parts for name in forbidden):
                    violations.append(f"{path.name}:{node.lineno}: import {alias.name}")
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            parts = module.split(".") if module else []
            if any(name in parts for name in forbidden):
                violations.append(f"{path.name}:{node.lineno}: from {'.' * node.level}{module}")
            elif node.level >= 2 and any(alias.name in forbidden for alias in node.names):
                violations.append(
                    f"{path.name}:{node.lineno}: from {'.' * node.level}{module} import "
                    + ",".join(alias.name for alias in node.names)
                )
    return violations


def _internal_import_cycles(package_dir: Path) -> list[list[str]]:
    modules = {path.stem: path for path in package_dir.glob("*.py") if path.stem != "__init__"}
    graph: dict[str, set[str]] = {}
    for stem, path in modules.items():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        deps: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.level == 1 and node.module:
                target = node.module.split(".", 1)[0]
                if target in modules and target != stem:
                    deps.add(target)
        graph[stem] = deps

    cycles: list[list[str]] = []
    state: dict[str, int] = {}
    stack: list[str] = []

    def dfs(node: str) -> None:
        state[node] = 1
        stack.append(node)
        for neighbor in sorted(graph.get(node, ())):
            if state.get(neighbor, 0) == 1:
                cycles.append(stack[stack.index(neighbor) :] + [neighbor])
            elif state.get(neighbor, 0) == 0:
                dfs(neighbor)
        stack.pop()
        state[node] = 2

    for node in sorted(graph):
        if state.get(node, 0) == 0:
            dfs(node)
    return cycles


def test_zero_mixin_and_package_boundary_guards(plugin):
    # (a) Runtime inheritance guards: zero Mixins on plugin and store.
    assert GetPxPlugin.__bases__ == (Star,)
    assert CheckinStore.__bases__ == (object,)
    assert isinstance(plugin.services.pixiv_safety, PixivSafetyEvaluator)
    assert isinstance(plugin.services.pixiv_billing, CoinBillingService)
    assert isinstance(plugin.services.pixiv_search, PixivSearchService)
    assert isinstance(plugin.services.pixiv_commands, PixivCommandService)
    assert isinstance(plugin.services.checkin_renderer, CheckinRenderer)
    assert isinstance(plugin.services.checkin_service, CheckinService)
    assert isinstance(plugin.services.checkin_queries, CheckinQueryService)
    assert isinstance(plugin.services.checkin_shop, CheckinShopService)
    assert isinstance(plugin.services.checkin_commands, CheckinCommandService)

    # (b) AST guard: zero `class *Mixin` definitions anywhere in production source.
    source_paths = [
        *sorted(PLUGIN_ROOT.glob("*.py")),
        *sorted((PLUGIN_ROOT / "pixiv").rglob("*.py")),
        *sorted((PLUGIN_ROOT / "checkin").rglob("*.py")),
        *sorted((PLUGIN_ROOT / "tools").rglob("*.py")),
        *sorted((PLUGIN_ROOT / "plugin_api").rglob("*.py")),
    ]
    mixin_classes = []
    for path in source_paths:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef) and node.name.endswith("Mixin"):
                mixin_classes.append(f"{path.relative_to(PLUGIN_ROOT).as_posix()}:{node.lineno}: {node.name}")
    assert mixin_classes == []

    # (c) Package boundary and acyclicity guards.
    pixiv_violations = [
        item
        for path in sorted((PLUGIN_ROOT / "pixiv").rglob("*.py"))
        for item in _forbidden_imports_in(path, ("checkin", "main"))
    ]
    checkin_violations = [
        item
        for path in sorted((PLUGIN_ROOT / "checkin").rglob("*.py"))
        for item in _forbidden_imports_in(path, ("main", "tools", "plugin_api"))
    ]
    assert pixiv_violations == []
    assert checkin_violations == []
    assert _internal_import_cycles(PLUGIN_ROOT / "pixiv") == []
    assert _internal_import_cycles(PLUGIN_ROOT / "checkin") == []
    assert _internal_import_cycles(PLUGIN_ROOT / "tools") == []
    assert _internal_import_cycles(PLUGIN_ROOT / "plugin_api") == []
