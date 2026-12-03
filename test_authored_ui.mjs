import {test} from 'node:test';
import assert from 'node:assert/strict';
import vm from 'node:vm';
import {webcrypto} from 'node:crypto';
import {readFileSync} from 'node:fs';

const html = readFileSync(new URL('./static/index.html', import.meta.url), 'utf8');
const section = (a, b) => html.slice(html.indexOf(a), html.indexOf(b));
const flush = () => new Promise(resolve => setImmediate(resolve));

test('desktop and mobile carry the selected draft reference; independent text does not', async () => {
  const requests = [];
  const c = vm.createContext({
    sendSupported: true, sendPending: false, telegramConnected: true, activeChatId: 7,
    latestContextVersion: 8, lastChatVersion: 8, lastRepliesSignature: 'drafts', chatRequestSeq: 1,
    crypto: webcrypto, replyTextareas: [{value: 'edited by user'}], mobileComposer: {value: ''},
    cardDraftRefs: ['opaque-server-ref'], mobileSource: null, contactDirty: true,
    sizeMobileDraft() {}, updateChatWarningState() {}, showToast() {},
    fetchChatDetails: async () => {}, platformName: 'Fixture',
    apiFetch(path, {body}) { requests.push(body); return Promise.reject(new Error('fixture')); },
  });
  vm.runInContext(section('      function chooseMobileReply', '      function syncMobileComposer'), c);
  vm.runInContext(section('      function sendReply(', '      // Clipboard Copy'), c);
  c.sendReply(0);
  await flush();
  assert.equal(requests[0].reply_index, 0);
  assert.equal(requests[0].draft_ref, 'opaque-server-ref');
  c.chooseMobileReply(0);
  c.latestContextVersion = 9;
  c.mobileComposer.value = 'edited after incoming';
  assert.equal(c.mobileSourceIndex(), null);
  c.sendReply(c.mobileSourceIndex(), c.mobileComposer);
  await flush();
  assert.equal(requests[1].reply_index, 0);
  assert.equal(requests[1].draft_ref, 'opaque-server-ref');
  assert.equal(requests[1].version, 9);
  c.mobileSource = null;
  c.sendReply(null, c.mobileComposer);
  assert.equal(requests[2].reply_index, null);
  assert.equal(requests[2].draft_ref, null);
});

test('proposals fill editable fields but do not save or overwrite edits made meanwhile', async () => {
  const elements = new Map();
  const requests = [];
  function element(id) {
    if (!elements.has(id)) elements.set(id, {
      value: '', addEventListener(name, fn) { this[name] = fn; },
    });
    return elements.get(id);
  }
  const c = vm.createContext({
    activeChatId: 1, chatRequestSeq: 2, document: {getElementById: element, querySelectorAll: () => []},
    window: {confirm: () => true},
    apiFetch(path, {method}) {
      return new Promise(resolve => requests.push({path, method, resolve}));
    },
  });
  vm.runInContext(section('      var contactKeys =', '      function selectChat('), c);
  c.contactLoaded = true;
  element('contact-propose').click();
  assert.equal(requests[0].path, '/api/chat/1/contact/propose');
  assert.equal(requests[0].method, 'POST');
  requests[0].resolve({facts: 'a', open_topics: 'b'});
  await flush();
  assert.equal(element('contact-facts').value, 'a');
  assert.equal(element('contact-open_topics').value, 'b');
  assert.equal(requests.length, 1);
  element('contact-propose').click();
  element('contact-facts').value = 'user edit';
  element('contact-fields').input();
  requests[1].resolve({facts: 'late', open_topics: 'late'});
  await flush();
  assert.equal(element('contact-facts').value, 'user edit');
});
