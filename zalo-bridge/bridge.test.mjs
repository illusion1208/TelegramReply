import {test} from 'node:test';
import assert from 'node:assert/strict';
import {EventEmitter} from 'node:events';
import {DatabaseSync} from 'node:sqlite';
import {mkdtempSync, rmSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import {ThreadType} from 'zca-js';
import {createBridge} from './bridge.mjs';

test('Zalo recall only masks the exact target, including when it arrives after the recall', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'zalo-recall-test-'));
  const listener = new EventEmitter();
  listener.start = () => listener.emit('connected');
  listener.stop = () => {};
  const api = {listener, getOwnId: () => '42',
    fetchAccountInfo: async () => ({profile: {displayName: 'Fixture'}})};
  const bridge = createBridge({dataDir: dir, zaloFactory: () => ({loginQR: async () => api})});
  try {
    await new Promise(resolve => bridge.server.listen(0, '127.0.0.1', resolve));
    const url = 'http://127.0.0.1:' + bridge.server.address().port;
    await fetch(url + '/login', {method: 'POST', body: '{}'});
    assert.equal((await (await fetch(url + '/state')).json()).connected, true);
    const chat = '112233';
    const first = '9223372036854775801';
    const second = '9223372036854775802';
    const later = '9223372036854775803';
    function receive(id, text) {
      listener.emit('message', {type: ThreadType.User, threadId: chat, isSelf: false,
        data: {msgId: id, content: text, msgType: 'webchat', ts: Date.now(), dName: 'Fixture'}});
    }
    function recall(id) {
      listener.emit('undo', {threadId: chat, isGroup: false, data: {content: {globalMsgId: id}}});
    }
    async function events() { return (await (await fetch(url + '/events')).json()).events.map(row => row.message); }
    receive(first, 'First message');
    receive(second, 'Second message');
    recall(later);
    recall(undefined);
    recall(Number(first));
    recall(0);
    assert.deepEqual((await events()).map(m => [m.id, m.text]), [[first, 'First message'], [second, 'Second message']]);
    recall(second);
    receive(later, 'Late history');
    receive(second, 'Replay must not restore recalled text');
    const history = await events();
    assert.deepEqual(history.map(m => m.id), [first, second, second, later]);
    assert.deepEqual(history.map(m => m.is_text), [true, true, false, false]);
  } finally {
    await bridge.close();
    rmSync(dir, {recursive: true, force: true});
  }
});

test('legacy recall labels migrate once without treating them as confirmed', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'zalo-legacy-recall-test-'));
  let bridge;
  try {
    const db = new DatabaseSync(join(dir, 'bridge.sqlite'));
    db.exec(`CREATE TABLE revoked(chat_id TEXT,id TEXT,PRIMARY KEY(chat_id,id));
      CREATE TABLE messages(chat_id TEXT,id TEXT,out INTEGER,text TEXT,is_text INTEGER,ts INTEGER,
        PRIMARY KEY(chat_id,id));
      INSERT INTO messages VALUES ('123','456',0,'[Tin nhắn đã thu hồi / ngữ cảnh cần đồng bộ lại]',0,123);
      INSERT INTO revoked VALUES ('123','456');`);
    db.close();
    for (let attempt = 0; attempt < 2; attempt++) {
      bridge = createBridge({dataDir: dir});
      await new Promise(resolve => bridge.server.listen(0, '127.0.0.1', resolve));
      const response = await fetch('http://127.0.0.1:' + bridge.server.address().port + '/events');
      const {events} = await response.json();
      assert.equal(events.length, 1);
      assert.equal(events[0].message.text, '[Chưa xác minh được trạng thái tin nhắn]');
      assert.equal(events[0].message.out, false);
      assert.equal(events[0].message.is_text, false);
      await bridge.close();
      bridge = undefined;
    }
  } finally {
    await bridge?.close();
    rmSync(dir, {recursive: true, force: true});
  }
});
