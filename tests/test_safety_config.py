"""有效规则、宿主配置保存与 3.8 起保留的迁移入口。"""

from contextlib import closing
from copy import deepcopy
import json
import sqlite3
from unittest.mock import AsyncMock, Mock

import pytest
from astrbot.api import AstrBotConfig

from astrbot_plugin_get_px.checkin import CheckinStore, UnversionedCheckinDatabaseError
from astrbot_plugin_get_px.checkin.schema import CHECKIN_DB_SCHEMA_VERSION
from astrbot_plugin_get_px.group_safety import (
    CONFIG_KEY,
    IDS_KEY,
    LEGACY_KEYS,
    MODE_KEY,
    TERMS_KEY,
    VERSION_KEY,
    SessionSafetyService,
)
from astrbot_plugin_get_px.pixiv.safety import filter_blacklisted_illusts
from astrbot_plugin_get_px.pixiv.safety import ContentSafetyPolicy, matched_illustration_term
from astrbot_plugin_get_px.plugin_api.settings import (
    load_schema,
    migrate_checkin_sections,
    save_settings,
    settings_snapshot,
)


def native(path, initial=None):
    if initial is not None:
        path.write_text(json.dumps(initial), encoding="utf-8")
    return AstrBotConfig(config_path=str(path), schema=deepcopy(load_schema()))


@pytest.mark.asyncio
async def test_policy_combines_global_and_local_rules_by_full_umo(plugin, event_factory):
    service = plugin.safety_service
    event = event_factory()
    origin = event.unified_msg_origin
    await service.update_global({TERMS_KEY: ["Alpha"], IDS_KEY: ["008"], MODE_KEY: "严格"})
    group = await service.save_group(
        {
            "name": "插画",
            "sessions": [origin, "bot:FriendMessage:1"],
            "custom_terms": ["Beta"],
            "checkin_enabled": False,
        }
    )
    policy = await service.resolve(origin)
    assert policy.general_only_enabled and policy.match_mode == "严格"
    assert set(policy.custom_terms) == {"Alpha", "Beta"}
    assert policy.blacklisted_illust_ids == ("8",)
    assert await service.resolve("bot:FriendMessage:1") == policy
    assert not (await plugin._is_checkin_enabled_for_event(event))[0]
    other = event_factory(bot="other")
    assert (await plugin._is_checkin_enabled_for_event(other))[0]
    with pytest.raises(ValueError, match="一个会话"):
        await service.save_group({"name": "另一组", "sessions": [origin]})
    group.pop("__template_key", None)
    await service.save_group({**group, "allow_r18": True, "checkin_enabled": True})
    assert not (await service.resolve(origin)).general_only_enabled
    assert (await service.resolve(other.unified_msg_origin)).general_only_enabled
    assert (await plugin._is_checkin_enabled_for_event(event))[0]
    plugin.config["checkin_basic"]["checkin_enabled"] = False
    assert not (await plugin._is_checkin_enabled_for_event(event))[0]
    await service.remove_group(group["group_id"])
    assert (await service.resolve(origin)).custom_terms == ("Alpha",)
    assert policy.general_only_enabled and "Beta" in policy.custom_terms


@pytest.mark.parametrize("mode,expected", [("宽松", False), ("严格", True)])
def test_exact_normalized_tags_and_strict_title_match(mode, expected):
    policy = ContentSafetyPolicy(match_mode=mode, custom_terms=("猫耳", "blue archive"))
    assert matched_illustration_term({"tags": [{"name": "ＢLUE ARCHIVE"}]}, policy)
    assert matched_illustration_term({"tags": [{"translated_name": "猫耳"}]}, policy)
    assert not matched_illustration_term({"tags": [{"name": "猫耳少女"}], "caption": "猫耳"}, policy)
    assert bool(matched_illustration_term({"title": "猫耳少女"}, policy)) is expected


@pytest.mark.asyncio
@pytest.mark.parametrize("general,ids", [(True, ["1"]), (False, ["1", "2"])])
async def test_rating_tag_and_blacklist_filter_all_pages(plugin, illust_factory, general, ids):
    policy = ContentSafetyPolicy(
        general_only_enabled=general, custom_terms=("blocked",), blacklisted_illust_ids=("8",)
    )
    works = [
        illust_factory(),
        illust_factory(2, x_restrict=1),
        illust_factory(3, tags=[{"name": "blocked"}]),
        illust_factory("8:0", pid="8"),
        illust_factory("8:1"),
    ]
    safe = filter_blacklisted_illusts(works, policy)
    assert [item["id"] for item in safe] == ids


@pytest.mark.asyncio
async def test_policy_resolution_fails_closed(plugin, event_factory):
    plugin.safety_service.resolve = AsyncMock(side_effect=OSError("unavailable"))
    with pytest.raises(RuntimeError, match="内容安全服务暂不可用"):
        await plugin.safety_policy(event_factory())


@pytest.mark.asyncio
async def test_failed_global_save_keeps_live_list_references(plugin, fake_config):
    group = fake_config["content_dedupe"]
    refs = {key: group[key] for key in (TERMS_KEY, IDS_KEY, CONFIG_KEY)}
    fake_config.save_config.side_effect = OSError()
    with pytest.raises(OSError):
        await plugin.safety_service.update_global({TERMS_KEY: ["new"], IDS_KEY: ["1"]})
    assert fake_config["content_dedupe"] is group
    assert all(group[key] is original and not original for key, original in refs.items())


def test_schema_conditions_and_delegation(plugin):
    schema = load_schema()
    assert set(schema) == {"pixiv_source", "runtime", "content_dedupe", "checkin_basic", "checkin_shop"}
    assert schema["checkin_basic"]["items"]["checkin_enabled"]["default"] is False
    groups = {group["key"]: group for group in settings_snapshot(plugin)["groups"]}
    fields = {f["key"]: f for group in groups.values() for f in group["fields"]}
    enabled = {"checkin_enabled": True}
    assert groups["checkin_shop"]["condition"] == fields["p_coin_cost"]["condition"] == enabled
    assert fields["checkin_ai_greeting_prompt"]["condition"] == {**enabled, "checkin_greeting_mode": "ai"}
    assert fields["checkin_background_tag"]["condition"] == {
        **enabled,
        "checkin_background_mode": "pixiv_daily",
    }
    assert not set(LEGACY_KEYS).intersection(fields)
    assert "checkin_affection_bonus_enabled" not in fields


@pytest.mark.parametrize(
    "group,patch",
    [
        ("pixiv_source", {"p_coin_cost": 22}),
        ("pixiv_source", {"p_coin_cost": -5}),
        ("pixiv_source", {"auto_downgrade_original_mb": 10.25}),
        ("content_dedupe", {TERMS_KEY: ["x"]}),
        ("checkin_basic", {"checkin_coin_min": 101}),
        ("checkin_basic", {"checkin_affection_bonus_enabled": False}),
    ],
)
def test_invalid_patch_rejects_whole_edit(plugin, group, patch):
    plugin.config["checkin_basic"]["checkin_coin_max"] = 100
    before = deepcopy(plugin.config)
    with pytest.raises(ValueError):
        save_settings(plugin, {"runtime": {"rate_limit_seconds": 5}, group: patch})
    assert plugin.config == before
    plugin.config.save_config.assert_not_called()


def test_partial_edit_preserves_unrelated_legacy_values(plugin):
    source = plugin.config["pixiv_source"]
    source["p_coin_cost"] = 22
    patch = {"pixiv_source": {"auto_downgrade_original_mb": 10.5}}
    assert save_settings(plugin, patch) == patch
    assert source["p_coin_cost"] == 22 and source["auto_downgrade_original_mb"] == 10.5
    plugin.config.save_config.assert_called_once()


def test_legacy_truncation_restores_bytes_token_and_nested_references(plugin, tmp_path, monkeypatch):
    path = tmp_path / "plugin.json"
    config = plugin.config = native(path, {})
    config["pixiv_refresh_token"] = "root"
    config["pixiv_source"]["pixiv_refresh_token"] = "group"
    config.save_config()
    before = path.read_bytes()
    basic = config["checkin_basic"]
    categories = basic["greeting"]["checkin_hitokoto_categories"]
    original = list(categories)

    def truncate(self):
        path.write_bytes(b"{")
        raise OSError("partial write")

    monkeypatch.setattr(AstrBotConfig, "_prepare_config_snapshot", None, raising=False)
    monkeypatch.setattr(AstrBotConfig, "save_config", truncate)
    with pytest.raises(OSError, match="partial write"):
        save_settings(
            plugin,
            {
                "checkin_basic": {"checkin_hitokoto_categories": []},
                "pixiv_source": {"pixiv_refresh_token": ""},
            },
        )
    assert config["checkin_basic"] is basic
    assert basic["greeting"]["checkin_hitokoto_categories"] is categories
    assert categories == original and path.read_bytes() == before
    assert config["pixiv_refresh_token"] == "root"
    assert config["pixiv_source"]["pixiv_refresh_token"] == "group"
    assert not list(tmp_path.glob("*.bak"))


@pytest.mark.parametrize("nested", [True, False])
@pytest.mark.parametrize("enabled,rate,expected", [(False, 12, 0), (True, 0, 0), (True, 12, 12)])
def test_retired_affection_toggle_is_consumed_once(plugin, tmp_path, nested, enabled, rate, expected):
    path = tmp_path / "config.json"
    key = "checkin_affection_bonus_step_percent"
    legacy = {"checkin_affection_bonus_enabled": enabled, key: rate}
    basic = {"affection": legacy} if nested else legacy
    plugin.config = native(path, {"checkin_basic": basic})
    migrate_checkin_sections(plugin.config)
    assert plugin._checkin_reward_settings().affection_bonus_step_percent == expected
    save_settings(plugin, {"checkin_basic": {key: 8}})
    plugin.config = native(path)
    migrate_checkin_sections(plugin.config)
    assert plugin._cfg_get(key) == 8


@pytest.mark.parametrize("fail", [True, False])
def test_retired_transport_cleanup_and_forward_switch(plugin, fail):
    key = "onebot_image_transport"
    source = plugin.config["pixiv_source"]
    source.pop("forward_threshold")
    source.update(onebot_image_transport="base64", send_as_forward=True)
    plugin.config[key] = "astrbot"
    if fail:
        plugin.config.save_config.side_effect = OSError()
    plugin._cleanup_retired_transport_config()
    assert (key in source) is fail and (key in plugin.config) is fail
    assert plugin._forward_threshold() == 0
    source["send_as_forward"] = False
    assert plugin._forward_threshold() > 0


@pytest.mark.asyncio
async def test_v380_grouped_config_and_flat_checkin_fields_round_trip(
    tmp_path, plugin_factory, store, image_index, monkeypatch
):
    path = tmp_path / "plugin.json"
    policies = {
        LEGACY_KEYS[0]: [{"group_id": "100", "general_only_enabled": False}],
        LEGACY_KEYS[1]: [{"user_id": "200", "custom_terms": ["private"]}],
    }
    legacy = {
        "checkin_avatar_enabled": False,
        "checkin_hitokoto_categories": ["动画"],
        "checkin_affection_bonus_step_percent": 12,
        "checkin_streak_step_days": 3,
        "checkin_streak_coin_bonus": 0,
        "checkin_background_tag": "night",
    }
    config = native(
        path,
        {
            "pixiv_source": {"p_coin_cost": 35},
            "runtime": {"rate_limit_seconds": 5},
            "checkin_shop": {"checkin_theme_cost": 1000},
            "content_dedupe": {**deepcopy(policies), "dedupe_days": 7},
            "checkin_basic": {**legacy, "streak": {"checkin_streak_step_days": 4}},
        },
    )
    basic = config["checkin_basic"]
    before = deepcopy(basic)
    with monkeypatch.context() as m:
        m.setattr(AstrBotConfig, "save_config", Mock(side_effect=OSError()))
        with pytest.raises(OSError):
            migrate_checkin_sections(config)
    assert config["checkin_basic"] is basic and basic == before
    migrate_checkin_sections(config)
    plugin = plugin_factory(config=config)
    assert plugin._cfg_int("p_coin_cost", 20, 0, 200) == 35
    assert "dedupe_days" not in config["content_dedupe"]
    await plugin.safety_service.initialize(store, image_index, tmp_path)
    archives = await plugin.safety_service.legacy_archives()
    assert all(archives[0]["legacy"]["config"][k] == v for k, v in policies.items())
    assert (await plugin.safety_service.resolve("bot:GroupMessage:100")).general_only_enabled
    save_settings(plugin, {"checkin_basic": {"checkin_coin_min": 60}})
    plugin.config = native(path)
    with monkeypatch.context() as m:
        m.setattr(AstrBotConfig, "save_config", Mock(side_effect=AssertionError("重复迁移")))
        migrate_checkin_sections(plugin.config)
    for key, val in {**legacy, "checkin_streak_step_days": 4, "checkin_coin_min": 60}.items():
        assert plugin._cfg_get(key) == val
    assert all(plugin.config["content_dedupe"][key] == [] for key in policies)


@pytest.mark.asyncio
async def test_archive_verified_before_reset_and_deleted_rules_do_not_return(
    plugin, store, image_index, tmp_path
):
    cfg = plugin.config["content_dedupe"]
    cfg.update({VERSION_KEY: 0, LEGACY_KEYS[0]: [{"group_id": "old"}]})
    before = deepcopy(cfg)
    conn = image_index._get_conn()
    conn.execute(
        "CREATE TABLE content_safety_terms(term TEXT, normalized_term TEXT, added_by TEXT, added_at TEXT)"
    )
    conn.execute("INSERT INTO content_safety_terms VALUES ('old','old','user','now')")
    conn.commit()
    await image_index.add_blacklist_illust(illust_id="10")
    service = plugin.safety_service
    plugin.config.save_config.side_effect = OSError()
    with pytest.raises(OSError):
        await service.initialize(store, image_index, tmp_path)
    assert cfg == before
    backup = next((tmp_path / "safety_legacy_backups").glob("legacy-*.json"))
    original = backup.read_bytes()
    backup.write_bytes(b"{}")
    plugin.config.save_config.side_effect = None
    with pytest.raises(RuntimeError, match="备份校验失败"):
        await service.initialize(store, image_index, tmp_path)
    assert cfg == before
    backup.write_bytes(original)
    await service.initialize(store, image_index, tmp_path)
    assert cfg[VERSION_KEY] == 1 and cfg[TERMS_KEY] == ["old"] and cfg[IDS_KEY] == ["10"]
    await service.update_global({TERMS_KEY: [], IDS_KEY: []})
    await SessionSafetyService(plugin.config).initialize(store, image_index, tmp_path)
    assert not cfg[TERMS_KEY] and not cfg[IDS_KEY]


@pytest.mark.asyncio
@pytest.mark.parametrize("fail", [False, True])
async def test_schema3_converges_only_after_archive_and_config_save(
    tmp_path, store, plugin, monkeypatch, fail
):
    await store.add_coins(user_id="u", amount=123)
    with closing(store._connect()) as conn, conn:
        conn.execute(
            "CREATE TABLE group_content_safety(group_id TEXT PRIMARY KEY, general_only_enabled INTEGER, builtin_terms_enabled INTEGER, updated_by TEXT, updated_at TEXT)"
        )
        conn.execute("INSERT INTO group_content_safety VALUES('group-a',0,1,'admin','now')")
        conn.execute("PRAGMA user_version=3")
    plugin.config["content_dedupe"][VERSION_KEY] = 0
    monkeypatch.setattr("astrbot_plugin_get_px.main.StarTools.get_data_dir", lambda name: tmp_path)
    plugin._init_client = Mock()
    plugin.client.close = AsyncMock()
    plugin.image_index.close()
    plugin.downloader.close = AsyncMock()
    plugin.context.registered_web_apis = []
    plugin.downloader.resume_cleanup = AsyncMock()
    plugin._refresh_holiday_calendar = AsyncMock()
    try:
        if fail:
            plugin.config.save_config.side_effect = OSError("save")
            with pytest.raises(OSError, match="save"):
                await plugin.initialize()
            assert plugin.image_index is None and plugin.checkin_store is None
        else:
            await plugin.initialize()
            await plugin._holiday_refresh_task
    finally:
        await plugin.terminate()
    with closing(store._connect()) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == (3 if fail else CHECKIN_DB_SCHEMA_VERSION)
        assert conn.execute("SELECT group_id FROM group_content_safety").fetchone()[0] == "group-a"
    assert (await store.find_profile("u")).coins == 123
    backups = list((tmp_path / "checkin_migration_backups").glob("checkin-v3-*.sqlite3"))
    assert len(backups) == int(not fail)
    if not fail:
        (archive,) = await plugin.safety_service.legacy_archives()
        assert archive["legacy"]["database_policies"][0]["group_id"] == "group-a"
        with closing(sqlite3.connect(backups[0])) as db:
            assert db.execute("PRAGMA user_version").fetchone()[0] == 3


@pytest.mark.parametrize("version,error", [(0, UnversionedCheckinDatabaseError), (99, RuntimeError)])
def test_unknown_database_rejected_without_data_loss(tmp_path, version, error):
    path = tmp_path / "checkin.sqlite3"
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("CREATE TABLE original(value TEXT)")
        conn.execute(f"PRAGMA user_version={version}")
    with pytest.raises(error):
        CheckinStore(tmp_path)
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == version
        assert conn.execute("SELECT * FROM original").fetchall() == []


def test_v1_upgrade_backs_up_once_and_current_schema_reopens(store, tmp_path):
    with closing(store._connect()) as db, db:
        db.execute("PRAGMA user_version=1")
    for _ in range(2):
        reopened = CheckinStore(tmp_path)
        with closing(reopened._connect()) as db:
            assert db.execute("PRAGMA user_version").fetchone()[0] == CHECKIN_DB_SCHEMA_VERSION
        assert len(list((tmp_path / "checkin_migration_backups").glob("*.sqlite3"))) == 1
