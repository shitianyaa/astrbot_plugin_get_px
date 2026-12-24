import test from 'node:test';
import assert from 'node:assert/strict';
import { createGroupDraft, validateGroupDraft, splitLines, mountSafety } from '../../pages/pluginCenter/safety.mjs';
import {
  collectListSelection, collectSettingsPatch, collectVisibleSettingsPatch,
  matchesCondition, normalizeChoiceOptions, parseNumberDraft,
  visibleSettingsFields, visibleSettingsGroups,
} from '../../pages/pluginCenter/settings.mjs';
import { element, normalizeSelectOptions, stepOptionIndex } from '../../pages/pluginCenter/ui.mjs';

test('draft edits do not mutate saved rules and R18 is opt-in', () => {
  const saved = { group_id: 'a', name: '插画', sessions: ['bot:GroupMessage:1'], custom_terms: ['猫耳'] };
  const draft = createGroupDraft(saved);
  draft.sessions.push('bot:FriendMessage:2');
  draft.custom_terms.push('女仆');
  assert.equal(draft.allow_r18, false);
  assert.equal(draft.checkin_enabled, true);
  assert.equal(createGroupDraft({ ...saved, checkin_enabled: false }).checkin_enabled, false);
  assert.deepEqual(saved.sessions, ['bot:GroupMessage:1']);
  assert.deepEqual(saved.custom_terms, ['猫耳']);
  assert.deepEqual(splitLines(' 猫耳 \n\n猫耳\n女仆\r\n'), ['猫耳', '女仆']);
});

test('full sessions enforce single group ownership, allowing edits of their own group', () => {
  const groups = [{ group_id: 'a', sessions: ['bot:GroupMessage:1'] }];
  const draft = createGroupDraft({ group_id: 'a', name: '插画', sessions: ['bot:GroupMessage:1'] });
  assert.equal(validateGroupDraft(draft, groups), draft);
  assert.throws(() => validateGroupDraft({ ...draft, group_id: 'b' }, groups));
  assert.throws(() => validateGroupDraft({ ...draft, sessions: ['1'] }, groups));
  assert.throws(() => validateGroupDraft({ ...draft, name: '' }, groups));
  assert.doesNotThrow(() => validateGroupDraft({ ...draft, group_id: 'b', sessions: ['another:GroupMessage:1', 'bot:FriendMessage:1'] }, groups));
});

function installDocument(t) {
  const nodes = new Map();
  function node(tag) {
    return {
      tag, dataset: {}, value: '', listeners: {},
      classList: { add() {}, remove() {}, toggle() {} },
      addEventListener(type, handler) { this.listeners[type] = handler; },
      setAttribute() {}, append() {}, replaceChildren() {}, contains: () => false,
      querySelectorAll: () => [],
    };
  }
  const get = id => {
    if (!nodes.has(id)) nodes.set(id, node(id));
    return nodes.get(id);
  };
  const previous = globalThis.document;
  globalThis.document = {
    createElement: node, createElementNS: (_, tag) => node(tag),
    getElementById: get, querySelectorAll: () => [],
  };
  t.after(() => {
    if (previous === undefined) delete globalThis.document;
    else globalThis.document = previous;
  });
  return get;
}

test('保存关键词后忽略迟到的安全规则响应和错误', async t => {
  const get = installDocument(t);
  const pending = [];
  const changes = [];
  const safety = mountSafety({
    apiGet: () => new Promise((resolve, reject) => pending.push({ resolve, reject })),
    apiPost: async (endpoint, { term }) => {
      assert.equal(endpoint, 'content-safety/terms/add');
      return { global_safety_terms: [term] };
    },
    escapeHtml: String,
    onChange: value => changes.push([...value.global_safety_terms]),
  });
  const first = safety.reload();
  const second = safety.reload();
  get('termInput').value = '新词';
  await get('termForm').listeners.submit({ preventDefault() {} });
  pending[0].reject(new Error('过期错误'));
  pending[1].resolve({ global_safety_terms: ['旧词'], safety_groups: [] });
  assert.deepEqual(await Promise.all([first, second]), [null, null]);
  assert.deepEqual(changes, [['新词']]);
  assert.match(get('customTerms').innerHTML, /新词/);
});

test('element 通过纯文本保留标签字符及数值零', t => {
  installDocument(t);
  const title = element('strong', 'name', '<img>');
  assert.equal(title.tag, 'strong');
  assert.equal(title.className, 'name');
  assert.equal(title.textContent, '<img>');
  assert.equal(title.innerHTML, undefined);
  assert.equal(element('span', '', 0).textContent, 0);
});

test('选项按值去重，保留空选项、禁用标记和备用标签', () => {
  const options = normalizeSelectOptions([
    'Lolicon',
    { value: 'p1', label: '首选' },
    { value: '', label: '会话默认' },
    { value: 'p1', label: '重复项' },
    { value: 'p2', text: '备用模型', disabled: true },
    { label: '没有值' },
  ]);
  assert.deepEqual(options.map(item => item.value), ['Lolicon', 'p1', '', 'p2']);
  assert.deepEqual(options.map(item => item.label), ['Lolicon', '首选', '会话默认', '备用模型']);
  assert.equal(options.at(-1).disabled, true);
});

test('键盘导航在边界停留并支持首尾跳转', () => {
  for (const [from, key, expected] of [
    [0, 'ArrowUp', 0], [2, 'ArrowDown', 2], [1, 'ArrowDown', 2], [1, 'ArrowUp', 0],
    [1, 'Home', 0], [1, 'End', 2], [-1, 'ArrowDown', 0], [-1, 'ArrowUp', 2],
  ]) {
    assert.equal(stepOptionIndex(from, 3, key), expected);
  }
  assert.equal(stepOptionIndex(0, 0, 'ArrowDown'), -1);
});

test('a stored value missing from the list stays selectable without widening declared options', () => {
  const declared = ['Lolicon', 'Pixiv'];
  const options = normalizeChoiceOptions(declared, 'legacy-source');
  assert.deepEqual(declared, ['Lolicon', 'Pixiv']);
  assert.deepEqual(options.map((item) => item.value), ['legacy-source', 'Lolicon', 'Pixiv']);
});

test('numeric drafts reject empty text, non-integers and out-of-range values', () => {
  const field = { type: 'int', slider: { min: 0, max: 7 } };
  for (const input of ['', '  ', 'abc', '1.5', '8', '-1']) {
    assert.equal(parseNumberDraft(input, field).valid, false);
  }
  assert.deepEqual(parseNumberDraft('0', field), { valid: true, value: 0 });
  assert.deepEqual(parseNumberDraft('7', field), { valid: true, value: 7 });
});

test('numeric drafts enforce slider step relative to min with float tolerance', () => {
  const coins = { type: 'int', slider: { min: 0, max: 200, step: 5 } };
  assert.equal(parseNumberDraft('22', coins).valid, false);
  assert.deepEqual(parseNumberDraft('20', coins), { valid: true, value: 20 });
  assert.deepEqual(parseNumberDraft('25', coins), { valid: true, value: 25 });
  assert.deepEqual(parseNumberDraft('0', coins), { valid: true, value: 0 });

  const size = { type: 'float', slider: { min: 0, max: 25, step: 0.5 } };
  assert.deepEqual(parseNumberDraft('10.5', size), { valid: true, value: 10.5 });
  assert.equal(parseNumberDraft('10.25', size).valid, false);
  assert.equal(
    parseNumberDraft('0.30000000000000004', { type: 'float', slider: { min: 0, max: 1, step: 0.1 } }).valid,
    true,
  );

  const offset = { type: 'int', slider: { min: 1, max: 30, step: 2 } };
  assert.deepEqual(parseNumberDraft('7', offset), { valid: true, value: 7 });
  assert.equal(parseNumberDraft('8', offset).valid, false);

  const free = { type: 'float', slider: { min: 0, max: 1, step: 'any' } };
  assert.deepEqual(parseNumberDraft('0.123', free), { valid: true, value: 0.123 });
});

test('list selections keep declared order and append preserved legacy values', () => {
  assert.deepEqual(
    collectListSelection(['全部', '动画', '文学'], ['旧分类'], ['文学', '旧分类', '全部']),
    ['全部', '文学', '旧分类'],
  );
  assert.deepEqual(collectListSelection(['全部'], [], []), []);
});

test('条件联动控制同组字段、跨组可见性及最终补丁', () => {
  const enabled = { checkin_enabled: true };
  const groups = [
    { key: 'basic', fields: [
      { key: 'checkin_enabled', value: true },
      { key: 'mode', value: 'local', condition: enabled },
      { key: 'prompt', value: '', condition: { ...enabled, mode: 'ai' } },
    ] },
    { key: 'shop', condition: enabled, fields: [{ key: 'price', value: 100 }] },
  ];
  const off = { checkin_enabled: false, mode: 'ai', prompt: 'new', price: 300 };
  assert.equal(matchesCondition(enabled, off), false);
  const visible = visibleSettingsGroups(groups, off);
  assert.deepEqual(visible.map(g => g.key), ['basic']);
  assert.deepEqual(visible[0].fields.map(f => f.key), ['checkin_enabled']);
  assert.deepEqual(collectVisibleSettingsPatch(groups, off), { basic: { checkin_enabled: false } });
  const on = { ...off, ...enabled };
  assert.equal(visibleSettingsFields(groups[0].fields, on).length, 3);
  assert.deepEqual(collectVisibleSettingsPatch(groups, on), {
    basic: { mode: 'ai', prompt: 'new' }, shop: { price: 300 },
  });
});

test('补丁保留未知选项，跳过委托字段，并区分未修改和清空', () => {
  const groups = [{ key: 'basic', fields: [
    { key: 'prompt', type: 'text', value: 'old' },
    { key: 'list', type: 'list', options: ['a', 'b'], value: ['a', 'old'] },
    { key: 'terms', delegated: true, value: [] },
  ] }];
  const saved = structuredClone(groups);
  assert.deepEqual(collectSettingsPatch(groups, { list: ['old', 'a'] }), {});
  const patch = collectSettingsPatch(groups, { prompt: '', list: ['b', 'old'], terms: ['x'] });
  assert.deepEqual(patch, { basic: { prompt: '', list: ['b', 'old'] } });
  assert.deepEqual(groups, saved);
});
