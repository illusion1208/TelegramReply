import {test} from 'node:test';
import assert from 'node:assert/strict';
import vm from 'node:vm';
import {readFileSync} from 'node:fs';

const html = readFileSync(new URL('./static/index.html', import.meta.url), 'utf8');

test('mood is rendered above the three drafts as text and is cleared on the next snapshot', () => {
  assert.ok(html.indexOf('id="reply-mood"') > 0);
  assert.ok(html.indexOf('id="reply-mood"') < html.indexOf('id="reply-textarea-1"'));
  const box = {textContent: '', classList: {toggle(name, hidden) { box.hidden = hidden; }}};
  const context = vm.createContext({document: {getElementById: () => box}});
  vm.runInContext(html.slice(html.indexOf('      function renderMood('), html.indexOf('      function clearChatReader(')), context);
  context.renderMood({guess: '<img>', signals: 'tín hiệu cụ thể', confidence: 'thấp'});
  assert.equal(box.hidden, false);
  assert.match(box.textContent, /<img>/);
  assert.equal(box.innerHTML, undefined);
  context.renderMood(null);
  assert.equal(box.hidden, true);
  assert.equal(box.textContent, '');
  assert.ok(html.includes('renderMood(chatData.mood)'));
  assert.ok(html.includes('renderMood(null)'));
});

test('an older concurrent chat read cannot restore the note after a newer read clears it', async () => {
  const pending = [], observed = [], fields = [{value: ''}, {value: ''}, {value: ''}];
  const c = vm.createContext({
    isThreadsInbox: false, replyRequestEpoch: 0, chatRequestSeq: 1, activeChatId: 7,
    chatSnapshotRequest: 0, chatSnapshotApplied: 0, latestContextVersion: null,
    activeChatStatusBadge: {}, messageItems: {firstChild: true}, chatMessagesStream: {},
    renderMessages() {}, acknowledgeRead() {}, renderMood(note) { observed.push(note); },
    singleRewrite: null, replyTextareas: fields, replyTextarea1: fields[0], replyTextarea2: fields[1],
    replyTextarea3: fields[2], lastChatVersion: null, lastRepliesSignature: '', cardDraftRefs: [],
    document: {getElementById: () => ({classList: {toggle() {}}})},
    apiFetch() { return new Promise(resolve => pending.push(resolve)); }, updateChatWarningState() {},
  });
  vm.runInContext(html.slice(html.indexOf('      function fetchChatDetails('), html.indexOf('      function acknowledgeRead(')), c);
  const old = c.fetchChatDetails(7, 1), fresh = c.fetchChatDetails(7, 1);
  pending[1]({version: 12, replies: [], mood: null});
  await fresh;
  pending[0]({version: 11, replies: ['old'], mood: {guess: 'old'}});
  await old;
  assert.deepEqual(observed, [null]);
  assert.equal(c.latestContextVersion, 12);
});
