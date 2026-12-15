"""3.8.0 已迁移配置经过真实 AstrBot 加载后保留分组值与策略。"""

from copy import deepcopy
import importlib
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from astrbot.api import AstrBotConfig

from plugin_api.settings import migrate_checkin_sections, save_settings, settings_snapshot
from group_safety import LEGACY_KEYS, VERSION_KEY, SessionSafetyService


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT.parent))
try:
    GetPxPlugin = importlib.import_module(f"{ROOT.name}.main").GetPxPlugin
finally:
    sys.path.remove(str(ROOT.parent))

SCHEMA = json.loads((ROOT / "_conf_schema.json").read_text(encoding="utf-8"))
FIXTURE = ROOT / "tests/fixtures/config_v3_8_0_grouped.json"
RETIRED = {
    "dedupe_days",
    "dedupe_ttl_hours",
    "dedupe_days_migrated",
    "_grouped_config_migrated",
    "lolicon_api_url",
    "auto_trigger_enabled",
    "webui_font_source",
}


def test_schema_contains_only_formal_groups_and_required_policy_marker():
    assert tuple(SCHEMA) == GetPxPlugin._CONFIG_GROUP_KEYS
    for group in SCHEMA.values():
        assert group["type"] == "object"
        assert not RETIRED.intersection(group["items"])
    assert LEGACY_KEYS[2] in SCHEMA["content_dedupe"]["items"]


@pytest.mark.asyncio
async def test_v3_8_0_grouped_config_survives_framework_load_save_and_reload(tmp_path):
    path = tmp_path / "plugin.json"
    path.write_bytes(FIXTURE.read_bytes())
    old = json.loads(FIXTURE.read_text(encoding="utf-8"))
    config = AstrBotConfig(config_path=str(path), schema=deepcopy(SCHEMA))

    def default(field):
        if field["type"] == "object":
            return {k: default(v) for k, v in field["items"].items()}
        return field["default"]

    expected = {
        group: {key: old[group].get(key, default(field)) for key, field in spec["items"].items()}
        for group, spec in SCHEMA.items()
    }
    assert dict(config) == expected
    assert json.loads(path.read_text(encoding="utf-8-sig")) == expected

    plugin = object.__new__(GetPxPlugin)
    plugin.config = config
    plugin._cleanup_retired_transport_config()
    migrate_checkin_sections(config)
    for name, group in expected.items():
        for key, value in group.items():
            if SCHEMA[name]["items"][key]["type"] != "object":
                assert plugin._cfg_get(key) == value
    assert "dedupe_days" not in config["content_dedupe"]
    assert "webui_font_source" not in config["runtime"]
    assert plugin._cfg_int("p_coin_cost", 20, 0, 200) == 35
    assert plugin._cfg_bool("checkin_enabled", True) is False

    legacy = SimpleNamespace(list_group_content_safety_records=AsyncMock(return_value=[]))
    index = SimpleNamespace(list_safety_terms=AsyncMock(return_value=[]), list_blacklist_illusts=AsyncMock(return_value=[]))
    service = SessionSafetyService(config)
    await service.initialize(legacy, index, tmp_path)
    archive = (await service.legacy_archives())[0]
    assert archive["legacy"]["config"][LEGACY_KEYS[0]] == old["content_dedupe"][LEGACY_KEYS[0]]
    assert config["content_dedupe"][LEGACY_KEYS[0]] == []
    assert config["content_dedupe"][VERSION_KEY] == 1
    config["pixiv_source"]["preferred_image_source"] = "Pixiv"
    config.save_config()
    reloaded = AstrBotConfig(config_path=str(path), schema=deepcopy(SCHEMA))
    assert reloaded["pixiv_source"]["preferred_image_source"] == "Pixiv"
    assert reloaded["checkin_basic"]["greeting"]["checkin_hitokoto_categories"] == ["动画"]
    assert reloaded["checkin_basic"]["card"]["checkin_avatar_enabled"] is False
    assert reloaded["content_dedupe"][LEGACY_KEYS[0]] == []
    from group_safety import CONFIG_KEY
    reloaded["content_dedupe"][CONFIG_KEY] = [{"__template_key": "safety_group", "name": "新分组", "sessions": ["qq:GroupMessage:10001"], "allow_r18": True, "custom_terms": ["人工词"]}]
    reloaded.save_config()
    live = AstrBotConfig(config_path=str(path), schema=deepcopy(SCHEMA))
    live_service = SessionSafetyService(live)
    await live_service.initialize(legacy, index, tmp_path)
    group_id = live["content_dedupe"][CONFIG_KEY][0]["group_id"]
    assert not (await live_service.resolve("qq:GroupMessage:10001")).general_only_enabled
    final = AstrBotConfig(config_path=str(path), schema=deepcopy(SCHEMA))
    assert final["content_dedupe"][CONFIG_KEY][0]["group_id"] == group_id


@pytest.mark.asyncio
async def test_empty_grouped_lists_do_not_resurrect_stale_policies(tmp_path):
    old = json.loads(FIXTURE.read_text(encoding="utf-8"))
    for key in (LEGACY_KEYS[0], LEGACY_KEYS[1]):
        old[key] = old["content_dedupe"][key]
        old["content_dedupe"][key] = []
    path = tmp_path / "plugin.json"
    path.write_text(json.dumps(old), encoding="utf-8")
    config = AstrBotConfig(config_path=str(path), schema=deepcopy(SCHEMA))
    legacy = SimpleNamespace(list_group_content_safety_records=AsyncMock(return_value=[]))
    service = SessionSafetyService(config)
    index = SimpleNamespace(list_safety_terms=AsyncMock(return_value=[]), list_blacklist_illusts=AsyncMock(return_value=[]))
    await service.initialize(legacy, index, tmp_path)
    assert config["content_dedupe"][LEGACY_KEYS[0]] == []
    assert config["content_dedupe"][LEGACY_KEYS[1]] == []
    assert LEGACY_KEYS[0] not in config and LEGACY_KEYS[1] not in config


def test_new_install_has_grouped_defaults_without_retired_keys(tmp_path):
    config = AstrBotConfig(
        config_path=str(tmp_path / "new.json"), schema=deepcopy(SCHEMA)
    )
    assert tuple(config) == GetPxPlugin._CONFIG_GROUP_KEYS
    assert "dedupe_days" not in config["content_dedupe"]
    assert config["content_dedupe"][LEGACY_KEYS[0]] == []
    assert config["content_dedupe"][LEGACY_KEYS[1]] == []
    assert config["runtime"]["request_timeout"] == 30.0
    assert config["pixiv_source"]["preferred_image_source"] == "Lolicon"
    assert SCHEMA["pixiv_source"]["items"]["preferred_image_source"]["options"] == ["Lolicon", "Pixiv"]


def test_init_client_ignores_retired_url_and_reuses_pixiv_client(monkeypatch):
    plugin = object.__new__(GetPxPlugin)
    plugin.config = {"pixiv_source": {
        "lolicon_api_url": "https://example.invalid/setu/v2",
        "pixiv_refresh_token": "fixture-token",
    }}
    pixiv = SimpleNamespace()
    factory = Mock(return_value=pixiv)
    monkeypatch.setattr(sys.modules[GetPxPlugin.__module__], "PixivClient", factory)
    plugin._init_client()
    lolicon = plugin.lolicon_client
    plugin._init_client()
    assert plugin.lolicon_client is lolicon and lolicon.available
    assert plugin.client is pixiv
    factory.assert_called_once_with(
        refresh_token="fixture-token", request_timeout=30.0, proxy_url=""
    )

def test_checkin_section_schema_and_conditions():
    items = SCHEMA["checkin_basic"]["items"]
    groups = {k: v for k, v in items.items() if v["type"] == "object"}
    assert set(groups) == {"affection", "streak", "card", "greeting"}
    assert {k for k, v in items.items() if not v.get("invisible") and k not in groups} == {
        "checkin_enabled", "checkin_bot_name", "checkin_coin_min", "checkin_coin_max"
    }
    for group in groups.values():
        assert group["collapsed"] is True
        for key, spec in group["items"].items():
            assert items[key]["invisible"] is True
            assert spec["type"] == items[key]["type"]
            assert spec["default"] == items[key]["default"]
            for parent, value in spec.get("condition", {}).items():
                control = group["items"][parent]
                assert value in control.get("options", [True, False])


def test_reward_settings_upgrade_then_partial_edit_and_reload(tmp_path, monkeypatch):
    path = tmp_path / "plugin.json"
    old = {
        "checkin_affection_bonus_step_percent": 12,
        "checkin_streak_step_days": 3,
        "checkin_streak_coin_bonus": 0,
        "checkin_streak_affection_bonus": 0.27,
        "checkin_streak_affection_bonus_max": 1.5,
        "checkin_hitokoto_categories": [],
    }
    path.write_text(json.dumps({"checkin_basic": old}), encoding="utf-8")
    plugin = object.__new__(GetPxPlugin)
    config = AstrBotConfig(config_path=str(path), schema=deepcopy(SCHEMA))
    plugin.config = config
    migrate_checkin_sections(config)
    assert all(plugin._cfg_get(k) == v for k, v in old.items())
    settings = plugin._checkin_reward_settings()
    assert settings.affection_bonus_step_percent == 12 and settings.streak_coin_bonus == 0
    patch = {"checkin_basic": {
        "checkin_streak_step_days": 7,
        "checkin_coin_min": 60,
    }}
    assert save_settings(plugin, patch) == patch
    plugin.config = AstrBotConfig(config_path=str(path), schema=deepcopy(SCHEMA))
    before = path.read_bytes()
    with monkeypatch.context() as m:
        m.setattr(AstrBotConfig, "save_config", Mock(side_effect=AssertionError("repeated migration")))
        migrate_checkin_sections(plugin.config)
    assert path.read_bytes() == before
    values = {
        field["key"]: field["value"]
        for group in settings_snapshot(plugin)["groups"] if group["key"] == "checkin_basic"
        for field in group["fields"]
    }
    for key, value in (old | patch["checkin_basic"]).items():
        assert plugin._cfg_get(key) == values[key] == value
    assert plugin._checkin_reward_settings().affection_bonus_step_percent == 12


def test_checkin_migration_failure_rolls_back_and_retries(tmp_path, monkeypatch):
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"checkin_basic": {
        "checkin_streak_step_days": 3,
        "checkin_streak_coin_bonus": 77,
        "streak": {"checkin_streak_coin_bonus": 22},
    }}), encoding="utf-8")
    config = AstrBotConfig(config_path=str(path), schema=deepcopy(SCHEMA))
    basic = config["checkin_basic"]
    original = deepcopy(basic)
    before = path.read_bytes()
    with monkeypatch.context() as m:
        m.setattr(AstrBotConfig, "save_config", Mock(side_effect=OSError("save failed")))
        with pytest.raises(OSError):
            migrate_checkin_sections(config)
    assert basic == original and config["checkin_basic"] is basic
    assert path.read_bytes() == before
    migrate_checkin_sections(config)
    assert basic["streak"]["checkin_streak_step_days"] == 3
    assert basic["streak"]["checkin_streak_coin_bonus"] == 22


@pytest.mark.parametrize("nested", [False, True], ids=["original", "grouped"])
@pytest.mark.parametrize(("enabled", "rate", "expected"), [
    (False, 12, 0), (False, 5, 0), (True, 0, 0), (True, 12, 12),
])
def test_retired_level_switch_migrates_only_once(tmp_path, nested, enabled, rate, expected):
    switch = "checkin_affection_bonus_enabled"
    percent = "checkin_affection_bonus_step_percent"
    old = {switch: enabled, percent: rate}
    basic = {"affection": old} if nested else old
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"checkin_basic": basic}), encoding="utf-8")
    plugin = object.__new__(GetPxPlugin)

    def reload_config():
        plugin.config = AstrBotConfig(config_path=str(path), schema=deepcopy(SCHEMA))
        migrate_checkin_sections(plugin.config)
        return plugin._checkin_reward_settings().affection_bonus_step_percent

    assert reload_config() == expected
    assert reload_config() == expected
    specs = SCHEMA["checkin_basic"]["items"]["affection"]["items"]
    assert [key for key, spec in specs.items() if not spec.get("invisible")] == [percent]
    assert "condition" not in specs[percent]
    fields = {
        field["key"]: field for group in settings_snapshot(plugin)["groups"]
        for field in group["fields"]
    }
    assert switch not in fields
    assert fields[percent]["value"] == expected
    with pytest.raises(ValueError):
        save_settings(plugin, {"checkin_basic": {switch: False}})
    for new_rate in (8, 0, 5):
        save_settings(plugin, {"checkin_basic": {percent: new_rate}})
        assert reload_config() == new_rate
