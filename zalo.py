"""Personal Zalo connector using the internal HTTP/WebSocket bridge (no browser)."""
import asyncio
from contextlib import closing
from contextvars import ContextVar
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import time
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, build_opener, ProxyHandler

from fastapi import HTTPException
from core import CONTEXT_LIMIT, STYLE_MAX_CHARS, STYLE_SCAN_LIMIT
from ai import MAX_IMAGE_BYTES
from server import Engine, SendNotAttempted


def safe_media(value):
    if not isinstance(value, dict) or value.get('kind') not in ('image', 'sticker'):
        return None
    url = value.get('url')
    if not isinstance(url, str) or len(url) > 4096 or any(ord(c) < 33 for c in url):
        return None
    try:
        parsed = urlsplit(url)
        host = parsed.hostname or ''
        if (parsed.scheme != 'https' or parsed.username or parsed.password or parsed.port not in (None,443)
                or not (host == 'zalo-api.zadn.vn' or any(host == suffix or host.endswith('.'+suffix) for suffix in ('zdn.vn','zaloapp.com')))):
            return None
    except ValueError:
        return None
    return {'kind': value['kind'], 'url': url}


class Bridge:
    def __init__(self, url):
        self.url = url.rstrip('/')

    async def call(self, method, path, body=None):
        def request():
            data = None if body is None else json.dumps(body).encode()
            req = Request(self.url + path, data=data, method=method,
                          headers={'Content-Type': 'application/json'})
            try:
                with build_opener(ProxyHandler({})).open(req, timeout=20) as response:
                    raw = response.read(2_000_001)
                if len(raw) > 2_000_000:
                    raise ValueError('Bridge response too large')
                return json.loads(raw)
            except HTTPError as exc:
                safe = {409: 'Hội thoại hoặc lần gửi trước đã thay đổi. Kiểm tra lại trước khi gửi.',
                        503: 'Zalo chưa kết nối. Mở mục Zalo để kiểm tra phiên đăng nhập.',
                        400: 'Yêu cầu Zalo không hợp lệ.'}
                try:
                    rejected = json.loads(exc.read(4096)).get('not_sent') is True
                except Exception:
                    rejected = False
                error_type = SendNotAttempted if rejected and exc.code in (409,503) else HTTPException
                raise error_type(exc.code if exc.code in safe else 502,
                                    safe.get(exc.code, 'Zalo chưa xác nhận kết quả. App không tự gửi lại.')) from None
        return await asyncio.to_thread(request)


class ZaloClient:
    def __init__(self, engine):
        self.engine = engine

    def is_connected(self):
        return self.engine.connected

    async def disconnect(self):
        # The independent bridge owns the persistent Zalo connection.
        pass

    async def get_messages(self, chat_id, limit=CONTEXT_LIMIT):
        with closing(sqlite3.connect(self.engine.send_db)) as db:
            rows = db.execute('SELECT id, outgoing, text, is_text, timestamp_ms, media FROM zalo_messages '
                              'WHERE chat_id=? AND deleted=0 ORDER BY COALESCE(timestamp_ms,0) DESC,id DESC LIMIT ?',
                              (chat_id, limit)).fetchall()
        return [SimpleNamespace(id=r[0], out=bool(r[1]), raw_text=r[2] if r[3] else None, display_text=r[2],
                                media=safe_media(json.loads(r[5])) if r[5] else None,
                                date=datetime.fromtimestamp(r[4]/1000, timezone.utc) if r[4] else None)
                for r in rows]

    async def send_message(self, chat_id, text, **kwargs):
        request_id, expected, connection = self.engine.send_context.get()
        result = await self.engine.bridge.call('POST', '/send', {
            'chat_id': self.engine.external_chat(chat_id), 'text': text,
            'request_id': request_id, 'expected_last_id': expected, 'expected_connection_id': connection})
        external_id = result.get('message_id')
        if not result.get('ok') or not isinstance(external_id, str) or not external_id:
            raise ValueError('Unconfirmed Zalo receipt')
        self.engine.store_message(chat_id, {'id': external_id, 'out': True, 'text': text,
                                           'is_text': True, 'timestamp_ms': int(time.time()*1000), 'source':'live'})
        with closing(sqlite3.connect(self.engine.send_db)) as db:
            row = db.execute('SELECT id FROM zalo_messages WHERE chat_id=? AND external_id=?',
                             (chat_id, external_id)).fetchone()
        return SimpleNamespace(id=row[0])


class ZaloEngine(Engine):
    block_uncertain_target = True

    def __init__(self, data_dir, proxy_url, proxy_key, bridge_url='http://zalo-api:8792', bridge=None):
        super().__init__(Path(data_dir), proxy_url, proxy_key, 0, '')
        self.bridge = bridge or Bridge(bridge_url)
        self.client = ZaloClient(self)
        self.bridge_state = {}
        self.sync_lock = asyncio.Lock()
        self.send_context = ContextVar('zalo_send')
        self.bootstrapped = False
        self.live_incoming = {}
        with closing(sqlite3.connect(self.send_db)) as db, db:
            db.execute('CREATE TABLE IF NOT EXISTS zalo_meta (key TEXT PRIMARY KEY,value TEXT)')
            db.execute('CREATE TABLE IF NOT EXISTS zalo_chats (id INTEGER PRIMARY KEY AUTOINCREMENT,external_id TEXT UNIQUE,name TEXT)')
            db.execute('CREATE TABLE IF NOT EXISTS zalo_messages (id INTEGER PRIMARY KEY AUTOINCREMENT,chat_id INTEGER,'
                       'external_id TEXT,outgoing INTEGER,text TEXT,is_text INTEGER,timestamp_ms INTEGER,deleted INTEGER DEFAULT 0,'
                       'UNIQUE(chat_id,external_id))')
            if 'media' not in {row[1] for row in db.execute('PRAGMA table_info(zalo_messages)')}:
                db.execute("ALTER TABLE zalo_messages ADD COLUMN media TEXT NOT NULL DEFAULT ''")
            db.execute('CREATE INDEX IF NOT EXISTS zalo_messages_recent ON zalo_messages '
                       '(chat_id, COALESCE(timestamp_ms,0) DESC, id DESC) WHERE deleted=0')
            chats = db.execute('SELECT external_id,id,name FROM zalo_chats').fetchall()
            self.chats = {chat_id: name for _, chat_id, name in chats}
            self.chat_ids_by_external = {external_id: chat_id for external_id, chat_id, _ in chats}
            self.chat_activity = {cid: stamp/1000 for cid,stamp in db.execute('SELECT chat_id,MAX(timestamp_ms) FROM zalo_messages GROUP BY chat_id') if stamp}

    async def refresh_for_view(self, chat_id):
        # The sync worker keeps the local inbox current without blocking a chat open.
        return await super().refresh(chat_id)

    async def refresh(self, chat_id):
        await self.sync()
        return await self.refresh_for_view(chat_id)

    async def style_history(self, chat_id):
        with closing(sqlite3.connect(self.send_db)) as db:
            rows = db.execute(
                "SELECT id,text FROM zalo_messages WHERE chat_id=? AND outgoing=1 AND deleted=0 "
                "AND is_text=1 AND media='' AND length(trim(text)) BETWEEN 1 AND ? "
                "ORDER BY COALESCE(timestamp_ms,0) DESC,id DESC LIMIT ?",
                (chat_id, STYLE_MAX_CHARS, STYLE_SCAN_LIMIT)).fetchall()
        return [{'id': mid, 'out': True, 'text': text} for mid, text in rows]

    def external_chat(self, chat_id):
        with closing(sqlite3.connect(self.send_db)) as db:
            row = db.execute('SELECT external_id FROM zalo_chats WHERE id=?', (chat_id,)).fetchone()
        if not row:
            raise HTTPException(404, 'Không có hội thoại Zalo này')
        return row[0]

    def map_chat(self, external_id, name=''):
        name = name.strip()[:150] if isinstance(name, str) else ''
        if name == 'Người dùng Zalo':
            name = ''
        if not isinstance(external_id, str) or not external_id or len(external_id) > 128:
            raise ValueError('Invalid Zalo chat ID')
        chat_id = self.chat_ids_by_external.get(external_id)
        if chat_id is not None and (not name or name == self.chats.get(chat_id)):
            return chat_id
        with closing(sqlite3.connect(self.send_db)) as db, db:
            db.execute('INSERT OR IGNORE INTO zalo_chats(external_id,name) VALUES (?,?)', (external_id, name or 'Người dùng Zalo'))
            if name:
                db.execute('UPDATE zalo_chats SET name=? WHERE external_id=?', (str(name)[:150], external_id))
            row = db.execute('SELECT id,name FROM zalo_chats WHERE external_id=?', (external_id,)).fetchone()
        self.chats[row[0]] = row[1]
        self.chat_ids_by_external[external_id] = row[0]
        return row[0]

    def store_message(self, chat_id, message):
        external = message.get('id')
        if not isinstance(external, str) or not external or len(external) > 150 or type(message.get('out')) is not bool:
            raise ValueError('Invalid Zalo message')
        stamp = message.get('timestamp_ms')
        if type(stamp) not in (int, float) or not 946684800000 <= stamp <= (time.time()+300)*1000:
            stamp = None
        is_text = message.get('is_text') is True
        media = safe_media(message.get('media')) if not is_text else None
        removed = {'[Tin nhắn đã thu hồi / ngữ cảnh cần đồng bộ lại]',
                   '[Tin nhắn đã thu hồi]', '[Chưa xác minh được trạng thái tin nhắn]'}
        labels = removed | {'[Ảnh]', '[Sticker]', '[Tin nhắn thoại]', '[Nội dung chưa hỗ trợ]'}
        text = str(message.get('text', ''))[:8000] if is_text else message.get('text') if isinstance(message.get('text'), str) and message.get('text') in labels else '[Nội dung chưa hỗ trợ]'
        if text in removed:
            media = None
        encoded_media = json.dumps(media) if media else ''
        with closing(sqlite3.connect(self.send_db)) as db, db:
            prior = db.execute('SELECT id FROM zalo_messages WHERE chat_id=? AND external_id=?', (chat_id, external)).fetchone()
            db.execute('INSERT INTO zalo_messages(chat_id,external_id,outgoing,text,is_text,timestamp_ms,media) VALUES (?,?,?,?,?,?,?) '
                       'ON CONFLICT(chat_id,external_id) DO UPDATE SET outgoing=excluded.outgoing,text=excluded.text,'
                       'is_text=excluded.is_text,timestamp_ms=COALESCE(excluded.timestamp_ms,zalo_messages.timestamp_ms),media=excluded.media',
                       (chat_id, external, message['out'], text, is_text, stamp, encoded_media))
            row = db.execute('SELECT id FROM zalo_messages WHERE chat_id=? AND external_id=?', (chat_id, external)).fetchone()
            if not message['out'] and message.get('source') == 'live' and chat_id not in self.hidden_chats:
                db.execute('INSERT OR IGNORE INTO unread_messages SELECT ?,? WHERE ? > COALESCE((SELECT through_id FROM chat_reads WHERE chat_id=?),0)', (chat_id,row[0],row[0],chat_id))
                if prior is None:
                    # Only sends made before this message can count as answered by it.
                    arrived = stamp / 1000 if stamp is not None else time.time()
                    self.mark_last_send(db, chat_id, arrived)
        if message['out']:
            self.style_cache.pop(chat_id, None)
        if stamp is not None:
            self.chat_activity[chat_id] = max(self.chat_activity.get(chat_id,0), stamp/1000)
        return row[0], prior is None

    async def load_image(self, chat_id, message):
        media = self.media_for_message(chat_id, message['id'])
        if not media:
            return None
        from media_preview import download_preview
        content, kind = await asyncio.to_thread(download_preview, media['url'])
        if kind not in ('image/png', 'image/jpeg', 'image/webp') or len(content) > MAX_IMAGE_BYTES:
            return None
        return {'mime': kind, 'data': content}

    def media_for_message(self, chat_id, message_id):
        if chat_id in self.hidden_chats:
            return None
        with closing(sqlite3.connect(self.send_db)) as db:
            row = db.execute('SELECT media FROM zalo_messages WHERE chat_id=? AND id=? AND deleted=0', (chat_id,message_id)).fetchone()
        return safe_media(json.loads(row[0])) if row and row[0] else None

    async def sync(self):
        async with self.sync_lock:
            state = await self.bridge.call('GET', '/state')
            owner = state.get('owner_uid')
            with closing(sqlite3.connect(self.send_db)) as db, db:
                stored = db.execute("SELECT value FROM zalo_meta WHERE key='owner'").fetchone()
                if owner and (not isinstance(owner, str) or (stored and stored[0] != owner)):
                    self.connected = False
                    self.error = 'Tài khoản Zalo khác chủ dữ liệu đã lưu. Chưa kết nối để tránh trộn hội thoại.'
                    raise HTTPException(409, self.error)
                if owner:
                    db.execute("INSERT OR IGNORE INTO zalo_meta VALUES ('owner',?)", (owner,))
                row = db.execute("SELECT value FROM zalo_meta WHERE key='cursor'").fetchone()
                cursor = int(row[0]) if row else 0
            was_connected = self.connected and self.bridge_state.get('connection_id') == state.get('connection_id')
            self.connected = bool(state.get('connected')) and bool(owner)
            self.account = str(state.get('account') or self.account)[:150]
            self.bridge_state = state
            self.error = str(state.get('error') or '')[:300]
            if not self.connected or not was_connected:
                self.live_incoming.clear()
            allow_live = self.bootstrapped and was_connected and self.connected
            for chat in state.get('chats', []):
                self.map_chat(chat['id'], chat.get('name', ''))
            # Cursor is durable; batches can replay safely after a process interruption.
            for _ in range(50):
                result = await self.bridge.call('GET', '/events?' + urlencode({'after':cursor,'limit':200}))
                for event in result['events']:
                    if event['seq'] <= cursor:
                        continue
                    chat_id = self.map_chat(event['chat_id'])
                    message = event['message']
                    ordinal, fresh = self.store_message(chat_id, message)
                    stamp = message.get('timestamp_ms')
                    if message.get('source') == 'recall' or message['out'] or (not fresh and message.get('is_text') is not True):
                        self.live_incoming.pop(chat_id, None)
                    elif (allow_live and fresh and message.get('source') == 'live' and message.get('is_text') is True
                          and type(stamp) in (int,float) and 0 <= time.time()-stamp/1000 <= 120):
                        self.live_incoming[chat_id] = ordinal
                    else:
                        # History/replay must never trigger an automatic send, including after restart.
                        with closing(sqlite3.connect(self.send_db)) as db, db:
                            db.execute('INSERT INTO auto_seen VALUES (?,?) ON CONFLICT(chat_id) DO UPDATE '
                                       'SET message_id=MAX(message_id,excluded.message_id)', (chat_id,ordinal))
                    cursor = event['seq']
                    with closing(sqlite3.connect(self.send_db)) as db, db:
                        db.execute("INSERT INTO zalo_meta VALUES ('cursor',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (str(cursor),))
                if not result.get('more'):
                    self.bootstrapped = True
                    break

    def public_state(self):
        state = super().public_state()
        qr = self.bridge_state.get('qr_image') or ''
        if not isinstance(qr,str) or not qr.startswith('data:image/png;base64,') or len(qr) > 500000:
            qr = ''
        return {**state, 'platform':'zalo', 'send_supported':True,
                'connection_status': self.bridge_state.get('status', 'connecting'), 'qr_image':qr,
                'last_close_code':self.bridge_state.get('last_close_code'),
                'phone_sync':self.bridge_state.get('phone_sync',{}),
                'phone_sync_ready':self.connected and self.bridge_state.get('phone_sync_ready') is True,
                'history_status':self.bridge_state.get('history_status','idle'),
                'history_received':self.bridge_state.get('history_received',0),
                'history_note':'Tin cũ hiển thị theo dữ liệu Zalo trả về; có thể không đầy đủ. Ảnh/sticker được hiển thị khi Zalo cung cấp liên kết và được đưa cho AI xem khi bật trong Cài đặt; âm thanh và E2EE chưa hỗ trợ.'}

    async def start_phone_sync(self, options=None):
        try:
            return await self.bridge.call('POST', '/sync-phone', options or {})
        except HTTPException as exc:
            raise HTTPException(exc.status_code, 'Chưa bắt đầu được đồng bộ. Kiểm tra kết nối Zalo rồi thử lại.') from None
        except (OSError, ValueError):
            raise HTTPException(503, 'Chưa liên lạc được với cầu nối Zalo. Thử lại sau.') from None

    async def start_login(self):
        await self.bridge.call('POST', '/login', {})
        return {'ok':True}

    async def auto_reply(self, chat_id):
        messages = self.chat_state(chat_id)['messages']
        if not messages or self.live_incoming.get(chat_id) != messages[-1]['id']:
            return
        await super().auto_reply(chat_id)

    async def send(self, chat_id, request, automatic=False):
        await self.sync()
        with closing(sqlite3.connect(self.send_db)) as db:
            last = db.execute('SELECT external_id,id FROM zalo_messages WHERE chat_id=? AND deleted=0 '
                              'ORDER BY COALESCE(timestamp_ms,0) DESC,id DESC LIMIT 1', (chat_id,)).fetchone()
        if automatic and (not last or self.live_incoming.get(chat_id) != last[1]):
            raise HTTPException(409, 'Phiên hoặc ngữ cảnh đã thay đổi; đã dừng Tự chat.')
        token = self.send_context.set((request.request_id, last[0] if last else '', self.bridge_state.get('connection_id')))
        try:
            return await super().send(chat_id, request, automatic)
        except HTTPException as exc:
            detail = str(exc.detail).replace('Telegram', 'Zalo')
            raise HTTPException(exc.status_code, detail) from None
        finally:
            self.send_context.reset(token)

    async def run(self):
        while not self.stopping:
            try:
                await self.sync()
                if self.connected:
                    for chat_id in list(self.config.watched):
                        if chat_id in self.chats:
                            changed = await self.refresh_for_view(chat_id)
                            if changed or self.followup_due(chat_id) or time.monotonic() >= self.retry_chats.get(chat_id,float('inf')) or self.needs_suggestion(chat_id):
                                self.schedule(chat_id)
            except asyncio.CancelledError:
                raise
            except Exception:
                self.connected = False
                self.live_incoming.clear()
                self.error = self.error or 'Chưa kết nối được API Zalo. App đang tự thử lại.'
            await asyncio.sleep(3)
