"""管理中心 HTTP 契约、备份隔离、宿主注册及发布资源。"""

from contextlib import closing
from datetime import date
from io import BytesIO
import json
import os
from pathlib import Path
import re
from unittest.mock import AsyncMock

import pytest
from astrbot.core.star.filter.command import CommandFilter
from astrbot.core.star.filter.command_group import CommandGroupFilter
from astrbot.core.star.filter.permission import PermissionType, PermissionTypeFilter
from astrbot.core.star.star_handler import EventType, star_handlers_registry
from quart import Quart
from werkzeug.datastructures import FileStorage

from astrbot_plugin_get_px.checkin import CheckinStore
from astrbot_plugin_get_px.checkin.commands import MAX_CHECKIN_BACKUP_BYTES, MAX_CHECKIN_BACKUP_FILES
from astrbot_plugin_get_px.group_safety import CONFIG_KEY, IDS_KEY, TERMS_KEY
from astrbot_plugin_get_px.main import PLUGIN_NAME, PLUGIN_VERSION
from astrbot_plugin_get_px.scripts.ci import check_plugin_lifecycle as lifecycle
from astrbot_plugin_get_px.scripts.ci import check_plugin_quality_gate as gate

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def client(plugin):
    app = Quart(__name__)
    plugin.safety_service.data_dir = plugin.data_dir

    def register(route, handler, methods, description):
        assert route.startswith(f"/{PLUGIN_NAME}/")
        app.add_url_rule(route.removeprefix(f"/{PLUGIN_NAME}"), view_func=handler, methods=methods)

    plugin.context.register_web_api = register
    plugin.plugin_web_api.register()
    return app.test_client()


async def ok(request):
    response = await request
    payload = await response.get_json()
    assert response.status_code == 200 and payload["success"], payload
    return payload


@pytest.mark.asyncio
async def test_overview_ranking_trend_and_members(client, store):
    for user, group in [("1", "A"), ("2", "B"), ("1", "B")]:
        await store.checkin(user_id=user, username="Alice" + user, bot_name="neko", group_id=group)
    overview = await ok(client.get("/overview"))
    assert overview["today_checkins"] == overview["active_groups"] == overview["month_users"] == 2
    ranking = await ok(client.get("/checkin-ranking?group_id=A&type=month"))
    assert [entry["user_id"] for entry in ranking["entries"]] == ["1"]
    assert "all_entries" not in ranking
    trend = await ok(client.get("/checkin-trend?group_id=B&days=7"))
    assert [row["count"] for row in trend["trend"]] == [0] * 6 + [2]
    assert (await client.get("/checkin-trend?group_id=B&days=8")).status_code == 400
    assert (await client.get("/checkin-ranking?group_id=C")).status_code == 400
    members = await ok(client.get("/checkin-members?query=Alice1"))
    assert members["total"] == 1
    body = dict(user_id="1", coins=800, affection=66.6, total_days=20, streak_days=7)
    update = "/checkin-members/update"
    result = await ok(client.post(update, json=body))
    assert result["member"]["coins"] == 800
    assert (await client.post(update, json={**body, "total_days": 2})).status_code == 400
    assert (await client.post(update, json={**body, "user_id": "404"})).status_code == 404
    assert (await store.find_profile("1")).coins == 800


@pytest.mark.asyncio
async def test_safety_edits_share_live_config_and_reject_duplicate_group(client, plugin):
    origin = "bot:GroupMessage:1"
    payload = dict(name="插画", sessions=[origin], allow_r18=True, custom_terms=["local"])
    saved = await ok(client.post("/content-safety/groups/save", json=payload))
    assert (await client.post("/content-safety/groups/save", json=payload)).status_code == 400
    await ok(client.post("/content-safety/global", json={TERMS_KEY: ["global"], IDS_KEY: ["001"]}))
    current = await ok(client.get("/content-safety"))
    assert current[CONFIG_KEY] == [saved["group"]] and current[IDS_KEY] == ["1"]
    rule = await plugin.safety_service.resolve(origin)
    assert set(rule.custom_terms) == {"global", "local"} and not rule.general_only_enabled
    await ok(client.post("/content-safety/groups/remove", json={"group_id": saved["group"]["group_id"]}))
    assert (await plugin.safety_service.resolve(origin)).general_only_enabled
    overview = await ok(client.get("/overview"))
    assert overview["blacklist_count"] == overview["custom_term_count"] == 1


@pytest.mark.asyncio
async def test_blacklist_add_fetches_one_record_and_thumb_batches_cap_at_32(client, plugin, image_index):
    lookup = image_index.get_blacklist_illust = AsyncMock(wraps=image_index.get_blacklist_illust)
    listing = image_index.list_blacklist_illusts = AsyncMock(wraps=image_index.list_blacklist_illusts)
    item = await ok(client.post("/image-blacklist/add", json={"illust_id": "001", "reason": "manual"}))
    assert item["record"]["illust_id"] == "1" and item["record"]["title"] == "作品1"
    lookup.assert_awaited_once_with("1")
    listing.assert_not_awaited()
    assert plugin.config["content_dedupe"][IDS_KEY] == ["1"]
    ids = [str(i) for i in range(1, 36)]
    response = await ok(client.post("/image-blacklist/thumb-data-batch", json={"ids": ["", "1", *ids]}))
    assert response["thumbs"]["1"].startswith("data:image/")
    assert response["missing"] == ids[1:32]
    await ok(client.post("/image-blacklist/remove", json={"illust_id": "1"}))
    assert (await ok(client.get("/image-blacklist")))["records"] == []


@pytest.mark.asyncio
async def test_restricted_thumbnail_never_downloads(client, plugin, illust_factory):
    plugin.client.illust_detail = AsyncMock(return_value=illust_factory(7, x_restrict=1))
    await ok(client.post("/image-blacklist/add", json={"illust_id": "7"}))
    plugin.downloader.download.assert_not_awaited()
    assert plugin.config["content_dedupe"][IDS_KEY] == ["7"]


def upload(client, body):
    file = FileStorage(stream=BytesIO(body), filename="backup.json", name="file", content_type="application/json")
    return client.post("/checkin-import", files={"file": file})


@pytest.mark.asyncio
@pytest.mark.parametrize("version", [6, 7])
async def test_import_restores_only_checkin_and_writes_rollback(client, plugin, store, tmp_path, version):
    source = CheckinStore(tmp_path / "source")
    await source.checkin(user_id="new", username="source", bot_name="neko")
    snapshot = await source.export_snapshot()
    assert snapshot["schema_version"] == 7
    snapshot["schema_version"] = version
    if version == 6:
        snapshot["records"][0].pop("render_tier")
    snapshot["omnidraw_quota_purchases"] = [{"user_id": "retired"}]
    package = dict(
        kind="plugin_data_export",
        schema_version=1,
        plugin_name=PLUGIN_NAME,
        checkin=snapshot,
        safety={IDS_KEY: ["42"]},
        legacy_safety_archives=[{"old": True}],
    )
    await store.add_coins(user_id="old", amount=42)
    original = await store.export_snapshot()
    write, restore = plugin._write_checkin_snapshot_file, store._import_snapshot_sync
    stages = []

    def save_backup(*args, **kwargs):
        stages.append(("backup", store._lock.locked()))
        return write(*args, **kwargs)

    def overwrite(snapshot):
        stages.append(("import", store._lock.locked()))
        return restore(snapshot)

    plugin._write_checkin_snapshot_file = save_backup
    store._import_snapshot_sync = overwrite
    data = json.dumps(package if version == 7 else snapshot).encode()
    if version == 6:
        data = data.ljust(MAX_CHECKIN_BACKUP_BYTES)
    result = await ok(upload(client, data))
    assert stages == [("backup", True), ("import", True)]
    assert result["users"] == result["records"] == 1 and "rollback_path" not in result
    rollback = tmp_path / "checkin_backups" / result["rollback_file"]
    assert json.loads(rollback.read_text(encoding="utf-8"))["users"] == original["users"]
    assert await store.find_profile("old") is None
    assert (await store.find_profile("new")).total_days == 1
    exported = await store.export_snapshot()
    assert "omnidraw_quota_purchases" not in exported
    assert exported["records"][0]["render_tier"] == "省流量"
    assert plugin.config["content_dedupe"][IDS_KEY] == []
    assert not await plugin.safety_service.legacy_archives()


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", ["json", "oversize", "version", "duplicate"])
async def test_rejected_import_never_evicts_existing_backups(client, store, tmp_path, invalid):
    folder = tmp_path / "checkin_backups"
    folder.mkdir()
    for i in range(MAX_CHECKIN_BACKUP_FILES):
        (folder / f"backup-{i}.json").write_bytes(b"original")
    before = set(folder.iterdir())
    await store.checkin(user_id="kept", username="Alice", bot_name="neko")
    snapshot = await store.export_snapshot()
    body = json.dumps(snapshot).encode()
    if invalid == "json":
        body = b"{"
    elif invalid == "oversize":
        assert MAX_CHECKIN_BACKUP_BYTES == 5 * 1024 * 1024
        body = body.ljust(MAX_CHECKIN_BACKUP_BYTES + 1)
    elif invalid == "version":
        body = json.dumps({**snapshot, "schema_version": 5}).encode()
    else:
        body = json.dumps({**snapshot, "records": snapshot["records"] * 2}).encode()
    response = await upload(client, body)
    assert response.status_code == 400 and not (await response.get_json())["success"]
    assert set(folder.iterdir()) == before and all(p.read_bytes() == b"original" for p in before)
    assert (await store.export_snapshot())["records"] == snapshot["records"]


@pytest.mark.asyncio
async def test_import_transaction_rolls_back_on_insert_failure(client, store, tmp_path):
    await store.add_coins(user_id="old", amount=99)
    source = CheckinStore(tmp_path / "source")
    await source.add_coins(user_id="new", amount=50)
    with closing(store._connect()) as conn, conn:
        conn.execute("""CREATE TRIGGER fail_insert BEFORE INSERT ON checkin_users
                        BEGIN SELECT RAISE(ABORT, 'sensitive'); END""")
    response = await upload(client, json.dumps(await source.export_snapshot()).encode())
    assert response.status_code == 500 and "sensitive" not in (await response.get_json())["error"]
    assert (await store.find_profile("old")).coins == 99
    assert await store.find_profile("new") is None
    assert list((tmp_path / "checkin_backups").glob("*.json"))


@pytest.mark.asyncio
async def test_cache_stats_and_clear_safe_scope(client, plugin, tmp_path):
    card = plugin.checkin_cache.root / "2026-07-20" / ("a" * 64 + ".jpg")
    card.parent.mkdir()
    card.write_bytes(b"card")
    temp = tmp_path / "temp"
    temp.mkdir()
    old, active, other = [temp / name for name in ("get_px_old.jpg", "get_px_active.jpg", "other.jpg")]
    for path in (old, active, other):
        path.write_bytes(b"image")
    os.utime(old, (1, 1))
    stats = await ok(client.get("/cache-storage"))
    assert stats["card_cache_bytes"] == 4 and stats["temp_download_bytes"] == 10
    assert stats["total_count"] == 3
    clear = await ok(client.post("/cache-storage/clear"))
    assert clear["deleted_files"] == 2 and clear["skipped_active"] == 1
    assert not old.exists() and not card.exists()
    assert active.exists() and other.exists()
    assert (await ok(client.get("/cache-storage")))["total_count"] == 1


def test_unregister_only_owned_routes(plugin):
    context = plugin.context
    foreign = ("/foreign", object(), ["GET"], "other")
    routes = context.registered_web_apis = [foreign]
    context.register_web_api = lambda *route: routes.append(route)
    plugin.plugin_web_api.register()
    assert len(routes) > 1
    plugin.plugin_web_api.unregister()
    assert context.registered_web_apis == [foreign]


def test_registered_commands_and_admin_permissions():
    paths, admins = set(), set()
    handlers = star_handlers_registry.get_handlers_by_event_type(EventType.AdapterMessageEvent)
    for handler in handlers:
        if PLUGIN_NAME not in str(handler.handler_module_path):
            continue
        for rule in handler.event_filters:
            if isinstance(rule, (CommandFilter, CommandGroupFilter)):
                paths.update(rule.get_complete_command_names())
            if isinstance(rule, PermissionTypeFilter) and rule.permission_type == PermissionType.ADMIN:
                admins.add(handler.handler_name)
    assert {
        "p",
        "pr",
        "pd",
        "签到",
        "签到日历",
        "刷新背景",
        "签到主题 购买",
        "签到排行 今日",
        "签到管理 导出",
    } <= paths
    required = {"preview", "export", "event_add", "event_delete", "event_list"}
    assert {f"cmd_checkin_{suffix}" for suffix in required} <= admins


def test_page_resource_closure_and_relative_api_paths():
    page = gate.PAGE_DIR
    files = gate.resource_closure(page / "index.html", page)
    assert {"app.js", "styles.css", "safety.css", "settings.mjs", "safety.mjs", "ui.mjs"} <= {f.name for f in files}
    assert set(page.glob("*.mjs")) <= files
    source = "\n".join(f.read_text(encoding="utf-8") for f in files if f.suffix in {".js", ".mjs"})
    endpoints = re.findall(r'(?:apiGet|apiPost|download|upload)\("([^"]+)"', source)
    assert endpoints and all(not re.match(r"^(?:/|\.\./|\w+:)", url) for url in endpoints)


@pytest.mark.parametrize("reference", ["missing.svg", "../outside.svg"])
def test_nested_resource_must_exist_inside_page(tmp_path, reference):
    page = tmp_path / "page"
    page.mkdir()
    (tmp_path / "outside.svg").touch()
    (page / "index.html").write_text('<link href="style.css">', encoding="utf-8")
    (page / "style.css").write_text(f"div{{background:url({reference})}}", encoding="utf-8")
    with pytest.raises(SystemExit):
        gate.resource_closure(page / "index.html")


@pytest.mark.parametrize("plugin_relative,root_relative", [("p", "p/root"), ("root/p", "root")])
def test_stage_plugin_rejects_containing_paths(tmp_path, plugin_relative, root_relative):
    plugin_dir = tmp_path / plugin_relative
    astrbot_root = tmp_path / root_relative
    plugin_dir.mkdir(parents=True)
    astrbot_root.mkdir(parents=True, exist_ok=True)

    with pytest.raises(ValueError, match="不能互相包含"):
        lifecycle.stage_plugin(plugin_dir=plugin_dir, astrbot_root=astrbot_root, plugin_name="example")


def test_lifecycle_detects_old_tool_instances_and_final_tool_residue():
    tool = object()
    baseline = lifecycle.RuntimeSnapshot()
    loaded = lifecycle._delta(baseline, lifecycle.RuntimeSnapshot(tools=(tool,)))
    with pytest.raises(lifecycle.LifecycleCheckError):
        lifecycle._assert_reload_released(loaded, lifecycle.RuntimeSnapshot(tools=(tool,)))
    assert lifecycle._resource_counts(loaded)[-1] == 1
    lifecycle._assert_reload_released(loaded, lifecycle.RuntimeSnapshot(tools=(object(),)))


def test_release_metadata_matches_runtime_and_readme():
    metadata = (ROOT / "metadata.yaml").read_text(encoding="utf-8")
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    assert re.search(r"^version:\s*(\S+)$", metadata, re.M).group(1) == PLUGIN_VERSION
    assert f"version-{PLUGIN_VERSION.removeprefix('v')}-" in readme
    release = re.search(r"^## (v\d+\.\d+\.\d+) \((\d{4}-\d{2}-\d{2})\)$", changelog, re.M)
    assert release and release[1] == PLUGIN_VERSION and date.fromisoformat(release[2]) <= date.today()
    assert f"CHANGELOG.md#{PLUGIN_VERSION.replace('.', '')}-{release[2]}" in readme
