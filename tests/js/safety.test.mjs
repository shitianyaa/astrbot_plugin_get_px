import test from 'node:test';
import assert from 'node:assert/strict';
import {
  checkinBadgeInfo,
  checkinHintText,
  createGroupDraft,
  splitLines,
  validateGroupDraft,
} from '../../pages/pluginCenter/safety.mjs';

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

test('checkin badge and hint reflect global checkin switch state', () => {
  assert.deepEqual(checkinBadgeInfo({ checkin_enabled: true }, true), { label: '签到开启', muted: false });
  assert.deepEqual(checkinBadgeInfo({ checkin_enabled: false }, true), { label: '签到关闭', muted: true });
  assert.deepEqual(checkinBadgeInfo({ checkin_enabled: true }, false), { label: '签到 · 全局已关', muted: true });
  assert.deepEqual(checkinBadgeInfo({ checkin_enabled: false }, false), { label: '签到关闭', muted: true });
  assert.match(checkinHintText(false), /全局签到已关闭/);
  assert.match(checkinHintText(true), /默认开启/);
});
