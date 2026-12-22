"""Schema-driven settings snapshots and transactional partial updates."""

from __future__ import annotations

from copy import deepcopy
import json
import math
import os
from pathlib import Path
import stat
import tempfile
from typing import Any, Sequence

from astrbot.api import logger

try:
    from ..pixiv.network import normalize_proxy_url
except ImportError:
    from pixiv.network import normalize_proxy_url


SCHEMA_PATH = Path(__file__).resolve().parents[1] / "_conf_schema.json"
LOG_PREFIX = "[GetPx]"
PROVIDER_SPECIAL = "select_provider"
CHECKIN_SECTIONS = ("affection", "streak", "card", "greeting")
GROUP_CONDITIONS = {
    "checkin_shop": {"checkin_enabled": True},
    "checkin_omnidraw": {"checkin_enabled": True},
}
# 跨分组字段条件仅注入管理中心快照；_conf_schema.json 保持宿主支持的同级 condition。
FIELD_CONDITIONS = {
    "p_coin_cost": {"checkin_enabled": True},
}
# 全局安全规则与会话安全分组由 SessionSafetyService 独占读写；
# 通用设置页只展示跳转入口，禁止通过通用接口写入，避免覆盖安全列表引用。
SAFETY_KEYS = frozenset(
    {
        "global_safety_terms",
        "keyword_match_mode",
        "global_blacklisted_illust_ids",
        "safety_groups",
    }
)
# 全局规则在「内容安全」页维护，会话分组与模板列表在「安全分组」页维护；
# 设置页的跳转入口必须落到真正能编辑该项的页面。
DELEGATED_VIEWS = {
    "global_safety_terms": "safety",
    "keyword_match_mode": "safety",
    "global_blacklisted_illust_ids": "safety",
    "safety_groups": "policies",
}


def load_schema() -> dict[str, Any]:
    with SCHEMA_PATH.open(encoding="utf-8") as source:
        return json.load(source)


def _visible_groups(schema: dict[str, Any]) -> dict[str, dict[str, Any]]:
    groups = {
        name: group
        for name, group in schema.items()
        if group.get("type") == "object"
        and not group.get("invisible")
        and isinstance(group.get("items"), dict)
    }
    # 管理中心保留六组扁平 API；宿主表单使用嵌套 Schema。忽略同名迁移占位，
    # 同时将父级子组的 condition 合并继承到展开后的子字段。
    basic = groups["checkin_basic"]
    fields = {}
    for key, spec in basic["items"].items():
        if spec.get("invisible"):
            continue
        if key in CHECKIN_SECTIONS:
            parent_cond = spec.get("condition")
            for child, field in spec["items"].items():
                if field.get("invisible"):
                    continue
                merged_cond = {}
                if isinstance(parent_cond, dict):
                    merged_cond.update(parent_cond)
                if isinstance(field.get("condition"), dict):
                    merged_cond.update(field["condition"])
                if merged_cond:
                    fields[child] = {**field, "condition": merged_cond}
                else:
                    fields[child] = field
        else:
            fields[key] = spec
    groups["checkin_basic"] = {**basic, "items": fields}
    return groups


def migrate_checkin_sections(config: Any) -> None:
    """宿主已补齐子组；在同一次保存中转移旧值并复位隐藏字段。"""
    if config is None:
        return
    basic = config.get("checkin_basic")
    if not isinstance(basic, dict) or not any(k in basic for k in CHECKIN_SECTIONS):
        return
    specs = load_schema()["checkin_basic"]["items"]
    changes = {}
    for section in CHECKIN_SECTIONS:
        current = basic.get(section, {})
        for key, spec in specs[section]["items"].items():
            if spec.get("invisible"):
                continue
            # 隐藏字段默认值固定为迁移前的默认值，非默认旧值才需要转移。
            legacy_default = specs[key]["default"]
            if key not in basic or basic[key] == legacy_default:
                continue
            if current.get(key, spec["default"]) == spec["default"]:
                changes.setdefault(section, dict(current))[key] = basic[key]
            changes[key] = deepcopy(legacy_default)

    # 宿主在初始化前会裁剪未声明的字段。两代开关仅供迁移，不参与结算。
    # 先迁移百分比，再处理旧版显式关闭；同次复位旧值，避免下次覆盖用户新设置。
    switch = "checkin_affection_bonus_enabled"
    affection = basic.get("affection", {})
    if basic.get(switch) is False or affection.get(switch) is False:
        section = changes.setdefault("affection", dict(affection))
        section["checkin_affection_bonus_step_percent"] = 0
        section[switch] = True
        changes[switch] = True

    if changes:
        _persist_settings(config, {"checkin_basic": changes})
        logger.info(f"{LOG_PREFIX} 签到配置分组迁移完成")


def _section_patch(config: Any, schema: dict, values: dict) -> dict:
    """将管理中心的部分字段映射回子组，保留同组未编辑值。"""
    basic = config.get("checkin_basic") or {}
    specs = schema["checkin_basic"]["items"]
    patch = dict(values)
    for section in CHECKIN_SECTIONS:
        keys = specs[section]["items"].keys() & values.keys()
        if keys:
            patch[section] = dict(basic.get(section, {}))
            for key in keys:
                patch[section][key] = patch.pop(key)
    return patch


def _provider_choices(plugin: Any) -> tuple[list[dict[str, str]], str]:
    """用公开的 context.get_all_providers() 枚举文本模型；失败时给出安全提示。"""
    context = getattr(plugin, "context", None)
    lister = getattr(context, "get_all_providers", None)
    if not callable(lister):
        return [], "模型列表不可用；当前已保存的模型 ID 保持不变。"
    try:
        providers = lister() or ()
    except Exception:
        return [], "模型列表读取失败；当前已保存的模型 ID 保持不变。"
    choices: list[dict[str, str]] = []
    seen: set[str] = set()
    failed = 0
    for provider in providers:
        try:
            meta = provider.meta()
            provider_id = str(meta.id or "").strip()
            model = str(meta.model or "").strip()
        except Exception:
            failed += 1
            continue
        if not provider_id or provider_id in seen:
            continue
        seen.add(provider_id)
        choices.append(
            {
                "value": provider_id,
                "label": f"{model}（{provider_id}）" if model else provider_id,
            }
        )
    if choices:
        return choices, ""
    if failed:
        return [], "模型列表读取失败；当前已保存的模型 ID 保持不变。"
    return [], "当前没有可用的文本模型；留空时使用会话默认模型。"


def settings_snapshot(plugin: Any) -> dict[str, Any]:
    schema = load_schema()
    groups = []
    for group_key, group in _visible_groups(schema).items():
        fields = []
        for key, spec in group["items"].items():
            if spec.get("invisible"):
                continue
            descriptor = {
                "key": key,
                "label": spec.get("description", key),
                "type": spec.get("type", "string"),
                "hint": spec.get("hint", ""),
                "options": deepcopy(spec.get("options", [])),
                "slider": deepcopy(spec.get("slider")),
            }
            if isinstance(spec.get("condition"), dict) and spec["condition"]:
                descriptor["condition"] = deepcopy(spec["condition"])
            if key in FIELD_CONDITIONS:
                descriptor["condition"] = {
                    **descriptor.get("condition", {}),
                    **deepcopy(FIELD_CONDITIONS[key]),
                }
            if key in SAFETY_KEYS or spec.get("type") == "template_list":
                descriptor["delegated"] = True
                descriptor["view"] = DELEGATED_VIEWS.get(key, "policies")
            elif spec.get("_special") == PROVIDER_SPECIAL:
                choices, warning = _provider_choices(plugin)
                current = str(plugin._cfg_get(key, "") or "").strip()
                if current and all(item["value"] != current for item in choices):
                    choices.insert(
                        0,
                        {
                            "value": current,
                            "label": f"{current}（当前已保存，未在模型列表中找到）",
                        },
                    )
                descriptor["special"] = PROVIDER_SPECIAL
                descriptor["options"] = choices
                descriptor["default"] = deepcopy(spec.get("default"))
                descriptor["value"] = current
                if warning:
                    descriptor["warning"] = warning
            else:
                descriptor["default"] = deepcopy(spec.get("default"))
                value = deepcopy(plugin._cfg_get(key, descriptor["default"]))
                if descriptor["type"] == "list":
                    if descriptor["options"]:
                        # 已保存的旧值原样返回供页面勾选保留；新写入仍只接受
                        # 声明选项或该键当前已存值，不把未知项扩成新选项。
                        descriptor["value"] = (
                            [item for item in value if isinstance(item, str)]
                            if isinstance(value, list)
                            else []
                        )
                    else:
                        # 没有可选清单的列表无法安全编辑，避免保存时被空值覆盖。
                        descriptor["editable"] = False
                        descriptor["value"] = value
                else:
                    descriptor["value"] = value
            fields.append(descriptor)
        group_entry = {
            "key": group_key,
            "label": group.get("description", group_key),
            "hint": group.get("hint", ""),
            "fields": fields,
        }
        if group_key in GROUP_CONDITIONS:
            group_entry["condition"] = deepcopy(GROUP_CONDITIONS[group_key])
        groups.append(group_entry)
    return {"success": True, "groups": groups}


def _validate_value(
    key: str,
    value: Any,
    spec: dict[str, Any],
    allowed_extra: Sequence[str] = (),
) -> Any:
    label = spec.get("description", key)
    kind = spec.get("type")
    if key in {"pixiv_refresh_token", "network_proxy_url"}:
        if not isinstance(value, str):
            raise ValueError(f"{label}必须为文本")
        return (
            normalize_proxy_url(value) if key == "network_proxy_url" else value.strip()
        )
    if kind == "bool":
        valid = isinstance(value, bool)
    elif kind == "int":
        valid = isinstance(value, int) and not isinstance(value, bool)
    elif kind == "float":
        valid = isinstance(value, (int, float)) and not isinstance(value, bool)
        if valid:
            try:
                valid = math.isfinite(value)
            except OverflowError:
                valid = False
    elif kind in {"string", "text"}:
        valid = isinstance(value, str)
    elif kind == "list":
        if not spec.get("options"):
            raise ValueError(f"{label}需在配置文件中维护，不能通过此设置页修改")
        valid = isinstance(value, list) and all(isinstance(item, str) for item in value)
    else:
        raise ValueError(f"{label}不能通过此设置页编辑")
    if not valid:
        raise ValueError(f"{label}类型不正确")
    if kind == "list":
        allowed = set(spec["options"]) | set(allowed_extra)
        invalid = [item for item in value if item not in allowed]
        if invalid:
            raise ValueError(f"{label}包含无效选项")
    if "options" in spec and kind != "list" and value not in spec["options"]:
        raise ValueError(f"{label}不在可选范围内")
    slider = spec.get("slider")
    if slider and kind in {"int", "float"}:
        if value < slider["min"] or value > slider["max"]:
            raise ValueError(f"{label}需在 {slider['min']} 至 {slider['max']} 之间")
        # 与页面同语义：步长相对 slider.min，容浮点误差；旧值未改动不会走到这里。
        step = slider.get("step")
        if isinstance(step, (int, float)) and not isinstance(step, bool) and step:
            base = slider.get("min", 0)
            ratio = (value - base) / step
            if not math.isclose(ratio, round(ratio), rel_tol=1e-9, abs_tol=1e-9):
                raise ValueError(f"{label}需为 {base} 起每 {step} 的倍数")
    return value


def save_settings(plugin: Any, patch: Any) -> dict[str, dict[str, Any]]:
    if not isinstance(patch, dict) or not patch:
        raise ValueError("设置内容格式不正确")
    schema = load_schema()
    groups = _visible_groups(schema)
    validated: dict[str, dict[str, Any]] = {}
    for group_key, values in patch.items():
        if group_key not in groups or not isinstance(values, dict) or not values:
            raise ValueError("设置分组不正确")
        specs = groups[group_key]["items"]
        for key, value in values.items():
            spec = specs.get(key)
            if (
                not spec
                or spec.get("invisible")
                or spec.get("type") == "template_list"
                or key in SAFETY_KEYS
            ):
                raise ValueError("包含不能在此页面编辑的设置项")
            # 多选旧值不在声明选项里时，只放行该键当前已保存的字符串值；
            # 用户不能借旧值通道注入任意新值。
            allowed_extra: tuple[str, ...] = ()
            if spec.get("type") == "list" and spec.get("options"):
                stored = plugin._cfg_get(key, spec.get("default"))
                if isinstance(stored, list):
                    allowed_extra = tuple(
                        item for item in stored if isinstance(item, str)
                    )
            validated.setdefault(group_key, {})[key] = _validate_value(
                key, value, spec, allowed_extra
            )

    basic_patch = validated.get("checkin_basic", {})
    coin_bound_keys = {"checkin_coin_min", "checkin_coin_max"}
    if coin_bound_keys.intersection(basic_patch):
        coin_specs = groups["checkin_basic"]["items"]
        effective: dict[str, int] = {}
        for key in ("checkin_coin_min", "checkin_coin_max"):
            spec = coin_specs[key]
            value = basic_patch.get(
                key, plugin._cfg_get(key, spec.get("default"))
            )
            effective[key] = _validate_value(key, value, spec)
        if effective["checkin_coin_min"] > effective["checkin_coin_max"]:
            raise ValueError("签到基础金币下限不能大于上限；请同时修正范围")
    config = getattr(plugin, "config", None)
    if config is None or not hasattr(config, "save_config"):
        raise RuntimeError("配置保存服务不可用")

    storage_patch = dict(validated)
    if basic_patch:
        storage_patch["checkin_basic"] = _section_patch(config, schema, basic_patch)
    _persist_settings(config, storage_patch)
    logger.info(
        f"{LOG_PREFIX} 管理页设置已保存: "
        f"groups={','.join(sorted(validated)) or 'none'} "
        f"fields={sum(len(values) for values in validated.values())}"
    )
    return validated


def _persist_settings(config: Any, validated: dict[str, dict[str, Any]]) -> None:
    # Keep the original nested container objects; partial edits must not disturb
    # policy service references or other unrelated grouped settings.
    originals: dict[
        str, tuple[Any, bool, bool, Any, dict[str, tuple[bool, Any, Any]]]
    ] = {}
    legacy_token_present = False
    legacy_token_value: Any = None
    token_was_submitted = bool(
        "pixiv_source" in validated
        and "pixiv_refresh_token" in validated["pixiv_source"]
    )
    legacy_backup = _legacy_config_backup(config)
    try:
        if token_was_submitted:
            legacy_token_present = "pixiv_refresh_token" in config
            legacy_token_value = config.get("pixiv_refresh_token")
            config.pop("pixiv_refresh_token", None)
        for group_key, values in validated.items():
            group = config.get(group_key)
            had_group = isinstance(group, dict)
            root_had_group = group_key in config
            root_group_value = group
            if not had_group:
                group = {}
                config[group_key] = group
            originals[group_key] = (
                group,
                had_group,
                root_had_group,
                root_group_value,
                {
                    key: (key in group, group.get(key), deepcopy(group.get(key)))
                    for key in values
                },
            )
            group.update(values)
        # 同步短临界区：不跨 await、不自动重载，失败整体回滚。
        config.save_config()
    except Exception as save_error:
        for group_key, original in originals.items():
            group, had_group, root_had_group, root_group_value, old_values = original
            for key, (present, original_value, old_value) in old_values.items():
                if present:
                    if isinstance(original_value, list) and isinstance(old_value, list):
                        original_value[:] = old_value
                    # 子组采用整块替换，原字典未修改；恢复它以保留内部列表引用。
                    group[key] = original_value
                else:
                    group.pop(key, None)
            if root_had_group:
                config[group_key] = group if had_group else root_group_value
            else:
                config.pop(group_key, None)
            if had_group:
                config[group_key] = group
        if token_was_submitted:
            if legacy_token_present:
                config["pixiv_refresh_token"] = legacy_token_value
            else:
                config.pop("pixiv_refresh_token", None)
        if legacy_backup is not None:
            backup, destination, original_existed, original_mode = legacy_backup
            try:
                if original_existed:
                    assert backup is not None
                    os.replace(backup, destination)
                    try:
                        os.chmod(destination, original_mode)
                    except OSError:
                        logger.warning(
                            f"{LOG_PREFIX} 旧版配置恢复后权限还原失败: "
                            f"error_type=OSError"
                        )
                else:
                    destination.unlink(missing_ok=True)
            except OSError as restore_error:
                logger.error(
                    f"{LOG_PREFIX} 旧版配置文件恢复失败: "
                    f"save_error_type={type(save_error).__name__} "
                    f"error_type={type(restore_error).__name__} "
                    f"recovery_path={backup or destination}"
                )
                raise RuntimeError(
                    "配置保存失败且原文件恢复失败；原配置备份已保留"
                ) from restore_error
        raise
    else:
        if legacy_backup is not None:
            try:
                backup = legacy_backup[0]
                if backup is not None:
                    backup.unlink()
            except OSError:
                logger.warning(f"{LOG_PREFIX} 旧版配置回滚备份清理失败: cleanup=deferred")


def _legacy_config_backup(
    config: Any,
) -> tuple[Path | None, Path, bool, int] | None:
    """Back up only old native AstrBotConfig implementations that truncate in place."""
    try:
        from astrbot.core.config.astrbot_config import AstrBotConfig
    except ImportError:
        return None
    if not isinstance(config, AstrBotConfig):
        return None
    atomic_capabilities = (
        callable(getattr(config, "_prepare_config_snapshot", None))
        and callable(getattr(config, "_write_config_snapshot", None))
    )
    if atomic_capabilities:
        return None
    config_path = getattr(config, "config_path", None)
    if not isinstance(config_path, (str, os.PathLike)):
        return None
    source = Path(config_path).expanduser().resolve()
    if not source.exists():
        return None, source, False, 0
    if not source.is_file():
        raise OSError("旧版 AstrBot 配置目标不是普通文件")
    original = source.read_bytes()
    original_mode = stat.S_IMODE(source.stat().st_mode)
    fd, backup_name = tempfile.mkstemp(
        prefix=f".{source.name}.rollback-", suffix=".bak", dir=source.parent
    )
    backup = Path(backup_name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(original)
            stream.flush()
            os.fsync(stream.fileno())
    except Exception:
        try:
            backup.unlink(missing_ok=True)
        except OSError as cleanup_error:
            logger.warning(
                f"{LOG_PREFIX} 旧版配置备份临时文件清理失败: "
                f"error_type={type(cleanup_error).__name__} backup_path={backup}"
            )
        raise
    return backup, source, True, original_mode
