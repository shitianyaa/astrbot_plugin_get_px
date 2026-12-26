"""管理中心 HTTP 契约、备份隔离、宿主注册及发布资源。"""

import asyncio
from contextlib import closing
from datetime import date, datetime
from io import BytesIO
import json
import os
from pathlib import Path
import re
import threading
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
from astrbot_plugin_get_px.plugin_api.api import PluginWebApi
from astrbot_plugin_get_px.scripts.ci import check_plugin_lifecycle as lifecycle
from astrbot_plugin_get_px.scripts.ci import check_plugin_quality_gate as gate

ROOT = Path(__file__).resolve().parents[1]

# 独立静态契约：不从注册表动态派生，用于冻结管理中心全部 22 条 HTTP 路由（10 GET + 12 POST）。
EXPECTED_WEB_API_ROUTES = frozenset(
    {
        ("GET", "/overview"),
        ("GET", "/checkin-groups"),
        ("GET", "/checkin-ranking"),
        ("GET", "/checkin-trend"),
        ("GET", "/checkin-members"),
        ("POST", "/checkin-members/update"),
        ("GET", "/content-safety"),
        ("POST", "/content-safety/global"),
        ("POST", "/content-safety/groups/save"),
        ("POST", "/content-safety/groups/remove"),
        ("POST", "/content-safety/terms/add"),
        ("POST", "/content-safety/terms/remove"),
        ("GET", "/image-blacklist"),
        ("POST", "/image-blacklist/add"),
        ("POST", "/image-blacklist/remove"),
        ("POST", "/image-blacklist/thumb-data-batch"),
        ("GET", "/data-export"),
        ("POST", "/checkin-import"),
        ("GET", "/cache-storage"),
        ("POST", "/cache-storage/clear"),
        ("GET", "/settings"),
        ("POST", "/settings/update"),
    }
)


def test_web_api_route_contract_matches_expected_22_routes(plugin):
    assert sum(1 for method, _ in EXPECTED_WEB_API_ROUTES if method == "GET") == 10
    assert sum(1 for method, _ in EXPECTED_WEB_API_ROUTES if method == "POST") == 12
    assert len(EXPECTED_WEB_API_ROUTES) == 22

    recorded: list[tuple[str, str]] = []

    def register(route, handler, methods, description):
        assert route.startswith(f"/{PLUGIN_NAME}/")
        relative = route.removeprefix(f"/{PLUGIN_NAME}")
        for method in methods:
            recorded.append((method, relative))

    plugin.context.register_web_api = register
    plugin.plugin_web_api.register()

    assert len(recorded) == len(set(recorded)) == 22
    assert frozenset(recorded) == EXPECTED_WEB_API_ROUTES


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
    assert (await client.get("/checkin-trend?group_id=C&days=7")).status_code == 400
    assert (await client.get("/checkin-trend?days=7")).status_code == 400
    assert (await client.get("/checkin-ranking?group_id=C")).status_code == 400
    assert (await client.get("/checkin-ranking")).status_code == 400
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
async def test_checkin_groups_listing_ordering_and_errors(client, plugin, store):
    assert (await ok(client.get("/checkin-groups")))["groups"] == []

    store.date_key = "2026-06-23"
    await store.checkin(user_id="1", username="U1", bot_name="neko", group_id="Z", group_name="旧群Z", platform="aiocqhttp")
    await store.checkin(user_id="2", username="U2", bot_name="neko", group_id="A", group_name="旧群A", platform="aiocqhttp")
    store.date_key = "2026-06-24"
    await store.checkin(user_id="1", username="U1", bot_name="neko", group_id="B", group_name="今日群B", platform="aiocqhttp")
    await store.checkin(user_id="2", username="U2", bot_name="neko", group_id="B", group_name="今日群B", platform="aiocqhttp")
    await store.checkin(user_id="3", username="U3", bot_name="neko", group_id="C", group_name="今日群C", platform="qq_official")

    payload = await ok(client.get("/checkin-groups"))
    groups = payload["groups"]
    assert [row["group_id"] for row in groups] == ["B", "C", "A", "Z"]
    assert groups[0]["group_name"] == "今日群B"
    assert groups[0]["platform"] == "aiocqhttp"
    assert groups[0]["today_count"] == 2
    assert groups[0]["month_count"] == 2
    assert groups[0]["last_seen_at"] == "2026-06-24T12:00:00+08:00"
    assert groups[1]["platform"] == "qq_official"
    assert groups[2]["today_count"] == 0 and groups[2]["month_count"] == 1

    store.list_checkin_groups = AsyncMock(side_effect=RuntimeError("db-secret"))
    error_resp = await client.get("/checkin-groups")
    error_body = await error_resp.get_json()
    assert error_resp.status_code == 500 and error_body["success"] is False
    assert "db-secret" not in error_body["error"]

    plugin.checkin_store = None
    uninit_resp = await client.get("/checkin-groups")
    assert uninit_resp.status_code == 503 and (await uninit_resp.get_json())["success"] is False


@pytest.mark.asyncio
async def test_data_export_headers_no_secrets_and_import_roundtrip(client, plugin, store, image_index, tmp_path):
    plugin.config["pixiv_source"]["pixiv_refresh_token"] = "SECRET_PIXIV_TOKEN_123"
    plugin.config["runtime"]["network_proxy_url"] = "http://proxyuser:proxypass@127.0.0.1:10808"

    await store.checkin(user_id="u1", username="Alice", bot_name="neko", group_id="G1")
    await ok(client.post("/content-safety/global", json={TERMS_KEY: ["exported_term"], IDS_KEY: ["123"]}))
    await ok(
        client.post(
            "/content-safety/groups/save",
            json=dict(name="导出组", sessions=["bot:GroupMessage:9"], allow_r18=False, custom_terms=["local"]),
        )
    )
    await image_index.add_blacklist_illust(
        illust_id="123",
        title="屏蔽作品",
        author="画师",
        source="manual",
        reason="test",
        added_by="web",
    )
    archive_dir = tmp_path / "safety_legacy_backups"
    archive_dir.mkdir(parents=True, exist_ok=True)
    archive_data = {"schema_version": 1, "kind": "legacy_safety_archive", "legacy": {"note": "kept"}}
    (archive_dir / "legacy-deadbeef.json").write_text(json.dumps(archive_data), encoding="utf-8")

    response = await client.get("/data-export")
    assert response.status_code == 200
    assert response.headers.get("Content-Type", "").startswith("application/json")
    disposition = response.headers.get("Content-Disposition", "")
    assert "attachment" in disposition and "get-px-data.json" in disposition

    raw_bytes = await response.get_data()
    raw_text = raw_bytes.decode("utf-8")
    for secret in (
        "SECRET_PIXIV_TOKEN_123",
        "proxyuser",
        "proxypass",
        "pixiv_refresh_token",
        "network_proxy_url",
    ):
        assert secret not in raw_text

    package = json.loads(raw_text)
    assert package["kind"] == "plugin_data_export"
    assert package["schema_version"] == 1
    assert package["plugin_name"] == PLUGIN_NAME
    assert datetime.fromisoformat(package["exported_at"]).tzinfo is not None
    assert package["checkin"]["users"]
    assert package["safety"][TERMS_KEY] == ["exported_term"]
    assert package["safety"][IDS_KEY] == ["123"]
    assert len(package["safety"][CONFIG_KEY]) == 1
    assert any(item["illust_id"] == "123" for item in package["blacklist_metadata"])
    assert package["legacy_safety_archives"] == [archive_data]

    await store.add_coins(user_id="other", amount=77)
    imported = await ok(upload(client, raw_bytes))
    assert imported["users"] == 1 and imported["records"] == 1
    assert await store.find_profile("u1") is not None
    assert await store.find_profile("other") is None

    store.export_snapshot = AsyncMock(side_effect=RuntimeError("export-secret"))
    err = await client.get("/data-export")
    err_body = await err.get_json()
    assert err.status_code == 500 and "export-secret" not in err_body["error"]

    plugin.checkin_store = None
    uninit = await client.get("/data-export")
    assert uninit.status_code == 503 and (await uninit.get_json())["success"] is False


@pytest.mark.asyncio
async def test_settings_snapshot_formal_groups_conditions_and_hidden_keys(client, plugin):
    plugin.config["pixiv_source"]["max_count"] = 9
    plugin.config["runtime"]["rate_limit_seconds"] = 12
    plugin.config["checkin_basic"]["card"] = {"checkin_card_quality_tier": "清晰"}
    plugin.config["checkin_basic"]["checkin_affection_bonus_enabled"] = False
    plugin.config["content_dedupe"]["group_content_safety_policies"] = [{"old": True}]
    plugin.config["content_dedupe"]["private_content_safety_policies"] = [{"old": True}]
    plugin.config["content_dedupe"]["group_content_safety_policies_migrated"] = True

    payload = await ok(client.get("/settings"))
    groups = payload["groups"]
    assert [group["key"] for group in groups] == [
        "pixiv_source",
        "content_dedupe",
        "checkin_basic",
        "checkin_shop",
        "runtime",
    ]
    by_group = {group["key"]: group for group in groups}
    assert by_group["checkin_shop"]["condition"] == {"checkin_enabled": True}

    fields = {
        group["key"]: {field["key"]: field for field in group["fields"]}
        for group in groups
    }
    assert fields["pixiv_source"]["max_count"]["type"] == "int"
    assert fields["pixiv_source"]["max_count"]["value"] == 9
    assert fields["pixiv_source"]["p_coin_cost"]["condition"] == {"checkin_enabled": True}
    assert fields["runtime"]["rate_limit_seconds"]["value"] == 12
    assert fields["checkin_basic"]["checkin_card_quality_tier"]["value"] == "清晰"
    assert fields["checkin_basic"]["checkin_card_quality_tier"]["condition"] == {"checkin_enabled": True}
    assert fields["checkin_basic"]["checkin_background_tag"]["condition"] == {
        "checkin_enabled": True,
        "checkin_background_mode": "pixiv_daily",
    }
    for key, view in (
        ("global_safety_terms", "safety"),
        ("keyword_match_mode", "safety"),
        ("global_blacklisted_illust_ids", "safety"),
        ("safety_groups", "policies"),
    ):
        assert fields["content_dedupe"][key]["delegated"] is True
        assert fields["content_dedupe"][key]["view"] == view

    all_field_keys = {field["key"] for group in groups for field in group["fields"]}
    hidden_keys = {
        "safety_rules_version",
        "group_content_safety_policies",
        "private_content_safety_policies",
        "group_content_safety_policies_migrated",
        "checkin_affection_bonus_enabled",
        "affection",
        "streak",
        "card",
        "greeting",
        "group_id",
    }
    assert all_field_keys.isdisjoint(hidden_keys)

    original_cfg_get = plugin._cfg_get
    plugin._cfg_get = lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("cfg-secret"))
    try:
        err = await client.get("/settings")
        err_body = await err.get_json()
        assert err.status_code == 500 and "cfg-secret" not in err_body["error"]
    finally:
        plugin._cfg_get = original_cfg_get


@pytest.mark.asyncio
async def test_settings_update_validates_and_rolls_back_preserving_refs(client, plugin):
    plugin.config["checkin_basic"]["card"] = {"checkin_card_quality_tier": "省流量"}
    plugin.config["checkin_basic"]["greeting"] = {"checkin_hitokoto_categories": ["动画"]}

    updated = await ok(
        client.post(
            "/settings/update",
            json={
                "groups": {
                    "runtime": {"rate_limit_seconds": 9},
                    "checkin_basic": {
                        "checkin_card_quality_tier": "清晰",
                        "checkin_hitokoto_categories": ["游戏"],
                    },
                }
            },
        )
    )
    assert updated["reload_required"] is True
    assert updated["values"] == {
        "runtime": {"rate_limit_seconds": 9},
        "checkin_basic": {
            "checkin_card_quality_tier": "清晰",
            "checkin_hitokoto_categories": ["游戏"],
        },
    }
    assert plugin.config["runtime"]["rate_limit_seconds"] == 9
    assert plugin.config["checkin_basic"]["card"]["checkin_card_quality_tier"] == "清晰"
    assert plugin.config["checkin_basic"]["greeting"]["checkin_hitokoto_categories"] == ["游戏"]
    assert plugin.config.save_config.call_count == 1

    invalid_bodies = [
        [],
        {},
        {"groups": []},
        {"groups": {}},
        {"groups": {"unknown": {"x": 1}}},
        {"groups": {"content_dedupe": {"safety_rules_version": 2}}},
        {"groups": {"content_dedupe": {"global_safety_terms": ["x"]}}},
        {"groups": {"runtime": {"no_such_field": 1}}},
        {"groups": {"pixiv_source": {"max_count": "5"}}},
        {"groups": {"pixiv_source": {"max_count": 99}}},
        {"groups": {"pixiv_source": {"preferred_image_source": "Other"}}},
        {"groups": {"pixiv_source": {"p_coin_cost": 3}}},
        {"groups": {"checkin_basic": {"checkin_coin_min": 200, "checkin_coin_max": 100}}},
        {"groups": {"runtime": {"network_proxy_url": "ftp://127.0.0.1:21"}}},
    ]
    for body in invalid_bodies:
        resp = await client.post("/settings/update", json=body)
        assert resp.status_code == 400 and (await resp.get_json())["success"] is False, body
    bad_json = await client.post("/settings/update", data=b"{", headers={"Content-Type": "application/json"})
    assert bad_json.status_code == 400

    orig_runtime = plugin.config["runtime"]
    orig_dedupe = plugin.config["content_dedupe"]
    orig_safety_groups = orig_dedupe[CONFIG_KEY]
    orig_basic = plugin.config["checkin_basic"]
    orig_card = orig_basic["card"]
    orig_greeting = orig_basic["greeting"]
    orig_hitokoto = orig_greeting["checkin_hitokoto_categories"]

    plugin.config.save_config.side_effect = OSError("disk full secret")
    failed = await client.post(
        "/settings/update",
        json={
            "groups": {
                "runtime": {"rate_limit_seconds": 33},
                "content_dedupe": {"filter_manga": False},
                "checkin_basic": {
                    "checkin_card_quality_tier": "极致",
                    "checkin_hitokoto_categories": ["文学"],
                },
            }
        },
    )
    failed_body = await failed.get_json()
    assert failed.status_code == 500 and failed_body["success"] is False
    assert "disk full secret" not in failed_body["error"]

    assert plugin.config["runtime"] is orig_runtime
    assert plugin.config["runtime"]["rate_limit_seconds"] == 9
    assert plugin.config["content_dedupe"] is orig_dedupe
    assert plugin.config["content_dedupe"]["filter_manga"] is True
    assert plugin.config["content_dedupe"][CONFIG_KEY] is orig_safety_groups
    assert plugin.config["checkin_basic"] is orig_basic
    assert plugin.config["checkin_basic"]["card"] is orig_card
    assert plugin.config["checkin_basic"]["card"]["checkin_card_quality_tier"] == "清晰"
    assert plugin.config["checkin_basic"]["greeting"] is orig_greeting
    assert plugin.config["checkin_basic"]["greeting"]["checkin_hitokoto_categories"] is orig_hitokoto
    assert orig_hitokoto == ["游戏"]


@pytest.mark.asyncio
async def test_safety_edits_share_live_config_and_reject_duplicate_group(client, plugin):
    origin = "bot:GroupMessage:1"
    payload = dict(name="插画", sessions=[origin], allow_r18=True, custom_terms=["local"])
    saved = await ok(client.post("/content-safety/groups/save", json=payload))
    assert (await client.post("/content-safety/groups/save", json=payload)).status_code == 400
    assert (await client.post("/content-safety/groups/save", json={**payload, "group_id": "missing"})).status_code == 404
    await ok(client.post("/content-safety/global", json={TERMS_KEY: ["global"], IDS_KEY: ["001"]}))
    current = await ok(client.get("/content-safety"))
    assert current[CONFIG_KEY] == [saved["group"]] and current[IDS_KEY] == ["1"]
    rule = await plugin.safety_service.resolve(origin)
    assert set(rule.custom_terms) == {"global", "local"} and not rule.general_only_enabled
    assert (await client.post("/content-safety/groups/remove", json={"group_id": "missing"})).status_code == 404
    await ok(client.post("/content-safety/groups/remove", json={"group_id": saved["group"]["group_id"]}))
    assert (await plugin.safety_service.resolve(origin)).general_only_enabled
    overview = await ok(client.get("/overview"))
    assert overview["blacklist_count"] == overview["custom_term_count"] == 1


@pytest.mark.asyncio
async def test_content_safety_term_add_normalize_dedupe_errors_and_visibility(client, plugin):
    added = await ok(client.post("/content-safety/terms/add", json={"term": "  ＡＢＣ  "}))
    assert added[TERMS_KEY] == ["ＡＢＣ"]
    deduped = await ok(client.post("/content-safety/terms/add", json={"term": "abc"}))
    assert deduped[TERMS_KEY] == ["ＡＢＣ"]
    more = await ok(client.post("/content-safety/terms/add", json={"term": "alpha"}))
    assert more[TERMS_KEY] == ["ＡＢＣ", "alpha"]

    assert (await ok(client.get("/content-safety")))[TERMS_KEY] == ["ＡＢＣ", "alpha"]
    assert (await ok(client.get("/overview")))["custom_term_count"] == 2
    assert set((await plugin.safety_service.resolve("bot:GroupMessage:1")).custom_terms) == {"ＡＢＣ", "alpha"}

    for bad in ([], {}, {"term": "   "}, {"term": "a\nb"}, {"term": "x" * 65}, {"term": 123}):
        resp = await client.post("/content-safety/terms/add", json=bad)
        assert resp.status_code == 400 and (await resp.get_json())["success"] is False, bad

    orig_terms = plugin.config["content_dedupe"][TERMS_KEY]
    plugin.config.save_config.side_effect = OSError("save secret")
    failed = await client.post("/content-safety/terms/add", json={"term": "beta"})
    failed_body = await failed.get_json()
    assert failed.status_code == 500 and "save secret" not in failed_body["error"]
    assert plugin.config["content_dedupe"][TERMS_KEY] is orig_terms
    assert orig_terms == ["ＡＢＣ", "alpha"]

    plugin.safety_service = None
    assert (await client.post("/content-safety/terms/add", json={"term": "gamma"})).status_code == 503


@pytest.mark.asyncio
async def test_content_safety_term_remove_normalized_order_local_and_errors(client, plugin):
    origin = "bot:GroupMessage:2"
    await ok(
        client.post(
            "/content-safety/groups/save",
            json=dict(name="局部组", sessions=[origin], allow_r18=False, custom_terms=["Alpha", "local_term"]),
        )
    )
    await ok(client.post("/content-safety/global", json={TERMS_KEY: ["Alpha", "Beta", "Gamma"]}))

    removed = await ok(client.post("/content-safety/terms/remove", json={"term": "  ａｌｐｈａ "}))
    assert removed[TERMS_KEY] == ["Beta", "Gamma"]
    missing = await ok(client.post("/content-safety/terms/remove", json={"term": "nonexistent"}))
    assert missing[TERMS_KEY] == ["Beta", "Gamma"]

    current = await ok(client.get("/content-safety"))
    assert current[TERMS_KEY] == ["Beta", "Gamma"]
    assert current[CONFIG_KEY][0]["custom_terms"] == ["Alpha", "local_term"]
    assert set((await plugin.safety_service.resolve(origin)).custom_terms) == {"Beta", "Gamma", "Alpha", "local_term"}

    for bad in ([], {}, {"term": "  "}, {"term": "x\t"}):
        resp = await client.post("/content-safety/terms/remove", json=bad)
        assert resp.status_code == 400 and (await resp.get_json())["success"] is False, bad

    orig_terms = plugin.config["content_dedupe"][TERMS_KEY]
    plugin.config.save_config.side_effect = OSError("remove secret")
    failed = await client.post("/content-safety/terms/remove", json={"term": "Beta"})
    failed_body = await failed.get_json()
    assert failed.status_code == 500 and "remove secret" not in failed_body["error"]
    assert plugin.config["content_dedupe"][TERMS_KEY] is orig_terms
    assert orig_terms == ["Beta", "Gamma"]

    plugin.safety_service = None
    assert (await client.post("/content-safety/terms/remove", json={"term": "Beta"})).status_code == 503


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
    assert len(response["thumbs"]) + len(response["missing"]) == 32
    assert await ok(client.post("/image-blacklist/thumb-data-batch", json={"ids": "not-a-list"})) == {
        "success": True,
        "thumbs": {},
        "missing": [],
    }
    assert (await client.post("/image-blacklist/thumb-data-batch", json=[])).status_code == 400
    await ok(client.post("/image-blacklist/remove", json={"illust_id": "1"}))
    assert (await ok(client.get("/image-blacklist")))["records"] == []


@pytest.mark.asyncio
async def test_blacklist_partial_success_and_error_branches(client, plugin, image_index):
    for bad in ([], {"illust_id": "abc"}, {"illust_id": "9", "reason": "x" * 201}):
        resp = await client.post("/image-blacklist/add", json=bad)
        assert resp.status_code == 400 and (await resp.get_json())["success"] is False, bad

    image_index.add_blacklist_illust = AsyncMock(side_effect=RuntimeError("meta-add-fail"))
    added = await ok(client.post("/image-blacklist/add", json={"illust_id": "9"}))
    assert added["record"] == {"illust_id": "9"} and added["warning"]
    assert "9" in plugin.config["content_dedupe"][IDS_KEY]

    image_index.remove_blacklist_illust = AsyncMock(side_effect=RuntimeError("meta-del-fail"))
    removed = await ok(client.post("/image-blacklist/remove", json={"illust_id": "9"}))
    assert removed["record"] == {"illust_id": "9"} and removed["warning"]
    assert "9" not in plugin.config["content_dedupe"][IDS_KEY]

    plugin.config.save_config.side_effect = OSError("rule-secret")
    rule_err = await client.post("/image-blacklist/add", json={"illust_id": "11"})
    rule_err_body = await rule_err.get_json()
    assert rule_err.status_code == 500 and "rule-secret" not in rule_err_body["error"]
    assert "11" not in plugin.config["content_dedupe"][IDS_KEY]

    plugin.image_index = None
    assert (await client.post("/image-blacklist/add", json={"illust_id": "11"})).status_code == 503
    assert (await client.post("/image-blacklist/thumb-data-batch", json={"ids": ["1"]})).status_code == 503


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
async def test_inflight_charge_rejects_adjustment_and_import_before_backup(
    client, store, tmp_path
):
    signed = await store.checkin(user_id="1", username="Alice", bot_name="neko")
    hold = await store.acquire_image_hold(
        user_id="1", unit_cost=20, requested_count=1, allow_partial=False
    )
    snapshot = await store.export_snapshot()
    backups = tmp_path / "checkin_backups"
    update = "/checkin-members/update"
    payload = dict(user_id="1", coins=19, affection=9.0, total_days=1, streak_days=1)
    for response in (
        await client.post(update, json=payload),
        await upload(client, json.dumps(snapshot).encode()),
    ):
        assert response.status_code == 409
        body = await response.get_json()
        assert not body["success"] and "取图" in body["error"]
    assert not list(backups.glob("*.json"))
    assert await store.find_profile("1") == signed.profile
    await ok(client.post(update, json={**payload, "coins": 20}))
    assert await store.get_balance_snapshot("1") == (20, 20)
    assert await store.get_today_record("1") == signed.record
    await store.settle_image_hold(user_id="1", owner=hold.owner, actual_cost=20)
    assert await store.get_balance_snapshot("1") == (0, 0)
    restored = await ok(upload(client, json.dumps(snapshot).encode()))
    assert (backups / restored["rollback_file"]).is_file()
    assert await store.get_today_record("1") == signed.record


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", [False, True])
async def test_cancelled_import_finishes_under_lock_before_next_checkin(
    plugin, store, tmp_path, monkeypatch, invalid
):
    folder = tmp_path / "checkin_backups"
    folder.mkdir()
    for i in range(MAX_CHECKIN_BACKUP_FILES):
        (folder / f"backup-{i}.json").write_bytes(b"original")
    old = set(folder.iterdir())
    snapshot = {} if invalid else await store.export_snapshot()
    await store.add_coins(user_id="old", amount=42)
    entered, resume = threading.Event(), threading.Event()
    restore = store._import_snapshot_sync

    def blocked(snapshot):
        entered.set()
        assert resume.wait(5)
        return restore(snapshot)

    monkeypatch.setattr(store, "_import_snapshot_sync", blocked)
    task = asyncio.create_task(plugin.plugin_web_api._import_checkin_snapshot(snapshot))
    try:
        assert await asyncio.to_thread(entered.wait, 3)
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        checkin = asyncio.create_task(
            store.checkin(user_id="next", username="next", bot_name="neko")
        )
        await asyncio.sleep(0)
        assert store._lock.locked() and not task.done() and not checkin.done()
    finally:
        resume.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not (await checkin).duplicate
    assert (await store.find_profile("next")).total_days == 1
    if invalid:
        assert set(folder.iterdir()) == old
        assert (await store.find_profile("old")).coins == 42
    else:
        assert await store.find_profile("old") is None
        assert len(list(folder.iterdir())) == MAX_CHECKIN_BACKUP_FILES
        (rollback,) = set(folder.iterdir()) - old
        assert json.loads(rollback.read_text(encoding="utf-8"))["users"][0]["coins"] == 42


@pytest.mark.asyncio
@pytest.mark.parametrize("version", [6, 7])
async def test_import_restores_only_checkin_and_writes_rollback(client, plugin, store, tmp_path, version):
    source = CheckinStore(tmp_path / "source")
    await source.checkin(user_id="new", username="source", bot_name="neko")
    snapshot = await source.export_snapshot()
    assert snapshot["schema_version"] == 7
    # 旧备份可能已被历史消费改写，恢复时保留原值，不能从当前余额推算。
    snapshot["records"][0]["total_coins_after"] = 7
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
    write, restore = plugin.services.checkin_commands.write_snapshot_file, store._import_snapshot_sync
    stages = []

    def save_backup(*args, **kwargs):
        stages.append(("backup", store._lock.locked()))
        return write(*args, **kwargs)

    def overwrite(snapshot):
        stages.append(("import", store._lock.locked()))
        return restore(snapshot)

    plugin.services.checkin_commands.write_snapshot_file = save_backup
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
    assert exported["records"][0]["total_coins_after"] == 7
    assert plugin.config["content_dedupe"][IDS_KEY] == []
    assert not await plugin.safety_service.legacy_archives()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "invalid",
    ["json", "oversize", "version", "duplicate", "missing", "multiple", "extension", "export_version", "export_plugin"],
)
async def test_rejected_import_never_evicts_existing_backups(client, store, tmp_path, invalid):
    folder = tmp_path / "checkin_backups"
    folder.mkdir()
    for i in range(MAX_CHECKIN_BACKUP_FILES):
        (folder / f"backup-{i}.json").write_bytes(b"original")
    before = set(folder.iterdir())
    await store.checkin(user_id="kept", username="Alice", bot_name="neko")
    snapshot = await store.export_snapshot()
    if invalid == "missing":
        response = await client.post("/checkin-import")
    elif invalid == "multiple":
        f1 = FileStorage(stream=BytesIO(b"{}"), filename="a.json", name="file", content_type="application/json")
        f2 = FileStorage(stream=BytesIO(b"{}"), filename="b.json", name="file", content_type="application/json")
        response = await client.post("/checkin-import", files={"file1": f1, "file2": f2})
    elif invalid == "extension":
        f = FileStorage(stream=BytesIO(b"{}"), filename="backup.txt", name="file", content_type="text/plain")
        response = await client.post("/checkin-import", files={"file": f})
    else:
        body = json.dumps(snapshot).encode()
        if invalid == "json":
            body = b"{"
        elif invalid == "oversize":
            assert MAX_CHECKIN_BACKUP_BYTES == 5 * 1024 * 1024
            body = body.ljust(MAX_CHECKIN_BACKUP_BYTES + 1)
        elif invalid == "version":
            body = json.dumps({**snapshot, "schema_version": 5}).encode()
        elif invalid == "duplicate":
            body = json.dumps({**snapshot, "records": snapshot["records"] * 2}).encode()
        elif invalid == "export_version":
            body = json.dumps(
                {"kind": "plugin_data_export", "schema_version": 2, "plugin_name": PLUGIN_NAME, "checkin": snapshot}
            ).encode()
        else:
            body = json.dumps(
                {"kind": "plugin_data_export", "schema_version": 1, "plugin_name": "other_plugin", "checkin": snapshot}
            ).encode()
        response = await upload(client, body)
    assert response.status_code == 400 and not (await response.get_json())["success"]
    assert set(folder.iterdir()) == before and all(p.read_bytes() == b"original" for p in before)
    assert (await store.export_snapshot())["records"] == snapshot["records"]


@pytest.mark.asyncio
async def test_import_transaction_rolls_back_on_insert_failure(client, store, tmp_path):
    folder = tmp_path / "checkin_backups"
    folder.mkdir()
    existing = folder / "existing-backup.json"
    existing.write_bytes(b"keep-me")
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
    assert existing.read_bytes() == b"keep-me"
    assert len(list(folder.glob("checkin-import-backup*.json"))) == 1


@pytest.mark.asyncio
async def test_cache_stats_and_clear_safe_scope(client, plugin, tmp_path):
    card = plugin.checkin_cache.root / "2026-07-20" / ("a" * 64 + ".jpg")
    card.parent.mkdir()
    card.write_bytes(b"card")
    background = card.with_suffix(".bg")
    background.write_bytes(b"background")
    temp = tmp_path / "temp"
    temp.mkdir()
    old, active, other = [temp / name for name in ("get_px_old.jpg", "get_px_active.jpg", "other.jpg")]
    for path in (old, active, other):
        path.write_bytes(b"image")
    os.utime(old, (1, 1))
    stats = await ok(client.get("/cache-storage"))
    assert stats["card_cache_bytes"] == 14 and stats["temp_download_bytes"] == 10
    assert stats["card_cache_count"] == 2 and stats["total_count"] == 4
    clear = await ok(client.post("/cache-storage/clear"))
    assert clear["deleted_files"] == 3 and clear["skipped_active"] == 1
    assert clear["freed_bytes"] == 19
    assert not old.exists() and not card.exists() and not background.exists()
    assert active.exists() and other.exists()
    assert (await ok(client.get("/cache-storage")))["total_count"] == 1


def test_unregister_only_owned_routes(plugin):
    context = plugin.context
    foreign = ("/foreign", object(), ["GET"], "other")
    routes = context.registered_web_apis = [foreign]
    context.register_web_api = lambda *route: routes.append(route)
    other_api = PluginWebApi(
        plugin,
        plugin_name=PLUGIN_NAME,
        log_prefix="[GetPx]",
        internal_error_message=plugin.plugin_web_api.internal_error_message,
    )
    plugin.plugin_web_api.register()
    other_api.register()
    assert len(routes) == 1 + 22 + 22
    other_snapshot = list(routes[23:])
    plugin.plugin_web_api.unregister()
    assert context.registered_web_apis == [foreign, *other_snapshot]
    other_api.unregister()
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
