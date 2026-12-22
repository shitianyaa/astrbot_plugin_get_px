import { createSelect, createSwitch, createNumberControl, animateContent, closeOpenSelect } from "./ui.mjs";

const byId = (id) => document.getElementById(id);
const hasOwn = (object, key) => Object.prototype.hasOwnProperty.call(object, key);

function element(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

export function sameSettingValue(left, right) {
  if (Array.isArray(left) && Array.isArray(right)) {
    // 多选只比较集合，选项顺序变化不算修改。
    return JSON.stringify([...left].sort()) === JSON.stringify([...right].sort());
  }
  return JSON.stringify(left) === JSON.stringify(right);
}

/** 声明选项 + 当前已保存值；provider 额外提供显式空值。 */
export function normalizeChoiceOptions(options, current, allowEmpty = false) {
  const normalized = [...(Array.isArray(options) ? options : [])].map((item) => (
    typeof item === "string"
      ? { value: item, label: item }
      : { value: String(item?.value ?? ""), label: String(item?.label ?? item?.value ?? "") }
  ));
  const result = allowEmpty ? [{ value: "", label: "（留空）使用会话默认模型" }, ...normalized] : normalized;
  if (current && !result.some((item) => item.value === current)) {
    result.unshift({ value: current, label: `${current}（当前已保存）` });
  }
  return result;
}

/** 判断字段或分组的 condition 在当前配置值映射下是否满足。 */
export function matchesCondition(condition, values) {
  if (!condition || typeof condition !== "object") return true;
  const entries = Object.entries(condition);
  if (!entries.length) return true;
  return entries.every(([key, expected]) => {
    const actual = typeof values === "function" ? values(key) : values?.[key];
    return actual === expected;
  });
}

/** 仅保留满足 condition 的可见字段。 */
export function visibleSettingsFields(fields, values) {
  return (Array.isArray(fields) ? fields : []).filter((field) =>
    matchesCondition(field?.condition, values),
  );
}

/** 仅保留满足 condition 的可见分组，并同步过滤组内隐藏字段。 */
export function visibleSettingsGroups(groups, values) {
  return (Array.isArray(groups) ? groups : [])
    .filter((group) => matchesCondition(group?.condition, values))
    .map((group) => ({ ...group, fields: visibleSettingsFields(group.fields, values) }));
}

/** 按标签、键名与说明匹配字段；空查询返回全部。 */
export function filterSettingsFields(fields, query) {
  const needle = String(query ?? "").trim().toLocaleLowerCase();
  if (!needle) return [...(Array.isArray(fields) ? fields : [])];
  return (Array.isArray(fields) ? fields : []).filter((field) => (
    [field.label, field.key, field.hint]
      .some((text) => String(text ?? "").toLocaleLowerCase().includes(needle))
  ));
}

/** 分组本身或任一字段命中搜索词；分组名命中时右栏可能没有字段。 */
export function settingsGroupMatches(group, query) {
  const needle = String(query ?? "").trim().toLocaleLowerCase();
  if (!needle) return true;
  if (String(group?.label ?? "").toLocaleLowerCase().includes(needle)) return true;
  return filterSettingsFields(group?.fields, needle).length > 0;
}

/** 每个分组在搜索词下的命中数，导航与自动定位共用同一口径。 */
export function settingsSearchHits(groups, query) {
  return (Array.isArray(groups) ? groups : []).map((group) => ({
    key: group.key,
    hits: filterSettingsFields(group.fields, query).length,
    matched: settingsGroupMatches(group, query),
  }));
}

/** 搜索时停在命中字段最多的分组；用户手动选组后不再自动跳走。 */
export function pickSearchGroup(groups, query, activeKey, pinned = false) {
  const list = Array.isArray(groups) ? groups : [];
  if (!list.length) return "";
  const current = list.find((group) => group.key === activeKey) || null;
  const needle = String(query ?? "").trim();
  if (!needle) return current?.key ?? list[0].key;
  if (pinned && current) return current.key;
  let best = null;
  let bestHits = 0;
  for (const group of list) {
    const hits = filterSettingsFields(group.fields, needle).length;
    if (hits > bestHits) {
      best = group;
      bestHits = hits;
    }
  }
  const named = list.find((group) => settingsGroupMatches(group, needle));
  return (best || named || current || list[0]).key;
}

/**
 * 数字输入的提交判定：空文本、非数字、越界都返回 invalid，
 * 调用方不得把空文本转成 null 提交。
 */
export function parseNumberDraft(raw, field = {}) {
  const text = String(raw ?? "").trim();
  if (!text) return { valid: false, message: "请填写数值" };
  const value = Number(text);
  if (!Number.isFinite(value)) return { valid: false, message: "请填写有效数值" };
  if (field.type === "int" && !Number.isInteger(value)) {
    return { valid: false, message: "请填写整数" };
  }
  const slider = field.slider || {};
  if (slider.min !== undefined && value < slider.min) {
    return { valid: false, message: `不能小于 ${slider.min}` };
  }
  if (slider.max !== undefined && value > slider.max) {
    return { valid: false, message: `不能大于 ${slider.max}` };
  }
  // 与 HTML step 同语义：相对 slider.min 的倍数，允许浮点误差；"any" 不限制。
  const step = slider.step;
  if (step !== undefined && step !== null && String(step) !== "any" && Number(step) > 0) {
    const base = Number.isFinite(Number(slider.min)) ? Number(slider.min) : 0;
    const steps = (value - base) / Number(step);
    if (Math.abs(steps - Math.round(steps)) > 1e-9 * Math.max(1, Math.abs(steps))) {
      return { valid: false, message: `需为 ${base} 起每 ${step} 的倍数` };
    }
  }
  return { valid: true, value };
}

/** 多选当前值：声明选项按声明顺序，保留的旧值按已保存顺序排在后面。 */
export function collectListSelection(optionValues, legacyValues, checkedValues) {
  const checked = new Set(Array.isArray(checkedValues) ? checkedValues : []);
  const declared = (Array.isArray(optionValues) ? optionValues : [])
    .filter((value) => checked.has(value));
  const legacy = (Array.isArray(legacyValues) ? legacyValues : [])
    .filter((value) => checked.has(value) && !declared.includes(value));
  return [...declared, ...legacy];
}

/** 只针对当前满足 condition 的可见分组与字段收集提交补丁。 */
export function collectVisibleSettingsPatch(groups, draft) {
  const byKey = new Map();
  for (const group of Array.isArray(groups) ? groups : []) {
    for (const field of Array.isArray(group?.fields) ? group.fields : []) {
      byKey.set(field.key, field.value);
    }
  }
  const valueOfKey = (key) => (hasOwn(draft, key) ? draft[key] : byKey.get(key));
  return collectSettingsPatch(visibleSettingsGroups(groups, valueOfKey), draft);
}

/** 只提交真正改动过的字段；与已保存值相同的草稿不产生补丁。 */
export function collectSettingsPatch(groups, draft) {
  const patch = {};
  for (const group of groups) {
    const values = {};
    for (const field of group.fields) {
      if (field.delegated || field.editable === false) continue;
      if (!hasOwn(draft, field.key)) continue;
      const next = draft[field.key];
      if (sameSettingValue(next, field.value)) continue;
      values[field.key] = next;
    }
    if (Object.keys(values).length) patch[group.key] = values;
  }
  return patch;
}

function patchCount(patch) {
  let total = 0;
  for (const values of Object.values(patch)) total += Object.keys(values).length;
  return total;
}

function legacyListValues(field) {
  const declared = new Set(Array.isArray(field.options) ? field.options : []);
  return (Array.isArray(field.value) ? field.value : [])
    .filter((value) => !declared.has(value));
}

function statusLabel({ count, invalidCount, saving, loaded, saved, error }) {
  if (saving) return "正在保存设置…";
  if (error) return error;
  if (invalidCount) return `有 ${invalidCount} 项数值需要修正`;
  if (count) return `存在未保存的修改（${count} 项）`;
  if (saved) return "设置已保存，部分项需重载插件后生效";
  return loaded ? "配置已同步" : "正在读取设置…";
}

export function createSettingsPage({ bridge, notify, navigate, confirm, onSaved }) {
  const form = byId("configSettingsForm");
  const fieldsNode = byId("settingsGroups");
  const navNode = byId("settingsNav");
  const searchInput = byId("settingsSearch");
  const groupTitle = byId("settingsGroupTitle");
  const groupCount = byId("settingsGroupCount");
  const status = byId("settingsStatus");
  const saveButton = byId("settingsSaveBtn");
  const reloadButton = byId("settingsReloadBtn");
  const mobileSlot = byId("settingsGroupSelect");
  const fixInvalidButton = byId("settingsFixInvalidBtn");

  let groups = [];
  let draft = {};
  let invalid = new Map();
  let activeKey = "";
  let query = "";
  let pinned = false;
  let saving = false;
  let loading = false;
  let loaded = false;
  let saved = false;
  let errorNotice = "";
  let mobileSelect = null;
  let busy = false;
  let loadJob = null;
  // 冻结期间记录控件原本的 disabled，结束后逐项恢复。
  const busyStates = new Map();
  let customControls = [];

  function groupOf(key) {
    return groups.find((group) => group.key === key) || null;
  }

  function fieldOf(key) {
    for (const group of groups) {
      const field = group.fields.find((item) => item.key === key);
      if (field) return field;
    }
    return null;
  }

  function valueOf(field) {
    return hasOwn(draft, field.key) ? draft[field.key] : field.value;
  }

  function currentValueByKey(key) {
    if (hasOwn(draft, key)) return draft[key];
    const field = fieldOf(key);
    return field ? field.value : undefined;
  }

  function currentVisibleGroups() {
    return visibleSettingsGroups(groups, currentValueByKey);
  }

  function isFieldVisible(key) {
    return currentVisibleGroups().some((group) =>
      group.fields.some((field) => field.key === key),
    );
  }

  function visibleInvalidKeys() {
    return [...invalid.keys()].filter((key) => isFieldVisible(key));
  }

  function isConditionDriver(key) {
    return groups.some(
      (group) =>
        (group.condition && hasOwn(group.condition, key))
        || group.fields.some((field) => field.condition && hasOwn(field.condition, key)),
    );
  }

  function changedCount() {
    return patchCount(collectVisibleSettingsPatch(groups, draft));
  }

  function updateChrome() {
    const visibleGroups = currentVisibleGroups();
    const visibleByKey = new Map(visibleGroups.map((group) => [group.key, group]));
    const activeInvalid = visibleInvalidKeys();
    const patch = collectSettingsPatch(visibleGroups, draft);
    const count = patchCount(patch);
    status.textContent = statusLabel({
      count,
      invalidCount: activeInvalid.length,
      saving,
      loaded,
      saved,
      error: errorNotice,
    });
    saveButton.setAttribute("aria-busy", String(saving));
    saveButton.textContent = saving ? "正在保存…" : "保存设置";
    status.dataset.state = saving
      ? "busy"
      : errorNotice || activeInvalid.length || count
        ? "dirty"
        : saved ? "saved" : "clean";
    saveButton.disabled = saving || loading || !count || activeInvalid.length > 0;
    reloadButton.disabled = saving || loading;
    if (searchInput) searchInput.disabled = saving || loading;
    fixInvalidButton.hidden = activeInvalid.length === 0;
    fixInvalidButton.disabled = busy;
    fixInvalidButton.textContent = `定位待修正项（${activeInvalid.length}）`;
    const mobileOptions = [];
    for (const button of navNode.querySelectorAll("[data-group]")) {
      const group = visibleByKey.get(button.dataset.group);
      button.hidden = !group;
      if (!group) continue;
      const groupDirty = patchCount(
        patch[group.key] ? { [group.key]: patch[group.key] } : {},
      );
      // 无效草稿可能停在别的分组：导航徽标要能把它标出来。
      const groupInvalid = activeInvalid
        .filter((key) => group.fields.some((field) => field.key === key)).length;
      mobileOptions.push({
        value: group.key,
        label: groupInvalid ? `${group.label}（${groupInvalid} 项待修正）` : group.label,
      });
      const hits = filterSettingsFields(group.fields, query).length;
      const badge = button.querySelector(".config-nav-badge");
      if (badge) {
        badge.textContent = groupDirty
          ? `${groupDirty} 改`
          : groupInvalid ? `${groupInvalid} 待修正` : `${hits} 项`;
        badge.dataset.state = groupDirty || groupInvalid ? "dirty" : "idle";
      }
      button.classList.toggle("active", group.key === activeKey);
      button.setAttribute("aria-current", group.key === activeKey ? "true" : "false");
      button.classList.toggle(
        "no-hit",
        Boolean(query.trim()) && !settingsGroupMatches(group, query),
      );
    }
    mobileSelect?.setOptions(mobileOptions);
    const active = visibleByKey.get(activeKey) || null;
    if (groupTitle) groupTitle.textContent = active?.label || "插件配置";
    if (groupCount) {
      const hits = active ? filterSettingsFields(active.fields, query).length : 0;
      groupCount.textContent = query.trim() ? `匹配 ${hits} 项` : `${hits} 项`;
    }
  }

  function renderNav() {
    navNode.replaceChildren(...groups.map((group) => {
      const button = element("button", "config-nav-item");
      button.type = "button";
      button.dataset.group = group.key;
      const name = element("span", "config-nav-name", group.label);
      const badge = element("span", "config-nav-badge");
      button.append(name, badge);
      button.addEventListener("click", () => selectGroup(group.key, true));
      return button;
    }));
  }

  function selectGroup(key, fromUser) {
    if (busy || key === activeKey) return;
    closeOpenSelect();
    activeKey = key;
    if (fromUser) pinned = true;
    if (mobileSelect && mobileSelect.value !== key) mobileSelect.value = key;
    renderFields();
    animateContent(fieldsNode);
    updateChrome();
  }

  function commit(key, value) {
    if (busy) return;
    const field = fieldOf(key);
    if (!field) return;
    saved = false;
    errorNotice = "";
    draft[key] = value;
    if (sameSettingValue(value, field.value)) delete draft[key];
    if (isConditionDriver(key)) {
      const hadFocusInside = fieldsNode.contains(document.activeElement);
      const visibleGroups = currentVisibleGroups();
      if (!visibleGroups.some((group) => group.key === activeKey) && visibleGroups.length) {
        activeKey = visibleGroups[0].key;
        if (mobileSelect) mobileSelect.value = activeKey;
      }
      renderFields();
      if (hadFocusInside) {
        const target = fieldsNode.querySelector(
          `[data-field-key="${CSS.escape(key)}"] input:not([type=hidden]), `
          + `[data-field-key="${CSS.escape(key)}"] .dd-trigger, `
          + `[data-field-key="${CSS.escape(key)}"] button`,
        );
        target?.focus();
      }
    }
    updateChrome();
  }

  function setInvalid(key, message, raw) {
    invalid.set(key, { message, raw });
    const row = fieldsNode.querySelector(`[data-field-key="${CSS.escape(key)}"]`);
    const error = row?.querySelector("[data-field-error]");
    if (error) error.textContent = message;
    const input = row?.querySelector("input");
    input?.classList.add("is-invalid");
    input?.setAttribute("aria-invalid", "true");
    updateChrome();
  }

  function clearInvalid(key) {
    if (!invalid.has(key)) return;
    invalid.delete(key);
    const row = fieldsNode.querySelector(`[data-field-key="${CSS.escape(key)}"]`);
    const error = row?.querySelector("[data-field-error]");
    if (error) error.textContent = "";
    const input = row?.querySelector("input");
    input?.classList.remove("is-invalid");
    input?.removeAttribute("aria-invalid");
    updateChrome();
  }

  function fieldLabel(field) {
    return field.label || field.key;
  }

  function buildDelegation(field) {
    const row = element("div", "config-item config-item-delegated");
    const head = element("div", "config-item-head");
    head.append(element("span", "config-item-label", fieldLabel(field)));
    head.append(element("span", "config-item-key", field.key));
    row.append(head);
    // 说明由 renderFields 统一渲染一次，避免重复 hint。
    if (!field.hint) {
      row.append(element("p", "config-hint", "该项由独立页面维护，此处不写入。"));
    }
    const button = element(
      "button",
      "btn",
      field.view === "safety" ? "打开内容安全" : "打开特别分组",
    );
    button.type = "button";
    button.dataset.navigate = field.view || "policies";
    row.append(button);
    return row;
  }

  function buildReadonly(field) {
    const row = element("div", "config-item");
    const head = element("div", "config-item-head");
    head.append(element("span", "config-item-label", fieldLabel(field)));
    head.append(element("span", "config-item-key", field.key));
    row.append(head);
    const values = Array.isArray(field.value) ? field.value.join("、") : String(field.value ?? "");
    row.append(element("p", "config-readonly", values || "（空）"));
    row.append(element("p", "config-hint", "该列表没有可选清单，需在配置文件中维护，本页不写入。"));
    return row;
  }

  function buildBool(field) {
    const row = element("div", "config-item");
    const head = element("div", "config-item-head");
    const labelId = `setting-label-${field.key}`;
    const label = element("span", "config-item-label", fieldLabel(field));
    label.id = labelId;
    head.append(label);
    head.append(element("span", "config-item-key", field.key));
    row.append(head);
    const control = createSwitch({
      id: `setting-${field.key}`,
      name: field.key,
      labelledBy: labelId,
      checked: valueOf(field) === true,
      onChange: (checked) => commit(field.key, checked),
    });
    customControls.push(control);
    row.append(control);
    return row;
  }

  function buildList(field) {
    const row = element("div", "config-item");
    const head = element("div", "config-item-head");
    const labelId = `setting-label-${field.key}`;
    const label = element("span", "config-item-label", fieldLabel(field));
    label.id = labelId;
    head.append(label);
    head.append(element("span", "config-item-key", field.key));
    row.append(head);
    const options = Array.isArray(field.options) ? field.options : [];
    const legacy = legacyListValues(field);
    const current = new Set(Array.isArray(valueOf(field)) ? valueOf(field) : []);
    // 多选项是一个整体：整组带字段名，说明与错误挂在组上而不是第一个勾选框。
    const wrap = element("div", "config-options");
    wrap.setAttribute("role", "group");
    wrap.setAttribute("aria-labelledby", labelId);
    const entries = [
      ...options.map((value) => ({ value, legacy: false })),
      ...legacy.map((value) => ({ value, legacy: true })),
    ];
    entries.forEach(({ value, legacy: isLegacy }, index) => {
      const label = element("label", "config-check");
      const checkbox = document.createElement("input");
      checkbox.type = "checkbox";
      checkbox.name = field.key;
      checkbox.value = value;
      checkbox.id = `setting-${field.key}-${index}`;
      checkbox.checked = current.has(value);
      checkbox.addEventListener("change", () => {
        const checked = [...wrap.querySelectorAll("input:checked")].map((item) => item.value);
        commit(field.key, collectListSelection(options, legacy, checked));
      });
      label.append(checkbox, element("span", "", isLegacy ? `${value}（已保存的旧值）` : value));
      wrap.append(label);
    });
    row.append(wrap);
    return row;
  }

  function buildChoice(field) {
    const row = element("div", "config-item");
    const head = element("div", "config-item-head");
    const labelId = `setting-label-${field.key}`;
    const label = element("span", "config-item-label", fieldLabel(field));
    label.id = labelId;
    head.append(label);
    head.append(element("span", "config-item-key", field.key));
    row.append(head);
    const control = createSelect({
      id: `setting-${field.key}`,
      name: field.key,
      labelledBy: labelId,
      value: String(valueOf(field) ?? ""),
      options: normalizeChoiceOptions(
        field.options,
        String(field.value ?? ""),
        field.special === "select_provider",
      ),
      onChange: (next) => commit(field.key, next),
    });
    customControls.push(control);
    row.append(control);
    return row;
  }

  function buildNumber(field) {
    const row = element("div", "config-item");
    const head = element("div", "config-item-head");
    const labelId = `setting-label-${field.key}`;
    const label = element("span", "config-item-label", fieldLabel(field));
    label.id = labelId;
    head.append(label);
    head.append(element("span", "config-item-key", field.key));
    row.append(head);
    const input = element("input", "config-input");
    input.type = "number";
    input.id = `setting-${field.key}`;
    input.name = field.key;
    input.setAttribute("aria-labelledby", labelId);
    const slider = field.slider || {};
    if (slider.min !== undefined) input.min = slider.min;
    if (slider.max !== undefined) input.max = slider.max;
    input.step = slider.step ?? (field.type === "int" ? "1" : "any");
    input.value = invalid.has(field.key)
      ? String(invalid.get(field.key).raw ?? "")
      : String(valueOf(field) ?? "");
    if (invalid.has(field.key)) {
      input.classList.add("is-invalid");
      input.setAttribute("aria-invalid", "true");
    }
    input.addEventListener("input", () => {
      const result = parseNumberDraft(input.value, field);
      if (!result.valid) {
        setInvalid(field.key, result.message, input.value);
        return;
      }
      clearInvalid(field.key);
      commit(field.key, result.value);
    });
    const control = createNumberControl(input, fieldLabel(field));
    customControls.push(control);
    row.append(control);
    return row;
  }

  function buildText(field) {
    const isPrompt = field.key === "checkin_ai_greeting_prompt";
    const row = element("div", isPrompt ? "config-item config-item-long" : "config-item");
    const head = element("div", "config-item-head");
    const labelId = `setting-label-${field.key}`;
    const label = element("span", "config-item-label", fieldLabel(field));
    label.id = labelId;
    head.append(label);
    head.append(element("span", "config-item-key", field.key));
    row.append(head);
    const isText = field.type === "text";
    const input = document.createElement(isText ? "textarea" : "input");
    input.className = "config-input";
    input.id = `setting-${field.key}`;
    input.name = field.key;
    input.setAttribute("aria-labelledby", labelId);
    if (isText) input.rows = 4;
    else input.type = "text";
    input.value = String(valueOf(field) ?? "");
    input.addEventListener("input", () => commit(field.key, input.value));
    row.append(input);
    return row;
  }

  function buildField(field) {
    if (field.delegated) return buildDelegation(field);
    if (field.editable === false) return buildReadonly(field);
    if (field.type === "bool") return buildBool(field);
    if (field.type === "list" && Array.isArray(field.options) && field.options.length) {
      return buildList(field);
    }
    if (field.type === "string" && Array.isArray(field.options) && field.options.length) {
      return buildChoice(field);
    }
    if (field.type === "int" || field.type === "float") return buildNumber(field);
    return buildText(field);
  }

  function renderFields() {
    const group = currentVisibleGroups().find((item) => item.key === activeKey) || null;
    customControls = [];
    fieldsNode.replaceChildren();
    if (!group) {
      fieldsNode.append(element("div", "empty", "配置数据不可用，请重新载入。"));
      return;
    }
    const fields = filterSettingsFields(group.fields, query);
    if (!fields.length) {
      fieldsNode.append(element(
        "div",
        "empty",
        query.trim() ? `“${query.trim()}”在本分组没有匹配项` : "该分组没有可编辑项",
      ));
      return;
    }
    for (const field of fields) {
      const row = buildField(field);
      row.dataset.fieldKey = field.key;
      const error = element("p", "config-error");
      error.dataset.fieldError = "true";
      error.id = `setting-error-${field.key}`;
      error.setAttribute("role", "alert");
      if (invalid.has(field.key)) error.textContent = invalid.get(field.key).message;
      row.append(error);
      const describedBy = [error.id];
      if (field.hint) {
        const hint = element("p", "config-hint", field.hint);
        hint.id = `setting-hint-${field.key}`;
        row.append(hint);
        describedBy.push(hint.id);
      }
      if (field.warning) row.append(element("p", "config-warning", field.warning));
      const control = row.querySelector(".config-options")
        ?? row.querySelector("input:not([type=hidden]), textarea, .dd-trigger")
        ?? row.querySelector("button");
      control?.setAttribute("aria-describedby", describedBy.join(" "));
      const meta = element("div", "config-item-meta");
      const inputs = element("div", "config-item-control");
      for (const child of [...row.children]) {
        if (child.classList.contains("config-item-head") || child.classList.contains("config-hint")) {
          meta.append(child);
        } else {
          inputs.append(child);
        }
      }
      row.append(meta, inputs);
      fieldsNode.append(row);
    }
    for (const key of invalid.keys()) {
      const row = fieldsNode.querySelector(`[data-field-key="${CSS.escape(key)}"]`);
      const error = row?.querySelector("[data-field-error]");
      if (error) error.textContent = invalid.get(key).message;
    }
    // 保存/读取期间重建的控件也必须处于冻结状态，结束后统一恢复。
    if (busy) freezeControls();
  }

  function ensureMobileSelect() {
    if (!mobileSlot || mobileSelect) return;
    mobileSelect = createSelect({
      id: "settingsGroupPicker",
      labelledBy: "settingsGroupPickerLabel",
      value: activeKey,
      options: groups.map((group) => ({ value: group.key, label: group.label })),
      onChange: (next) => selectGroup(next, true),
    });
    mobileSlot.replaceChildren(mobileSelect);
    if (busy) mobileSelect.setDisabled(true);
  }

  function freezableControls() {
    return [
      ...form.querySelectorAll("input, textarea, button"),
      ...document.querySelectorAll(
        "#settingsDiscardBtn, #settingsReloadBtn, #settingsSaveBtn",
      ),
    ];
  }

  function freezeControls() {
    for (const control of freezableControls()) {
      if (!busyStates.has(control)) busyStates.set(control, control.disabled);
      control.disabled = true;
    }
    for (const control of customControls) control.setDisabled(true);
    mobileSelect?.setDisabled(true);
  }

  function setBusy(value) {
    busy = value;
    if (value) {
      freezeControls();
    } else {
      for (const [control, wasDisabled] of busyStates) {
        if (control.isConnected) control.disabled = wasDisabled;
      }
      busyStates.clear();
      for (const control of customControls) control.setDisabled(false);
      mobileSelect?.setDisabled(false);
    }
    form.setAttribute("aria-busy", String(value));
  }

  function load() {
    if (loadJob) return loadJob;
    if (busy) return Promise.reject(new Error("正在保存设置，请稍后再试。"));
    loadJob = readSettings().finally(() => { loadJob = null; });
    return loadJob;
  }

  async function readSettings() {
    loading = true;
    setBusy(true);
    status.textContent = "正在读取设置…";
    status.dataset.state = "busy";
    try {
      const snapshot = await bridge.apiGet("settings");
      if (snapshot?.success === false) throw new Error(snapshot.error || "设置读取失败");
      const nextGroups = snapshot?.groups;
      if (!Array.isArray(nextGroups) || !nextGroups.length || nextGroups.some(
        group => typeof group?.key !== "string" || !group.key || !Array.isArray(group.fields)
          || group.fields.some(field => typeof field?.key !== "string" || !field.key),
      )) throw new Error("设置数据异常，请重试。");
      groups = nextGroups;
      draft = {};
      invalid = new Map();
      const visibleGroups = currentVisibleGroups();
      if (!visibleGroups.some((group) => group.key === activeKey) && visibleGroups.length) {
        activeKey = visibleGroups[0].key;
      }
      loaded = true;
      saved = false;
      errorNotice = "";
      ensureMobileSelect();
      if (mobileSelect) {
        mobileSelect.setOptions(visibleGroups.map((group) => ({ value: group.key, label: group.label })));
        mobileSelect.value = activeKey;
      }
      renderNav();
      renderFields();
    } catch (error) {
      loaded = false;
      errorNotice = error?.message || "设置读取失败，请重试。";
      throw error;
    } finally {
      loading = false;
      setBusy(false);
      updateChrome();
    }
  }

  function focusFirstInvalid() {
    const key = visibleInvalidKeys()[0];
    if (!key) return;
    const group = currentVisibleGroups().find((item) => item.fields.some((f) => f.key === key)) || null;
    if (group) {
      query = "";
      if (searchInput) searchInput.value = "";
      pinned = true;
      activeKey = group.key;
      if (mobileSelect) mobileSelect.value = activeKey;
      renderFields();
      updateChrome();
    }
    const input = fieldsNode.querySelector(`[data-field-key="${CSS.escape(key)}"] input`);
    input?.focus();
    input?.scrollIntoView({ block: "center" });
  }

  async function save(event) {
    event?.preventDefault?.();
    if (busy) return;
    const activeInvalid = visibleInvalidKeys();
    if (activeInvalid.length) {
      status.textContent = `有 ${activeInvalid.length} 项数值需要修正`;
      focusFirstInvalid();
      return;
    }
    const patch = collectSettingsPatch(currentVisibleGroups(), draft);
    const count = patchCount(patch);
    if (!count) {
      status.textContent = "没有需要保存的修改";
      return;
    }
    saving = true;
    saved = false;
    errorNotice = "";
    setBusy(true);
    updateChrome();
    try {
      const result = await bridge.apiPost("settings/update", {
        groups: patch,
      });
      if (result?.success === false) throw new Error(result.error || "设置保存失败");
      for (const [groupKey, values] of Object.entries(result.values)) {
        const group = groupOf(groupKey);
        for (const [key, value] of Object.entries(values)) {
          const field = group?.fields.find((item) => item.key === key);
          if (field) field.value = value;
        }
      }
      draft = {};
      invalid = new Map();
      saved = true;
      renderFields();
      onSaved?.(result.values);
      notify("插件设置已保存");
    } catch (error) {
      errorNotice = `${error?.message || "设置保存失败"}；修改仍保留在页面中，可重试。`;
      notify(errorNotice, "error");
    } finally {
      saving = false;
      setBusy(false);
      updateChrome();
    }
  }

  async function discard() {
    if (busy) return;
    const activeInvalidCount = visibleInvalidKeys().length;
    // 无效数字也是未保存的编辑，不能因为不进补丁就静默丢弃。
    if (!changedCount() && !activeInvalidCount) return;
    const confirmed = await confirm({
      title: "放弃未保存的修改",
      message: activeInvalidCount
        ? "当前有未保存的修改和需要修正的数值，放弃后恢复为已保存的值。"
        : "当前配置有未保存的修改，放弃后恢复为已保存的值。",
      confirmLabel: "放弃修改",
    });
    if (!confirmed) return;
    draft = {};
    invalid = new Map();
    const visibleGroups = currentVisibleGroups();
    if (!visibleGroups.some((group) => group.key === activeKey) && visibleGroups.length) {
      activeKey = visibleGroups[0].key;
      if (mobileSelect) mobileSelect.value = activeKey;
    }
    saved = false;
    errorNotice = "";
    renderFields();
    updateChrome();
  }

  async function reload() {
    if (busy) return;
    if (changedCount() || visibleInvalidKeys().length) {
      const confirmed = await confirm({
        title: "重新载入设置",
        message: "重新载入会丢弃尚未保存的修改，继续吗？",
        confirmLabel: "重新载入",
      });
      if (!confirmed) return;
    }
    await load().catch(() => {});
  }

  function onSearch() {
    if (busy) return;
    query = searchInput?.value || "";
    pinned = false;
    errorNotice = "";
    if (query.trim()) activeKey = pickSearchGroup(currentVisibleGroups(), query, activeKey, false);
    if (mobileSelect && mobileSelect.value !== activeKey) mobileSelect.value = activeKey;
    renderNav();
    renderFields();
    updateChrome();
  }

  form.addEventListener("submit", save);
  searchInput?.addEventListener("input", onSearch);
  reloadButton.addEventListener("click", () => { reload(); });
  fixInvalidButton.addEventListener("click", focusFirstInvalid);
  const discardButton = byId("settingsDiscardBtn");
  discardButton?.addEventListener("click", () => { discard(); });
  fieldsNode.addEventListener("click", (event) => {
    const button = event.target.closest("[data-navigate]");
    if (button) navigate(button.dataset.navigate);
  });

  updateChrome();
  return { load };
}
