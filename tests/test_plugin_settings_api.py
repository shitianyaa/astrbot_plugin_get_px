from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from astrbot.api import AstrBotConfig
from quart import Quart

from plugin_api import settings as settings_module
from plugin_api.api import PluginWebApi
from plugin_api.settings import SAFETY_KEYS, save_settings, settings_snapshot


class Config(dict):
    saves = 0
    fail_save = False

    def save_config(self):
        self.saves += 1
        if self.fail_save:
            raise OSError("persist failed")


class JsonConfig(Config):
    def __init__(self, path: Path, **values):
        super().__init__(**values)
        self.path = path
        self.path.write_text(json.dumps(self, ensure_ascii=False), encoding="utf-8")

    def save_config(self):
        self.saves += 1
        if self.fail_save:
            raise OSError("persist failed")
        self.path.write_text(json.dumps(self, ensure_ascii=False), encoding="utf-8")


def plugin(config=None):
    result = SimpleNamespace(config=config if config is not None else Config())

    def cfg_get(key, default=None):
        for group in (
            "pixiv_source",
            "content_dedupe",
            "checkin_omnidraw",
            "checkin_basic",
            "checkin_shop",
            "runtime",
        ):
            values = result.config.get(group, {})
            if group == "checkin_basic" and isinstance(values, dict):
                for name in settings_module.CHECKIN_SECTIONS:
                    if key in values.get(name, {}):
                        return values[name][key]
            if isinstance(values, dict) and key in values:
                return values[key]
        return result.config.get(key, default)

    result._cfg_get = cfg_get
    return result


def test_settings_snapshot_hides_legacy_fields_and_returns_current_values():
    secret = "private-token-value"
    target = plugin(
        Config(pixiv_refresh_token=secret, runtime={"webui_font_source": "official"})
    )
    result = settings_snapshot(target)
    fields = {
        field["key"]: field for group in result["groups"] for field in group["fields"]
    }
    assert fields["pixiv_refresh_token"]["value"] == secret
    assert fields["pixiv_refresh_token"]["default"] == ""
    assert "checkin_avatar_enabled" in fields
    assert "group_content_safety_policies" not in fields
    assert "webui_font_source" not in fields
    for safety_key in (
        "global_safety_terms",
        "keyword_match_mode",
        "global_blacklisted_illust_ids",
    ):
        assert fields[safety_key]["delegated"] is True
        assert fields[safety_key]["view"] == "safety"
        assert "value" not in fields[safety_key]
    assert fields["safety_groups"]["delegated"] is True
    assert fields["safety_groups"]["view"] == "policies"
    assert "value" not in fields["safety_groups"]
    assert "dedupe_ttl_hours" not in fields
    assert "_grouped_config_migrated" not in fields


def test_every_visible_grouped_schema_item_is_edited_or_delegated():
    schema = json.loads(
        (Path(__file__).parents[1] / "_conf_schema.json").read_text(encoding="utf-8")
    )
    snapshot = settings_snapshot(plugin())
    actual_groups = {group["key"] for group in snapshot["groups"]}
    expected_groups = {
        key
        for key, group in schema.items()
        if group.get("type") == "object" and isinstance(group.get("items"), dict)
    }
    assert actual_groups == expected_groups
    fields = {
        (group["key"], field["key"]): field
        for group in snapshot["groups"]
        for field in group["fields"]
    }
    expected = {}
    for group_key in expected_groups:
        for key, spec in schema[group_key]["items"].items():
            if spec.get("invisible"):
                continue
            children = spec["items"] if spec["type"] == "object" else {key: spec}
            for child, definition in children.items():
                if not definition.get("invisible"):
                    expected[group_key, child] = definition
    assert fields.keys() == expected.keys()
    assert len(fields) == sum(len(group["fields"]) for group in snapshot["groups"])
    for path, spec in expected.items():
        delegated = spec["type"] == "template_list" or path[1] in SAFETY_KEYS
        assert bool(fields[path].get("delegated")) == delegated


@pytest.mark.parametrize(
    "patch",
    [
        {"unknown": {"checkin_enabled": False}},
        {"checkin_basic": {"unknown": False}},
        {"runtime": {"_grouped_config_migrated": True}},
        {"runtime": {"webui_font_source": "official"}},
        {"content_dedupe": {"group_content_safety_policies": []}},
        {"content_dedupe": {"global_safety_terms": []}},
        {"content_dedupe": {"keyword_match_mode": "loose"}},
        {"content_dedupe": {"global_blacklisted_illust_ids": []}},
        {"content_dedupe": {"safety_groups": []}},
        {"checkin_basic": {"checkin_avatar_enabled": "yes"}},
        {"content_dedupe": {"dedupe_days": 8}},
        {"pixiv_source": {"auto_trigger_enabled": True}},
        {"runtime": {"network_proxy_url": "http://user:password@proxy.invalid"}},
        {"runtime": {"network_proxy_mode": "invalid"}},
        {"checkin_basic": {"checkin_ai_greeting_timeout": float("nan")}},
        {"checkin_basic": {"checkin_greeting_mode": "invalid"}},
        {"checkin_basic": {"checkin_hitokoto_categories": ["invalid"]}},
        {"checkin_basic": {"checkin_enabled": 1}},
    ],
)
def test_invalid_patch_changes_nothing(patch):
    target = plugin(
        Config(checkin_basic={"checkin_enabled": True}, unrelated={"keep": 1})
    )
    before = deepcopy(target.config)
    with pytest.raises(ValueError):
        save_settings(target, patch)
    assert target.config == before
    assert target.config.saves == 0


def test_partial_update_preserves_legacy_values_and_calls_save_once():
    target = plugin(
        Config(
            checkin_enabled=False,
            pixiv_source={"lolicon_api_url": "https://old.example/api"},
            content_dedupe={"group_content_safety_policies": [{"group_id": "g1"}]},
            unrelated={"keep": True},
        )
    )
    safety_group = target.config["content_dedupe"]
    save_settings(
        target,
        {
            "checkin_basic": {"checkin_enabled": True},
            "pixiv_source": {"max_count": 8},
        },
    )
    assert target.config["checkin_basic"]["checkin_enabled"] is True
    assert target.config["pixiv_source"]["max_count"] == 8
    assert target.config["content_dedupe"] is safety_group
    assert target.config["checkin_enabled"] is False
    assert target.config["unrelated"] == {"keep": True}
    assert target.config.saves == 1


def test_failed_save_restores_nested_value_and_identity():
    categories = ["全部"]
    checkin = {"checkin_hitokoto_categories": categories, "checkin_enabled": True}
    target = plugin(Config(checkin_basic=checkin))
    target.config.fail_save = True
    with pytest.raises(OSError):
        save_settings(
            target,
            {
                "checkin_basic": {
                    "checkin_enabled": False,
                    "checkin_hitokoto_categories": [],
                }
            },
        )
    assert target.config["checkin_basic"] is checkin
    assert target.config["checkin_basic"]["checkin_hitokoto_categories"] is categories
    assert categories == ["全部"]
    assert target.config["checkin_basic"]["checkin_enabled"] is True


def test_failed_save_restores_original_nonmapping_group():
    target = plugin(Config(checkin_basic=None))
    target.config.fail_save = True
    with pytest.raises(OSError):
        save_settings(target, {"checkin_basic": {"checkin_enabled": False}})
    assert target.config["checkin_basic"] is None


@pytest.mark.asyncio
async def test_settings_api_reads_validates_and_updates_configuration(tmp_path):
    config = JsonConfig(tmp_path / "astrbot.json")
    target = plugin(config)
    target.checkin_store = None
    target.image_index = None
    api = PluginWebApi(
        target, plugin_name="x", log_prefix="[x]", internal_error_message="internal"
    )
    registered = []
    target.context = SimpleNamespace(
        registered_web_apis=registered,
        register_web_api=lambda route, handler, methods, _description: registered.append(
            (route, handler, tuple(methods), _description)
        )
    )
    api.register()
    app = Quart(__name__)
    for route, handler, methods, _description in registered:
        if route in {"/x/settings", "/x/settings/update"}:
            app.add_url_rule(route, view_func=handler, methods=methods)
    assert {route for route, _handler, _methods, _description in registered} >= {
        "/x/settings", "/x/settings/update"
    }
    assert next(methods for route, _handler, methods, _desc in registered if route == "/x/settings") == ("GET",)
    assert next(methods for route, _handler, methods, _desc in registered if route == "/x/settings/update") == ("POST",)
    client = app.test_client()

    snapshot = await client.get("/x/settings")
    assert (await snapshot.get_json())["success"] is True
    update = await client.post(
        "/x/settings/update",
        json={"groups": {"checkin_basic": {"checkin_enabled": False}}},
    )
    assert update.status_code == 200
    update_body = await update.get_json()
    assert update_body["reload_required"] is True
    assert update_body["values"] == {"checkin_basic": {"checkin_enabled": False}}
    assert target.config["checkin_basic"]["checkin_enabled"] is False
    assert target.config.saves == 1
    persisted = config.path.read_bytes()
    assert json.loads(persisted)["checkin_basic"]["checkin_enabled"] is False
    invalid = await client.post(
        "/x/settings/update",
        json={"groups": {"runtime": {"_grouped_config_migrated": True}}},
    )
    assert invalid.status_code == 400
    assert target.config.saves == 1
    assert config.path.read_bytes() == persisted

    config.fail_save = True
    failed = await client.post(
        "/x/settings/update",
        json={"groups": {"checkin_basic": {"checkin_enabled": True}}},
    )
    assert failed.status_code == 500
    assert target.config["checkin_basic"]["checkin_enabled"] is False
    assert config.path.read_bytes() == persisted
    assert target.config.saves == 2

    api.unregister()
    assert not any(route in {"/x/settings", "/x/settings/update"} for route, *_ in registered)


def test_explicit_group_token_edit_removes_legacy_root_and_restores_on_failure():
    root_token = "legacy-secret-value"
    grouped = {"pixiv_refresh_token": "group-secret-value"}
    target = plugin(Config(pixiv_refresh_token=root_token, pixiv_source=grouped))
    save_settings(target, {"pixiv_source": {"pixiv_refresh_token": ""}})
    assert "pixiv_refresh_token" not in target.config
    assert target.config["pixiv_source"] is grouped
    assert grouped["pixiv_refresh_token"] == ""
    assert target.config.saves == 1
    save_settings(target, {"pixiv_source": {"pixiv_refresh_token": "fresh-token"}})
    assert "pixiv_refresh_token" not in target.config
    assert grouped["pixiv_refresh_token"] == "fresh-token"
    assert target.config.saves == 2

    failed_group = {"pixiv_refresh_token": "group-secret-value"}
    failed = plugin(Config(pixiv_refresh_token=root_token, pixiv_source=failed_group))
    failed.config.fail_save = True
    with pytest.raises(OSError):
        save_settings(failed, {"pixiv_source": {"pixiv_refresh_token": "new"}})
    assert failed.config["pixiv_refresh_token"] == root_token
    assert failed.config["pixiv_source"] is failed_group
    assert failed_group["pixiv_refresh_token"] == "group-secret-value"

    untouched = plugin(Config(pixiv_refresh_token=root_token))
    save_settings(untouched, {"checkin_basic": {"checkin_enabled": False}})
    assert untouched.config["pixiv_refresh_token"] == root_token


def test_native_config_save_recovery_matches_sdk_capabilities(tmp_path, monkeypatch):
    from astrbot.core.config.astrbot_config import AstrBotConfig

    config_path = tmp_path / "cmd_config.json"
    initial_bytes = json.dumps(
        {
            "pixiv_refresh_token": "legacy-secret",
            "pixiv_source": {"pixiv_refresh_token": "group-secret", "max_count": 5},
        },
        ensure_ascii=False,
    ).encode("utf-8")
    config_path.write_bytes(initial_bytes)
    native = AstrBotConfig(
        config_path=str(config_path),
        default_config={
            "pixiv_refresh_token": "",
            "pixiv_source": {"pixiv_refresh_token": "", "max_count": 5},
        },
    )
    initial_bytes = config_path.read_bytes()
    target = plugin(native)
    atomic = callable(getattr(native, "_prepare_config_snapshot", None)) and callable(
        getattr(native, "_write_config_snapshot", None)
    )

    if atomic:
        before = set(tmp_path.iterdir())
        original_save = AstrBotConfig.save_config
        calls = []

        def counted_save(self, *args, **kwargs):
            calls.append(1)
            return original_save(self, *args, **kwargs)

        monkeypatch.setattr(AstrBotConfig, "save_config", counted_save)
        old_revision = getattr(native, "_save_revision", None)
        save_settings(target, {"pixiv_source": {"pixiv_refresh_token": ""}})
        assert len(calls) == 1
        assert native["pixiv_source"]["pixiv_refresh_token"] == ""
        assert "pixiv_refresh_token" not in native
        if old_revision is not None:
            assert native._save_revision >= old_revision
        assert not [p for p in tmp_path.iterdir() if "rollback-" in p.name]
        assert set(tmp_path.iterdir()) == before
    else:
        grouped = native["pixiv_source"]

        def truncate_then_fail(_self):
            config_path.write_bytes(b'{"partial":')
            raise OSError("simulated legacy write failure")

        monkeypatch.setattr(AstrBotConfig, "save_config", truncate_then_fail)
        with pytest.raises(OSError):
            save_settings(target, {"pixiv_source": {"pixiv_refresh_token": ""}})
        assert config_path.read_bytes() == initial_bytes
        assert native["pixiv_source"] is grouped
        assert native["pixiv_source"]["pixiv_refresh_token"] == "group-secret"
        assert native["pixiv_refresh_token"] == "legacy-secret"
        assert not [p for p in tmp_path.iterdir() if "rollback-" in p.name]

        writer_calls = []
        monkeypatch.setattr(
            AstrBotConfig, "save_config", lambda _self: writer_calls.append("save")
        )

        def fail_backup(**_kwargs):
            raise OSError("simulated backup creation failure")

        monkeypatch.setattr(settings_module.tempfile, "mkstemp", fail_backup)
        with pytest.raises(OSError, match="backup creation"):
            save_settings(target, {"pixiv_source": {"pixiv_refresh_token": ""}})
        assert writer_calls == []
        assert config_path.read_bytes() == initial_bytes

        monkeypatch.undo()
        def truncate_then_fail_again(_self):
            config_path.write_bytes(b'{"partial":')
            raise OSError("simulated write failure")

        monkeypatch.setattr(AstrBotConfig, "save_config", truncate_then_fail_again)
        original_replace = settings_module.os.replace
        error_logs = []
        monkeypatch.setattr(settings_module.logger, "error", error_logs.append)

        def fail_restore(_source, _destination):
            raise PermissionError("simulated restore failure")

        monkeypatch.setattr(settings_module.os, "replace", fail_restore)
        with pytest.raises(RuntimeError, match="原文件恢复失败"):
            save_settings(target, {"pixiv_source": {"pixiv_refresh_token": ""}})
        assert len(error_logs) == 1
        assert "save_error_type=OSError" in error_logs[0]
        assert "error_type=PermissionError" in error_logs[0]
        assert "recovery_path=" in error_logs[0]
        assert "legacy-secret" not in error_logs[0]
        assert "group-secret" not in error_logs[0]
        assert "simulated" not in error_logs[0]
        backups = list(tmp_path.glob(".*.rollback-*.bak"))
        assert len(backups) == 1 and backups[0].read_bytes() == initial_bytes
        monkeypatch.setattr(settings_module.os, "replace", original_replace)
        backups[0].unlink()

        config_path.unlink()
        with pytest.raises(OSError):
            save_settings(target, {"pixiv_source": {"pixiv_refresh_token": ""}})
        assert not config_path.exists()
        assert not [p for p in tmp_path.iterdir() if "rollback-" in p.name]


def test_slider_bounds_are_inclusive_and_rejected_patches_change_nothing():
    target = plugin(Config(pixiv_source={"max_count": 3}, unrelated={"keep": 1}))
    before = deepcopy(target.config)
    with pytest.raises(ValueError):
        save_settings(
            target,
            {
                "pixiv_source": {"max_count": 21},
                "checkin_basic": {"checkin_enabled": False},
            },
        )
    assert target.config == before and target.config.saves == 0
    save_settings(target, {"pixiv_source": {"max_count": 1}})
    assert target.config["pixiv_source"]["max_count"] == 1
    save_settings(target, {"pixiv_source": {"max_count": 20}})
    assert target.config["pixiv_source"]["max_count"] == 20


def test_step_is_validated_relative_to_min_and_legacy_values_survive():
    target = plugin(Config(pixiv_source={"p_coin_cost": 20}, unrelated={"keep": 1}))
    before = deepcopy(target.config)
    with pytest.raises(ValueError):
        save_settings(target, {"pixiv_source": {"p_coin_cost": 22}})
    assert target.config == before
    assert target.config.saves == 0

    save_settings(target, {"pixiv_source": {"p_coin_cost": 25}})
    save_settings(target, {"pixiv_source": {"p_coin_cost": 20}})
    assert target.config["pixiv_source"]["p_coin_cost"] == 20

    save_settings(target, {"pixiv_source": {"auto_downgrade_original_mb": 10.5}})
    assert target.config["pixiv_source"]["auto_downgrade_original_mb"] == 10.5
    before = deepcopy(target.config)
    with pytest.raises(ValueError):
        save_settings(target, {"pixiv_source": {"auto_downgrade_original_mb": 10.25}})
    assert target.config == before

    # 已存的不合步长旧值不因其它字段保存而被改写或强制修正。
    legacy = plugin(Config(pixiv_source={"p_coin_cost": 22}, unrelated={"keep": 1}))
    assert _field(settings_snapshot(legacy), "p_coin_cost")["value"] == 22
    save_settings(legacy, {"pixiv_source": {"max_count": 6}})
    assert legacy.config["pixiv_source"]["p_coin_cost"] == 22
    assert legacy.config["pixiv_source"]["max_count"] == 6


SCHEMA_PATH = Path(__file__).parents[1] / "_conf_schema.json"


def _field(snapshot, key):
    return next(
        field
        for group in snapshot["groups"]
        for field in group["fields"]
        if field["key"] == key
    )


class _ProviderMeta:
    def __init__(self, provider_id, model):
        self.id = provider_id
        self.model = model


class _Provider:
    def __init__(self, provider_id, model):
        self._meta = _ProviderMeta(provider_id, model)

    def meta(self):
        return self._meta


class _BrokenProvider:
    def meta(self):
        raise RuntimeError("provider meta unavailable")


def _real_config(tmp_path, failing=False):
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    config = AstrBotConfig(
        config_path=str(tmp_path / "plugin.json"), schema=deepcopy(schema)
    )
    return config, schema


def test_real_astrbot_config_persists_and_reads_partial_settings(
    tmp_path,
):
    config, schema = _real_config(tmp_path)
    target = plugin(config)
    save_settings(
        target,
        {
            "pixiv_source": {"pixiv_refresh_token": "  fresh-token  ", "max_count": 9},
            "checkin_basic": {"checkin_enabled": False},
        },
    )
    assert config["pixiv_source"]["pixiv_refresh_token"] == "fresh-token"
    assert config["pixiv_source"]["max_count"] == 9
    stored = json.loads((tmp_path / "plugin.json").read_text(encoding="utf-8-sig"))
    assert stored["pixiv_source"]["pixiv_refresh_token"] == "fresh-token"
    reloaded = AstrBotConfig(
        config_path=str(tmp_path / "plugin.json"), schema=deepcopy(schema)
    )
    assert reloaded["checkin_basic"]["checkin_enabled"] is False
    assert reloaded["pixiv_source"]["max_count"] == 9

    proxy_url = "socks5h://fixture-user:fixture-password@proxy.invalid:1080"
    save_settings(
        target,
        {
            "runtime": {
                "network_proxy_url": proxy_url,
                "network_proxy_mode": "Lolicon API 不走代理",
            }
        },
    )
    reloaded = AstrBotConfig(
        config_path=str(tmp_path / "plugin.json"), schema=deepcopy(schema)
    )
    assert reloaded["runtime"]["network_proxy_url"] == proxy_url.replace(
        "socks5h://", "socks5://"
    )
    assert reloaded["runtime"]["network_proxy_mode"] == "Lolicon API 不走代理"

    snapshot = settings_snapshot(target)
    proxy = _field(snapshot, "network_proxy_url")
    assert proxy["value"] == reloaded["runtime"]["network_proxy_url"]
    assert proxy["default"] == ""
    fields = {field["key"] for group in snapshot["groups"] for field in group["fields"]}
    assert {"dedupe_days", "auto_trigger_enabled"}.isdisjoint(fields)
    save_settings(target, {"runtime": {"network_proxy_url": ""}})
    reloaded = AstrBotConfig(
        config_path=str(tmp_path / "plugin.json"), schema=deepcopy(schema)
    )
    assert reloaded["runtime"]["network_proxy_url"] == ""
    assert reloaded["runtime"]["network_proxy_mode"] == "Lolicon API 不走代理"
    assert _field(snapshot, "pixiv_refresh_token")["value"] == "fresh-token"


@pytest.mark.parametrize(
    "group,key,value,normalized",
    [
        ("pixiv_source", "pixiv_refresh_token", "  new-token  ", "new-token"),
        ("runtime", "network_proxy_url", "socks5h://proxy.invalid:1080", "socks5://proxy.invalid:1080"),
    ],
)
def test_text_settings_return_saved_values_and_can_be_cleared(group, key, value, normalized):
    target = plugin(Config())
    saved = save_settings(target, {group: {key: value}})
    assert saved == {group: {key: normalized}}
    assert _field(settings_snapshot(target), key)["value"] == normalized
    save_settings(target, {group: {key: ""}})
    assert target.config[group][key] == ""
    assert _field(settings_snapshot(target), key)["value"] == ""


def test_provider_field_uses_public_enumeration_and_keeps_stale_id():
    target = plugin(Config(checkin_basic={"checkin_ai_greeting_provider_id": "stale"}))
    target.context = SimpleNamespace(
        get_all_providers=lambda: [
            _Provider("p1", "model-a"),
            _Provider("p1", "duplicate"),
            _Provider("p2", ""),
        ]
    )
    field = _field(settings_snapshot(target), "checkin_ai_greeting_provider_id")
    assert field["special"] == "select_provider"
    assert field["value"] == "stale"
    assert [item["value"] for item in field["options"]] == ["stale", "p1", "p2"]
    assert field["options"][1]["label"] == "model-a（p1）"
    assert field["options"][2]["label"] == "p2"
    assert "warning" not in field


def test_provider_enumeration_failure_keeps_stored_id_with_warning():
    target = plugin(Config(checkin_basic={"checkin_ai_greeting_provider_id": "kept"}))
    target.context = SimpleNamespace(
        get_all_providers=lambda: (_ for _ in ()).throw(RuntimeError("boom"))
    )
    field = _field(settings_snapshot(target), "checkin_ai_greeting_provider_id")
    assert field["value"] == "kept"
    assert [item["value"] for item in field["options"]] == ["kept"]
    assert field["warning"]

    broken = plugin(Config(checkin_basic={"checkin_ai_greeting_provider_id": "kept"}))
    broken.context = SimpleNamespace(get_all_providers=lambda: [_BrokenProvider()])
    field = _field(settings_snapshot(broken), "checkin_ai_greeting_provider_id")
    assert field["options"][0]["value"] == "kept"
    assert field["warning"]

    empty = plugin(Config())
    field = _field(settings_snapshot(empty), "checkin_ai_greeting_provider_id")
    assert field["value"] == "" and field["options"] == []
    assert field["warning"]


def test_multiselect_keeps_stored_legacy_values_without_widening_options():
    target = plugin(
        Config(
            checkin_basic={"checkin_hitokoto_categories": ["全部", "动画", "旧分类"]}
        )
    )
    field = _field(settings_snapshot(target), "checkin_hitokoto_categories")
    # 旧值随已保存配置返回，页面可勾选保留；声明选项不被旧值扩写。
    assert field["value"] == ["全部", "动画", "旧分类"]
    assert "旧分类" not in field["options"]
    # 保留旧值同时取消声明项：旧值仍是当前已存值，允许通过。
    save_settings(
        target,
        {"checkin_basic": {"checkin_hitokoto_categories": ["全部", "旧分类"]}},
    )
    assert target.config["checkin_basic"]["greeting"]["checkin_hitokoto_categories"] == [
        "全部",
        "旧分类",
    ]
    # 旧值通道不放行任意新值。
    with pytest.raises(ValueError):
        save_settings(
            target,
            {
                "checkin_basic": {
                    "checkin_hitokoto_categories": ["全部", "旧分类", "新分类"]
                }
            },
        )
    # 旧值被移除后不再属于当前值，也不能再通过旧值通道加回。
    save_settings(target, {"checkin_basic": {"checkin_hitokoto_categories": ["全部"]}})
    with pytest.raises(ValueError):
        save_settings(
            target,
            {"checkin_basic": {"checkin_hitokoto_categories": ["全部", "旧分类"]}},
        )
    assert target.config["checkin_basic"]["greeting"]["checkin_hitokoto_categories"] == ["全部"]


def test_list_without_options_is_read_only_and_rejected(monkeypatch):
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    schema["runtime"]["items"]["free_list"] = {
        "description": "自由列表",
        "type": "list",
        "default": ["a"],
    }
    monkeypatch.setattr(settings_module, "load_schema", lambda: schema)
    target = plugin(Config(runtime={"free_list": ["a", "b"]}))
    field = _field(settings_snapshot(target), "free_list")
    assert field["editable"] is False
    assert field["value"] == ["a", "b"]
    with pytest.raises(ValueError):
        save_settings(target, {"runtime": {"free_list": []}})


def test_failed_real_save_restores_group_container_and_list_reference(tmp_path):
    config, _schema = _real_config(tmp_path)
    categories = config["checkin_basic"]["greeting"]["checkin_hitokoto_categories"]
    runtime_group = config["runtime"]
    # 真实 AstrBotConfig 序列化失败：不可序列化值只用于触发保存异常。
    config["runtime"]["bad"] = object()
    target = plugin(config)
    with pytest.raises(TypeError):
        save_settings(
            target,
            {
                "checkin_basic": {"checkin_hitokoto_categories": []},
                "runtime": {"rate_limit_seconds": 5},
            },
        )
    assert config["checkin_basic"]["greeting"]["checkin_hitokoto_categories"] is categories
    assert categories == ["全部"]
    assert config["runtime"] is runtime_group
    assert config["runtime"]["rate_limit_seconds"] == 3


@pytest.mark.asyncio
async def test_settings_update_rejects_delegated_fields_and_returns_saved_values():
    target = plugin(Config(pixiv_source={"pixiv_refresh_token": "old-token"}))
    target._cfg_str = lambda key, default="": default
    target.checkin_store = None
    target.image_index = None
    api = PluginWebApi(
        target, plugin_name="x", log_prefix="[x]", internal_error_message="internal"
    )
    app = Quart(__name__)
    app.add_url_rule(
        "/settings/update", view_func=api.settings_update, methods=["POST"]
    )
    client = app.test_client()

    for patch in (
        {"content_dedupe": {"global_safety_terms": ["x"]}},
        {"content_dedupe": {"keyword_match_mode": "宽松"}},
        {"content_dedupe": {"global_blacklisted_illust_ids": []}},
        {"content_dedupe": {"safety_groups": []}},
        {"content_dedupe": {"safety_rules_version": 1}},
    ):
        response = await client.post("/settings/update", json={"groups": patch})
        assert response.status_code == 400
    assert target.config.saves == 0
    assert target.config["pixiv_source"]["pixiv_refresh_token"] == "old-token"

    updated = await client.post(
        "/settings/update",
        json={"groups": {"pixiv_source": {"pixiv_refresh_token": "  new-token  "}}},
    )
    assert updated.status_code == 200
    assert (await updated.get_json())["values"] == {
        "pixiv_source": {"pixiv_refresh_token": "new-token"}
    }
    cleared = await client.post(
        "/settings/update",
        json={"groups": {"pixiv_source": {"pixiv_refresh_token": ""}}},
    )
    assert cleared.status_code == 200
    assert (await cleared.get_json())["reload_required"] is True
    assert target.config["pixiv_source"]["pixiv_refresh_token"] == ""


@pytest.mark.asyncio
async def test_settings_update_rejects_step_mismatch_without_mutating():
    target = plugin(Config(pixiv_source={"p_coin_cost": 20}))
    target._cfg_str = lambda key, default="": default
    target.checkin_store = None
    target.image_index = None
    api = PluginWebApi(
        target, plugin_name="x", log_prefix="[x]", internal_error_message="internal"
    )
    app = Quart(__name__)
    app.add_url_rule(
        "/settings/update", view_func=api.settings_update, methods=["POST"]
    )
    client = app.test_client()

    rejected = await client.post(
        "/settings/update", json={"groups": {"pixiv_source": {"p_coin_cost": 22}}}
    )
    assert rejected.status_code == 400
    assert target.config.saves == 0
    assert target.config["pixiv_source"]["p_coin_cost"] == 20

    accepted = await client.post(
        "/settings/update", json={"groups": {"pixiv_source": {"p_coin_cost": 25}}}
    )
    assert accepted.status_code == 200
    assert target.config["pixiv_source"]["p_coin_cost"] == 25


def test_reward_coin_range_invariant_merges_partial_patches_before_mutation():
    target = plugin(
        Config(
            checkin_basic={
                "checkin_coin_min": 50,
                "checkin_coin_max": 100,
                "checkin_enabled": True,
            }
        )
    )
    before = deepcopy(target.config)
    with pytest.raises(ValueError, match="下限不能大于上限"):
        save_settings(
            target,
            {"checkin_basic": {"checkin_coin_min": 101, "checkin_enabled": False}},
        )
    assert target.config == before
    assert target.config.saves == 0

    save_settings(target, {"checkin_basic": {"checkin_coin_max": 200}})
    save_settings(target, {"checkin_basic": {"checkin_coin_min": 100}})
    assert target.config["checkin_basic"]["checkin_coin_max"] == 200
    assert target.config["checkin_basic"]["checkin_coin_min"] == 100

    save_settings(
        target,
        {"checkin_basic": {"checkin_coin_min": 0, "checkin_coin_max": 0}},
    )
    assert target.config["checkin_basic"]["checkin_coin_min"] == 0
    assert target.config["checkin_basic"]["checkin_coin_max"] == 0


def test_bad_native_coin_partner_blocks_only_coin_edit_and_is_repairable():
    reversed_pair = plugin(
        Config(checkin_basic={"checkin_coin_min": 150, "checkin_coin_max": 100})
    )
    save_settings(reversed_pair, {"checkin_basic": {"checkin_enabled": False}})
    assert reversed_pair.config.saves == 1
    # An unrelated edit is allowed; a min-only edit repairs this reversed pair.
    save_settings(reversed_pair, {"checkin_basic": {"checkin_coin_min": 50}})
    assert reversed_pair.config.saves == 2

    bad = plugin(Config(checkin_basic={"checkin_coin_min": "bad", "checkin_coin_max": 100}))
    save_settings(bad, {"checkin_basic": {"checkin_enabled": False}})
    assert bad.config.saves == 1
    with pytest.raises(ValueError):
        save_settings(bad, {"checkin_basic": {"checkin_coin_max": 150}})
    assert bad.config.saves == 1
    save_settings(
        bad,
        {"checkin_basic": {"checkin_coin_min": 50, "checkin_coin_max": 50}},
    )
    assert bad.config.saves == 2


def test_new_reward_controls_validate_bounds_steps_and_huge_numbers():
    target = plugin(Config())
    with pytest.raises(ValueError):
        save_settings(target, {"checkin_basic": {"checkin_streak_step_days": 0}})
    with pytest.raises(ValueError):
        save_settings(
            target,
            {"checkin_basic": {"checkin_streak_affection_bonus": 0.001}},
        )
    with pytest.raises(ValueError):
        save_settings(
            target,
            {"checkin_basic": {"checkin_streak_affection_bonus": 10**5000}},
        )
    assert target.config.saves == 0
