import asyncio
from collections import deque
from contextlib import asynccontextmanager, closing
import json
import os
import re
from pathlib import Path
import hashlib
import hmac
import sqlite3
import secrets
import time
from uuid import NAMESPACE_URL, uuid5
from urllib.parse import urlsplit
from typing import Literal

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, Response, RedirectResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from starlette.middleware.trustedhost import TrustedHostMiddleware
from telethon import TelegramClient, events
from telethon.errors import FloodWaitError

from ai import MAX_IMAGE_BYTES, ImagesRejected, request_contact_memory, request_models, request_replies
from core import (CONTEXT_LIMIT, EDIT_EXAMPLE_LIMIT, HOLD_GOAL_STAGES, HUMAN_SOURCES, IMAGE_KINDS,
                  MAX_IMAGES, PUBLIC_REPLY_COUNT, REPLY_COUNT, STYLE_LIMIT, STYLE_MAX_CHARS, STYLE_SCAN_LIMIT, STYLES, local_now)


AUTO_QUIET_SECONDS = 15
AUTO_CANCEL_SECONDS = 3
STATS_DAYS = 30
OWN_VOICE_ENOUGH = 15
AUTO_MIN_SCORE = 75


class ManualRequest(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    model: str = Field(default='gemini-3.8-flash', min_length=1, max_length=150)
    backup_model: str = Field(default='', max_length=150)
    style: str = 'natural'
    styles: list[str] = Field(default_factory=list, max_length=6)
    intent: str = Field(default='', max_length=500)

    @model_validator(mode='after')
    def validate_choices(self):
        if self.style not in STYLES or any(s not in STYLES for s in self.styles):
            raise ValueError('Phong cách không hợp lệ')
        self.styles = list(dict.fromkeys(self.styles or [self.style]))
        self.style = self.styles[0]
        if self.backup_model == self.model:
            raise ValueError('Model dự phòng phải khác model chính')
        return self


class Settings(ManualRequest):
    global_ai: bool = False
    enabled: bool = True
    vision: bool = False
    watched: list[int] = Field(default_factory=list, max_length=30)
    auto_chats: list[int] = Field(default_factory=list, max_length=30)

    @model_validator(mode='after')
    def auto_scope(self):
        if any(c not in self.watched for c in self.auto_chats):
            raise ValueError('Chat tự trả lời phải nằm trong danh sách theo dõi')
        return self


class RewriteRequest(ManualRequest):
    version: int = Field(ge=0)
    previous: list[str] = Field(min_length=1, max_length=REPLY_COUNT)
    reply_index: int | None = Field(default=None, ge=0, le=REPLY_COUNT - 1)
    action: Literal['', 'natural', 'shorter', 'direct', 'tease'] = ''

    @model_validator(mode='after')
    def selected_reply_valid(self):
        if self.action and self.reply_index is None:
            raise ValueError('Chỉnh nhanh cần chọn một gợi ý')
        if self.reply_index is not None and (len(self.previous) < PUBLIC_REPLY_COUNT or self.reply_index >= len(self.previous)):
            raise ValueError('Tạo lại từng ô cần đủ các bản nháp hiện tại')
        return self

    @field_validator('previous')
    @classmethod
    def drafts_valid(cls, value):
        if any(not text.strip() or len(text) > 2000 for text in value):
            raise ValueError('Mỗi gợi ý cũ cần 1–2000 ký tự')
        return value


class SendRequest(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    text: str = Field(min_length=1, max_length=2000)
    version: int = Field(ge=0)
    reply_index: int | None = Field(default=None, ge=0, le=REPLY_COUNT - 1)
    draft_ref: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}:[0-9a-f]{64}$")
    request_id: str = Field(pattern=r'^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$')

    @field_validator('text')
    @classmethod
    def text_valid(cls, value):
        if not value.strip():
            raise ValueError('Tin nhắn không được để trống')
        return value


class ContactProfile(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    self_pronoun: str = Field(default='', max_length=40)
    other_pronoun: str = Field(default='', max_length=40)
    relationship: str = Field(default='', max_length=200)
    facts: str = Field(default='', max_length=1500)
    open_topics: str = Field(default='', max_length=1500)
    goal: str = Field(default='', max_length=300)
    learn_edits: bool = True


class PhoneSyncRequest(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    days: int = 7

    @field_validator('days')
    @classmethod
    def allowed_days(cls, value):
        if value not in (7, 30, 90):
            raise ValueError('Chỉ chọn 7, 30 hoặc 90 ngày')
        return value


class SendNotAttempted(HTTPException):
    """The connector proved rejection happened before any network send."""


class Engine:
    def __init__(self, data_dir, proxy_url, proxy_key, api_id, api_hash):
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.config_path = self.data_dir / 'config.json'
        self.config = Settings()
        self.error = ''
        if self.config_path.exists():
            try:
                self.config = Settings.model_validate_json(self.config_path.read_text('utf-8'))
            except (ValueError, OSError):
                self.config.enabled = False
                self.error = 'Cấu hình đã lưu không đọc được. AI đang tắt; hãy lưu lại cấu hình.'
        self.proxy_url, self.proxy_key = proxy_url, proxy_key
        self.api_id, self.api_hash = api_id, api_hash
        self.client = None
        self.connected = False
        self.account = ''
        self.chats = {}
        self.chat_activity = {}
        self.models = []
        self.states = {}
        self.version_base = secrets.randbits(48)
        self.jobs = {}
        self.pending = set()
        self.locks = {}
        self.semaphore = asyncio.Semaphore(1)
        self.calls = deque()
        self.last_call = {}
        self.worker = None
        self.stopping = False
        self.retry_after = 0
        self.retry_chats = {}
        self.settings_revision = 0
        self.send_lock = asyncio.Lock()
        self.sending = set()
        self.style_cache = {}
        self.draft_key = secrets.token_bytes(32)
        self.send_db = self.data_dir / 'send.sqlite'
        with closing(sqlite3.connect(self.send_db)) as db, db:
            db.execute('CREATE TABLE IF NOT EXISTS sends (request_id TEXT PRIMARY KEY, chat_id INTEGER, text_hash TEXT, message_id INTEGER)')
            # Keep the existing sends schema readable and writable by the previous release.
            db.execute('CREATE TABLE IF NOT EXISTS send_sources (request_id TEXT PRIMARY KEY, source TEXT NOT NULL)')
            db.execute('CREATE INDEX IF NOT EXISTS sends_chat_receipt ON sends(chat_id,message_id)')
            db.execute('CREATE TABLE IF NOT EXISTS auto_seen (chat_id INTEGER PRIMARY KEY, message_id INTEGER)')
            db.execute('CREATE TABLE IF NOT EXISTS auto_attempts (request_id TEXT PRIMARY KEY, chat_id INTEGER, created REAL)')
            db.execute('CREATE TABLE IF NOT EXISTS idle_suggestions '
                       '(chat_id INTEGER PRIMARY KEY, fingerprint TEXT, activity_at REAL, suggested INTEGER DEFAULT 0, drafts TEXT)')
            self.chat_activity = dict(db.execute('SELECT chat_id,activity_at FROM idle_suggestions'))
            db.execute('CREATE TABLE IF NOT EXISTS hidden_chats (chat_id INTEGER PRIMARY KEY)')
            self.hidden_chats = {row[0] for row in db.execute('SELECT chat_id FROM hidden_chats')}
            db.execute('CREATE TABLE IF NOT EXISTS unread_messages (chat_id INTEGER, message_id INTEGER, PRIMARY KEY(chat_id,message_id))')
            db.execute('CREATE TABLE IF NOT EXISTS chat_reads (chat_id INTEGER PRIMARY KEY, through_id INTEGER NOT NULL)')
            db.execute('CREATE TABLE IF NOT EXISTS contact_profiles (chat_id INTEGER PRIMARY KEY, data TEXT NOT NULL)')
            db.execute('CREATE TABLE IF NOT EXISTS learned_edits (id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER NOT NULL, original TEXT NOT NULL, edited TEXT NOT NULL, created REAL NOT NULL)')
            # Which draft was sent and whether the other side answered; feeds habits and statistics.
            db.execute('CREATE TABLE IF NOT EXISTS send_choices (request_id TEXT PRIMARY KEY, chat_id INTEGER NOT NULL, '
                       'slot INTEGER, best_slot INTEGER, source TEXT NOT NULL, kind TEXT NOT NULL, created REAL NOT NULL, answered_at REAL)')
            db.execute('CREATE INDEX IF NOT EXISTS send_choices_chat ON send_choices(chat_id, created)')
            db.execute('CREATE TABLE IF NOT EXISTS goal_progress (chat_id INTEGER PRIMARY KEY, goal_hash TEXT NOT NULL, data TEXT NOT NULL, updated REAL NOT NULL)')
        os.chmod(self.send_db, 0o600)
        self.voice_traits = {}
        self.no_vision_models = set()

    def chat_state(self, chat_id):
        return self.states.setdefault(chat_id, {'id': chat_id, 'version': self.version_base, 'messages': [],
                                               'replies': [], 'status': 'Chưa tải hội thoại', 'used_model': ''})

    def invalidate(self, chat_id):
        state = self.chat_state(chat_id)
        state['version'] += 1
        state['replies'] = []
        state['source_replies'] = []
        state['mood'] = None
        state['best'] = None
        state['scores'] = None
        state['should_reply'] = None
        state['read'] = None
        state['directions'] = []
        state['goal'] = None
        state.pop('auto_hold_reason', None)
        state['reply_kind'] = 'reply'
        state['status'] = 'Ngữ cảnh thay đổi; đang cập nhật'

    def notification(self, chat_id):
        with closing(sqlite3.connect(self.send_db)) as db:
            count, through = db.execute('SELECT COUNT(*),COALESCE(MAX(message_id),0) FROM unread_messages WHERE chat_id=?', (chat_id,)).fetchone()
        return {'unread_count': count, 'unread_through': through}

    def incoming_notification(self, chat_id, message_id):
        if chat_id not in self.chats or chat_id in self.hidden_chats or type(message_id) is not int or message_id <= 0:
            return
        with closing(sqlite3.connect(self.send_db)) as db, db:
            read = db.execute('SELECT through_id FROM chat_reads WHERE chat_id=?', (chat_id,)).fetchone()
            if not read or message_id > read[0]:
                db.execute('INSERT OR IGNORE INTO unread_messages VALUES (?,?)', (chat_id,message_id))

    def mark_read(self, chat_id, through):
        # Acknowledge only messages actually included in the displayed snapshot.
        with closing(sqlite3.connect(self.send_db)) as db, db:
            maximum = db.execute('SELECT COALESCE(MAX(message_id),0) FROM unread_messages WHERE chat_id=?', (chat_id,)).fetchone()[0]
            through = min(through, maximum)
            if through > 0:
                db.execute('INSERT INTO chat_reads VALUES (?,?) ON CONFLICT(chat_id) DO UPDATE SET through_id=MAX(through_id,excluded.through_id)', (chat_id,through))
                db.execute('DELETE FROM unread_messages WHERE chat_id=? AND message_id<=?', (chat_id,through))
        return {'ok': True}

    def public_state(self):
        with closing(sqlite3.connect(self.send_db)) as db:
            unread = {cid: {'unread_count': count, 'unread_through': through} for cid,count,through in db.execute('SELECT chat_id,COUNT(*),MAX(message_id) FROM unread_messages GROUP BY chat_id')}
        return {'connected': self.connected and bool(self.client and self.client.is_connected()),
                'account': self.account, 'error': self.error,
                'config': self.config.model_dump(),
                'hidden_chat_count': len(self.hidden_chats),
                'chats': [{'id': k, 'name': self.chats[k], **unread.get(k, {'unread_count': 0, 'unread_through': 0})} for k in sorted(self.chats, key=lambda cid: -self.chat_activity.get(cid, 0)) if k not in self.hidden_chats],
                'proxy_url': self.proxy_url}

    def contact_context(self, chat_id):
        with closing(sqlite3.connect(self.send_db)) as db:
            row = db.execute('SELECT data FROM contact_profiles WHERE chat_id=?', (chat_id,)).fetchone()
            examples = db.execute('SELECT id,original,edited FROM learned_edits WHERE chat_id=? ORDER BY id DESC LIMIT 12', (chat_id,)).fetchall()
        profile = {**ContactProfile().model_dump(), **(json.loads(row[0]) if row else {})}
        return {'profile': profile,
                'examples': [{'id': r[0], 'original': r[1], 'edited': r[2]} for r in examples],
                'goal_progress': self.goal_progress(chat_id, profile['goal'])}

    @staticmethod
    def goal_hash(goal):
        return hashlib.sha256(' '.join(goal.casefold().split()).encode()).hexdigest()

    def goal_progress(self, chat_id, goal):
        if not goal.strip():
            return None
        with closing(sqlite3.connect(self.send_db)) as db:
            row = db.execute('SELECT goal_hash,data FROM goal_progress WHERE chat_id=?', (chat_id,)).fetchone()
        return json.loads(row[1]) if row and row[0] == self.goal_hash(goal) else None

    def save_goal_progress(self, chat_id, goal, progress):
        with closing(sqlite3.connect(self.send_db)) as db, db:
            db.execute('INSERT OR REPLACE INTO goal_progress VALUES (?,?,?,?)',
                       (chat_id, self.goal_hash(goal), json.dumps(progress, ensure_ascii=False), time.time()))

    def pick_habit(self, chat_id):
        with closing(sqlite3.connect(self.send_db)) as db:
            rows = db.execute("SELECT slot,source FROM send_choices WHERE chat_id=? AND kind='reply' AND slot IS NOT NULL "
                              "AND source IN ('suggestion','edited') ORDER BY created DESC LIMIT 30", (chat_id,)).fetchall()
        if len(rows) < 3:
            return None
        chosen = {str(slot): 0 for slot in range(1, REPLY_COUNT + 1)}
        for slot, _ in rows:
            if str(slot) in chosen:
                chosen[str(slot)] += 1
        return {'chosen': chosen, 'edited_before_send': sum(source == 'edited' for _, source in rows), 'total': len(rows)}

    def record_choice(self, request_id, chat_id, slot, best_slot, source, kind):
        with closing(sqlite3.connect(self.send_db)) as db, db:
            db.execute('INSERT OR IGNORE INTO send_choices(request_id,chat_id,slot,best_slot,source,kind,created) VALUES (?,?,?,?,?,?,?)',
                       (request_id, chat_id, slot, best_slot, source, kind, time.time()))

    def mark_answered(self, chat_id, at=None):
        now = time.time() if at is None else at
        with closing(sqlite3.connect(self.send_db)) as db, db:
            self.mark_last_send(db, chat_id, now)

    @staticmethod
    def mark_last_send(db, chat_id, now):
        # A new inbound turn answers only the most recent send, even on repeated events.
        db.execute('UPDATE send_choices SET answered_at=? WHERE answered_at IS NULL AND rowid=('
                   'SELECT rowid FROM send_choices WHERE chat_id=? AND created BETWEEN ? AND ? '
                   'ORDER BY created DESC,rowid DESC LIMIT 1)', (now, chat_id, now - 86400, now))

    def reply_stats(self, days=STATS_DAYS, now=None):
        now = time.time() if now is None else now
        with closing(sqlite3.connect(self.send_db)) as db:
            rows = db.execute('SELECT slot,best_slot,source,kind,created,answered_at,'
                              'LEAD(created) OVER (PARTITION BY chat_id ORDER BY created,rowid) '
                              'FROM send_choices WHERE created>=?',
                              (now - days * 86400,)).fetchall()
        sources = {name: 0 for name in ('suggestion', 'edited', 'typed', 'auto', 'unknown')}
        slots = {str(slot): 0 for slot in range(1, REPLY_COUNT + 1)}
        best_total = best_hits = 0
        groups = {'ai': [0, 0], 'typed': [0, 0]}
        delays = []
        for slot, best_slot, source, kind, created, answered_at, next_send in rows:
            sources[source if source in sources else 'unknown'] += 1
            if slot is not None and str(slot) in slots:
                slots[str(slot)] += 1
            if best_slot is not None and slot is not None and source in ('suggestion', 'edited'):
                best_total += 1
                best_hits += slot == best_slot
            group = 'ai' if source in ('suggestion', 'edited', 'auto') else 'typed' if source == 'typed' else None
            # A send only counts once it was answered or had a full day to be answered.
            if answered_at is None and next_send is not None and next_send - created < 86400:
                continue
            if group and (answered_at is not None or now - created >= 86400):
                groups[group][0] += 1
                if answered_at is not None:
                    groups[group][1] += 1
                    delays.append(max(0, answered_at - created))
        delays.sort()
        median = (delays[(len(delays)-1)//2] + delays[len(delays)//2])/2 if delays else None
        rate = lambda pair: round(100 * pair[1] / pair[0]) if pair[0] else None
        return {'days': days, 'total': len(rows), 'sources': sources, 'slots': slots,
                'best_hit_rate': round(100 * best_hits / best_total) if best_total else None, 'best_total': best_total,
                'answered_rate_ai': rate(groups['ai']), 'answered_rate_typed': rate(groups['typed']),
                'answered_sample_ai': groups['ai'][0], 'answered_sample_typed': groups['typed'][0],
                'median_answer_minutes': round(median / 60) if median is not None else None}

    def draft_reference(self, chat_id, index, digest):
        data = f'{chat_id}:{index}:{digest}'.encode()
        return digest + ':' + hmac.new(self.draft_key, data, 'sha256').hexdigest()

    @staticmethod
    def draft_digest(text):
        return hashlib.sha256(text.strip().encode('utf-8')).hexdigest()

    def draft_refs(self, chat_id, originals):
        return [self.draft_reference(chat_id, i, self.draft_digest(text)) if text else None
                for i, text in enumerate(originals)]

    def mark_send_sources(self, chat_id, messages):
        outgoing = [m for m in messages if m['out']]
        if not outgoing:
            return
        ids = [m['id'] for m in outgoing]
        placeholders = ','.join('?' for _ in ids)
        with closing(sqlite3.connect(self.send_db)) as db:
            rows = db.execute(
                'SELECT s.message_id,s.text_hash,CASE WHEN a.request_id IS NOT NULL THEN ? '
                'ELSE COALESCE(p.source,?) END FROM sends s '
                'LEFT JOIN send_sources p ON p.request_id=s.request_id '
                'LEFT JOIN auto_attempts a ON a.request_id=s.request_id AND a.chat_id=s.chat_id '
                f'WHERE s.chat_id=? AND (s.message_id IS NULL OR s.message_id IN ({placeholders}))',
                ('auto', 'unknown', chat_id, *ids)).fetchall()
        by_id, pending = {}, set()
        for mid, digest, source in rows:
            if mid is None:
                pending.add(digest)
            elif mid not in by_id or source not in HUMAN_SOURCES:
                by_id[mid] = source
        for m in outgoing:
            m['source'] = by_id.get(m['id']) or (
                'unknown' if hashlib.sha256(m['text'].encode('utf-8')).hexdigest() in pending else 'external')

    @staticmethod
    def media_kind(m):
        media = getattr(m, 'media', None)
        if isinstance(media, dict):
            return media.get('kind') if media.get('kind') in IMAGE_KINDS else None, None
        if media is not None and getattr(media, 'photo', None) is not None:
            return 'image', '[Ảnh]'
        sticker = getattr(m, 'sticker', None)
        if sticker is not None:
            alt = next((a.alt for a in getattr(sticker, 'attributes', None) or [] if getattr(a, 'alt', '')), '')
            return 'sticker', f'[Sticker {alt}]' if alt else '[Sticker]'
        if getattr(m, 'voice', None) is not None:
            return 'voice', '[Tin nhắn thoại]'
        if any(getattr(m, name, None) is not None for name in ('video', 'video_note', 'gif')):
            return 'video', '[Video]'
        if getattr(m, 'document', None) is not None:
            return 'file', '[Tệp]'
        return None, None

    @staticmethod
    def message_context(m):
        raw = m.raw_text
        media = getattr(m, 'media', None)
        kind, label = Engine.media_kind(m)
        return {'id': m.id, 'out': bool(m.out),
                'text': raw[:8000] if raw else getattr(m, 'display_text', None) or label or '[Tin nhắn ảnh, âm thanh hoặc nội dung khác]',
                **({'is_text': False} if not raw else {}),
                **({'has_media': True} if media else {}),
                **({'media': media} if isinstance(media, dict) else {}),
                **({'kind': kind} if kind else {}),
                **({'date': m.date.isoformat()} if getattr(m, 'date', None) else {})}

    def can_draft(self, message):
        """Text always gets drafts; photos and stickers only when the AI may look at them."""
        return bool(message.get('is_text', True) or (self.config.vision and message.get('kind') in IMAGE_KINDS))

    async def load_image(self, chat_id, message):
        if not isinstance(self.client, TelegramClient):
            return None
        found = await self.client.get_messages(chat_id, ids=message['id'])
        if found is None:
            return None
        photo = getattr(getattr(found, 'media', None), 'photo', None)
        sticker = getattr(found, 'sticker', None)
        if photo is not None:
            # A mid-sized rendition keeps requests small; the original adds little for a chat reply.
            types = {getattr(size, 'type', '') for size in getattr(photo, 'sizes', None) or []}
            thumb = next((t for t in ('y', 'x', 'm') if t in types), None)
            data, mime = await self.client.download_media(found, file=bytes, thumb=thumb), 'image/jpeg'
        elif sticker is not None and getattr(sticker, 'mime_type', '') == 'image/webp' and (sticker.size or 0) <= MAX_IMAGE_BYTES:
            data, mime = await self.client.download_media(found, file=bytes), 'image/webp'
        else:
            return None
        return {'mime': mime, 'data': data} if isinstance(data, bytes) and 0 < len(data) <= MAX_IMAGE_BYTES else None

    async def recent_images(self, chat_id, messages):
        """Pictures the other side sent since the owner last wrote, newest last."""
        if not self.config.vision:
            return []
        pending = []
        for m in reversed(messages):
            if m['out']:
                break
            if m.get('kind') in IMAGE_KINDS:
                pending.append(m)
            if len(pending) == MAX_IMAGES:
                break
        images = []
        for m in reversed(pending):
            # Media may be edited or revoked without changing the platform message ID.
            try:
                image = await asyncio.wait_for(self.load_image(chat_id, m), 15)
            except Exception:
                continue
            if image and self.config.vision:
                images.append({**image, 'message_id': m['id']})
        return images

    async def style_history(self, chat_id):
        if not isinstance(self.client, TelegramClient):
            return []
        return [self.message_context(m) async for m in
                self.client.iter_messages(chat_id, limit=STYLE_SCAN_LIMIT, from_user='me') if m.out]

    async def style_samples(self, chat_id, learn_edits=True):
        recent = self.chat_state(chat_id)['messages']
        cached = self.style_cache.get(chat_id)
        if not cached or time.monotonic() >= cached[0]:
            try:
                older = await asyncio.wait_for(self.style_history(chat_id), timeout=5)
            except Exception:
                older = []
                ttl = 30
            else:
                ttl = 600
            cached = (time.monotonic() + ttl, older)
            self.style_cache[chat_id] = cached
        recent_ids = {m['id'] for m in recent}
        candidates = [m.copy() for m in reversed(recent) if m['out']]
        candidates.extend(m.copy() for m in cached[1] if m['id'] not in recent_ids)
        self.mark_send_sources(chat_id, candidates)
        allowed = HUMAN_SOURCES if learn_edits else HUMAN_SOURCES - {'edited'}
        samples = [m['text'].strip() for m in candidates if m['source'] in allowed
                   and m.get('is_text', True) and not m.get('has_media') and not m.get('media')
                   and 0 < len(m['text'].strip()) <= STYLE_MAX_CHARS][:STYLE_LIMIT]
        return samples[::-1]

    def style_traits(self, chat_id, profile, samples):
        # Only numeric traits from the same relationship category can cross chats.
        self.voice_traits.pop(chat_id, None)
        category = ' '.join(profile['relationship'].casefold().split())
        if not category or not profile['learn_edits'] or chat_id in self.hidden_chats:
            return {}
        if len(samples) >= 5:
            self.voice_traits[chat_id] = (category, {
                'avg_words': round(sum(len(t.split()) for t in samples) / len(samples)),
                'emoji_pct': round(100 * sum(bool(re.search(r'[\U0001F300-\U0001FAFF☺♥❤]', t)) for t in samples) / len(samples)),
                'multiline_pct': round(100 * sum('\n' in t for t in samples) / len(samples)),
                'short_forms_pct': round(100 * sum(bool(re.search(r'\b(ko|k|dc|đc|nt|ok|vs|bt)\b', t, re.I)) for t in samples) / len(samples))
            })
        if len(samples) >= OWN_VOICE_ENOUGH:
            return {}
        pools = [traits for cid, (group, traits) in self.voice_traits.items()
                 if group == category and cid != chat_id and cid not in self.hidden_chats]
        return {k: round(sum(t[k] for t in pools) / len(pools)) for k in pools[0]} if pools else {}

    async def propose_contact(self, chat_id):
        if not self.connected:
            raise HTTPException(409, 'Kết nối hộp thư để đề xuất bộ nhớ')
        try:
            await self.refresh(chat_id)
        except Exception:
            raise HTTPException(503, 'Chưa tải được hội thoại để đề xuất bộ nhớ')
        state = self.chat_state(chat_id)
        if not state['messages'] or chat_id in self.hidden_chats:
            raise HTTPException(409, 'Chưa có tin nhắn để đề xuất bộ nhớ')
        config = self.config.model_dump()
        revision, messages = state['version'], state['messages'].copy()
        profile = self.contact_context(chat_id)['profile']
        async with self.semaphore:
            for model in dict.fromkeys(filter(None, (config['model'], config['backup_model']))):
                if revision != state['version'] or config != self.config.model_dump():
                    break
                now = time.monotonic()
                while self.calls and now - self.calls[0] >= 3600:
                    self.calls.popleft()
                if len(self.calls) >= 120:
                    raise HTTPException(429, 'Đã đạt giới hạn AI/giờ')
                self.calls.append(now)
                try:
                    result = await asyncio.to_thread(request_contact_memory, self.proxy_url, model,
                                                     self.proxy_key, messages, profile)
                except Exception:
                    continue
                if revision == state['version'] and config == self.config.model_dump():
                    return result
                break
        if revision != state['version'] or config != self.config.model_dump():
            raise HTTPException(409, 'Hội thoại hoặc cấu hình vừa đổi; hãy đề xuất lại')
        raise HTTPException(502, 'AI chưa tạo được đề xuất bộ nhớ')

    async def update_contact(self, chat_id, profile=None, example_id=None, reset=False):
        async with self.send_lock:
            self.voice_traits.pop(chat_id, None)
            self.style_cache.pop(chat_id, None)
            with closing(sqlite3.connect(self.send_db)) as db, db:
                if reset:
                    db.execute('DELETE FROM contact_profiles WHERE chat_id=?', (chat_id,))
                    db.execute('DELETE FROM learned_edits WHERE chat_id=?', (chat_id,))
                    db.execute('DELETE FROM goal_progress WHERE chat_id=?', (chat_id,))
                elif example_id is not None:
                    db.execute('DELETE FROM learned_edits WHERE chat_id=? AND id=?', (chat_id, example_id))
                else:
                    db.execute('DELETE FROM goal_progress WHERE chat_id=? AND goal_hash<>?', (chat_id, self.goal_hash(profile.goal)))
                    db.execute('INSERT OR REPLACE INTO contact_profiles VALUES (?,?)', (chat_id, profile.model_dump_json()))
                db.execute('UPDATE idle_suggestions SET suggested=0,drafts=NULL WHERE chat_id=?', (chat_id,))
            self.invalidate(chat_id)
            self.schedule(chat_id)
            return self.contact_context(chat_id)

    def learn_edit(self, chat_id, original, edited):
        if not original or original.strip() == edited.strip():
            return
        with closing(sqlite3.connect(self.send_db)) as db, db:
            db.execute('INSERT INTO learned_edits(chat_id,original,edited,created) VALUES (?,?,?,?)', (chat_id, original, edited, time.time()))
            db.execute('DELETE FROM learned_edits WHERE chat_id=? AND id NOT IN (SELECT id FROM learned_edits WHERE chat_id=? ORDER BY id DESC LIMIT 12)', (chat_id, chat_id))

    async def delete_chat(self, chat_id):
        async with self.send_lock:
            if chat_id not in self.chats and chat_id not in self.hidden_chats:
                raise HTTPException(404, 'Không có hội thoại này')
            with closing(sqlite3.connect(self.send_db)) as db, db:
                db.execute('INSERT OR IGNORE INTO hidden_chats VALUES (?)', (chat_id,))
            self.hidden_chats.add(chat_id)
            self.voice_traits.pop(chat_id, None)
            self.style_cache.pop(chat_id, None)
            self.settings_revision += 1
            config = self.config.model_copy(deep=True)
            config.watched = [cid for cid in config.watched if cid != chat_id]
            config.auto_chats = [cid for cid in config.auto_chats if cid != chat_id]
            self.persist_settings(config)
            self.invalidate(chat_id)
            self.chat_state(chat_id)['messages'] = []
            self.pending.discard(chat_id)
            self.retry_chats.pop(chat_id, None)
            getattr(self, '_last_reads', {}).pop(chat_id, None)
            job = self.jobs.get(chat_id)
            if job and not job.done():
                job.cancel()
        return {'ok': True}

    async def restore_chats(self):
        async with self.send_lock:
            # Restore visibility only; old watch/auto-send permissions stay disarmed.
            config = self.config.model_copy(deep=True)
            config.watched = [cid for cid in config.watched if cid not in self.hidden_chats]
            config.auto_chats = [cid for cid in config.auto_chats if cid not in self.hidden_chats]
            self.persist_settings(config)
            self.settings_revision += 1
            with closing(sqlite3.connect(self.send_db)) as db, db:
                db.execute('DELETE FROM hidden_chats')
            self.hidden_chats.clear()
        return {'ok': True}

    async def load_models(self):
        self.models = await asyncio.to_thread(request_models, self.proxy_url, self.proxy_key)
        return self.models

    def persist_settings(self, config):
        temp = self.config_path.with_suffix('.tmp')
        with temp.open('w', encoding='utf-8') as f:
            os.chmod(temp, 0o600)
            f.write(config.model_dump_json())
            f.flush()
            os.fsync(f.fileno())
        temp.replace(self.config_path)
        self.config = config

    async def save_settings(self, config):
        if self.hidden_chats.intersection(config.watched + config.auto_chats):
            raise ValueError('Hội thoại đã xóa khỏi app. Khôi phục trước khi bật theo dõi hoặc Tự chat.')
        missing = set(config.watched) - self.chats.keys()
        if missing - set(self.config.watched):
            raise ValueError('Chỉ chọn hội thoại trong danh sách hiện tại')
        if missing:
            if not self.connected:
                raise HTTPException(503, 'Chờ kết nối và tải danh sách hội thoại xong rồi lưu lại.')
            # Old selections can outlive a dialog; never let them block saving or stay armed.
            config.watched = [c for c in config.watched if c in self.chats]
            config.auto_chats = [c for c in config.auto_chats if c in self.chats]
        self.settings_revision += 1
        saving_revision = self.settings_revision
        # Disarm immediately, even if validating a newly armed chat later fails.
        reduced = self.config.model_copy(deep=True)
        reduced.enabled = reduced.enabled and config.enabled
        reduced.auto_chats = [c for c in reduced.auto_chats if c in config.auto_chats]
        if reduced != self.config:
            self.persist_settings(reduced)
            for chat_id in list(self.states):
                self.invalidate(chat_id)
        if config.enabled:
            if not self.models:
                await self.load_models()
            if config.model not in self.models:
                raise ValueError('Model không có trong danh sách proxy')
            if config.backup_model and config.backup_model not in self.models:
                raise ValueError('Model dự phòng không có trong danh sách proxy')
        config.watched = list(dict.fromkeys(config.watched))
        config.auto_chats = list(dict.fromkeys(config.auto_chats))
        baselines = {}
        # Arming a chat never sends a reply to its old history.
        for chat_id in config.auto_chats:
            if chat_id not in self.config.auto_chats or (config.enabled and not self.config.enabled):
                refreshed = await self.refresh(chat_id)
                if refreshed is None:
                    raise ValueError('Có tin mới trong lúc bật Tự chat; vui lòng lưu lại')
                messages = self.chat_state(chat_id)['messages']
                latest = max((m['id'] for m in messages), default=0)
                baselines[chat_id] = latest
        if saving_revision != self.settings_revision:
            raise HTTPException(409, 'Có lượt lưu mới hơn. Kiểm tra lại cài đặt trước khi lưu tiếp.')
        with closing(sqlite3.connect(self.send_db)) as db, db:
            for chat_id, latest in baselines.items():
                db.execute('INSERT INTO auto_seen VALUES (?,?) ON CONFLICT(chat_id) DO UPDATE SET message_id=MAX(message_id, excluded.message_id)', (chat_id, latest))
        self.persist_settings(config)
        for chat_id in list(self.states):
            self.invalidate(chat_id)
            self.chat_state(chat_id)['status'] = 'Đã đổi cài đặt'
        if config.enabled:
            for chat_id in config.watched:
                self.schedule(chat_id)

    async def refresh_for_view(self, chat_id):
        # Watched conversations already receive snapshots from the worker.
        if chat_id not in self.config.watched or not self.chat_state(chat_id)['messages']:
            await self.refresh(chat_id)

    async def refresh(self, chat_id):
        if chat_id in self.hidden_chats:
            return None
        if time.monotonic() < self.retry_after:
            raise RuntimeError('TelegramCooldown')
        lock = self.locks.setdefault(chat_id, asyncio.Lock())
        async with lock:
            if chat_id in self.hidden_chats:
                return None
            state = self.chat_state(chat_id)
            revision = state['version']
            result = await asyncio.wait_for(self.client.get_messages(chat_id, limit=CONTEXT_LIMIT), 20)
            if revision != state['version']:
                return None
            messages = [self.message_context(m) for m in reversed(result)]
            self.mark_send_sources(chat_id, messages)
            changed = messages != state['messages']
            self.record_activity(chat_id, messages, getattr(result[0], 'date', None) if result else None)
            if changed:
                self.invalidate(chat_id)
                state['messages'] = messages
                if asyncio.current_task() is not self.jobs.get(chat_id):
                    self.schedule(chat_id)
            if not state['replies']:
                with closing(sqlite3.connect(self.send_db)) as db:
                    saved = db.execute('SELECT drafts FROM idle_suggestions WHERE chat_id=? AND suggested=1', (chat_id,)).fetchone()
                if saved and saved[0]:
                    state['replies'] = json.loads(saved[0])
                    state['source_replies'] = state['replies'].copy()
                    state['reply_kind'] = 'followup'
                    state['status'] = 'Gợi chuyện sau 24 giờ · chờ anh duyệt gửi'
            if not state['replies'] and (changed or state['status'] == 'Chưa tải hội thoại'):
                state['status'] = ('Anh đã gửi tin cuối · đang chờ tin nhắn mới để gợi ý' if messages and messages[-1]['out'] else 'Đã cập nhật ngữ cảnh')
            return changed

    def record_activity(self, chat_id, messages, latest_date=None):
        if not messages:
            return
        fingerprint = hashlib.sha256(json.dumps(messages, sort_keys=True).encode()).hexdigest()
        now = time.time()
        activity_at = min(now, latest_date.timestamp()) if latest_date is not None else now
        if latest_date is not None:
            self.chat_activity[chat_id] = max(self.chat_activity.get(chat_id,0), activity_at)
        with closing(sqlite3.connect(self.send_db)) as db, db:
            old = db.execute('SELECT fingerprint FROM idle_suggestions WHERE chat_id=?', (chat_id,)).fetchone()
            if old and old[0] == fingerprint:
                return
            # An existing idle draft was keyed on the old 20-message window without provenance.
            if old:
                legacy = [{k: v for k, v in m.items() if k not in ('source', 'has_media')} for m in messages[-20:]]
                if old[0] == hashlib.sha256(json.dumps(legacy, sort_keys=True).encode()).hexdigest():
                    db.execute('UPDATE idle_suggestions SET fingerprint=? WHERE chat_id=?', (fingerprint, chat_id))
                    return
            db.execute('INSERT OR REPLACE INTO idle_suggestions VALUES (?, ?, ?, 0, NULL)',
                       (chat_id, fingerprint, activity_at))

    def idle_context(self, chat_id, now=None):
        with closing(sqlite3.connect(self.send_db)) as db:
            row = db.execute('SELECT activity_at FROM idle_suggestions WHERE chat_id=?', (chat_id,)).fetchone()
        return bool(row and (time.time() if now is None else now) - row[0] >= 86400)

    def followup_due(self, chat_id, now=None):
        state = self.chat_state(chat_id)
        if (not self.config.enabled or chat_id not in self.config.watched or
                time.monotonic() < self.retry_chats.get(chat_id, 0) or
                not state['messages']):
            return False
        with closing(sqlite3.connect(self.send_db)) as db:
            row = db.execute('SELECT activity_at, suggested FROM idle_suggestions WHERE chat_id=?', (chat_id,)).fetchone()
        return bool(row and not row[1] and (time.time() if now is None else now) - row[0] >= 86400)

    def needs_suggestion(self, chat_id):
        if (self.stopping or not self.config.enabled or chat_id not in self.config.watched or
                chat_id in self.hidden_chats or chat_id in self.sending or
                time.monotonic() < max(self.retry_after, self.retry_chats.get(chat_id, 0))):
            return False
        job = self.jobs.get(chat_id)
        if job is not None and not job.done():
            return False
        state = self.chat_state(chat_id)
        return bool(not state['replies'] and state['messages'] and not state['messages'][-1]['out']
                    and self.can_draft(state['messages'][-1]))

    def schedule(self, chat_id):
        if self.stopping or chat_id in self.hidden_chats or chat_id not in self.config.watched or not self.config.enabled:
            return
        self.pending.add(chat_id)
        if chat_id in self.sending:
            return
        if chat_id not in self.jobs or self.jobs[chat_id].done():
            self.jobs[chat_id] = asyncio.create_task(self._process(chat_id))

    def pending_auto_message(self, chat_id, incoming_id):
        if not self.config.enabled or chat_id not in self.config.auto_chats:
            return False
        with closing(sqlite3.connect(self.send_db)) as db:
            seen = db.execute('SELECT message_id FROM auto_seen WHERE chat_id=?', (chat_id,)).fetchone()
        return seen is not None and incoming_id > seen[0]

    async def _process(self, chat_id):
        try:
            while chat_id in self.pending and not self.stopping:
                self.pending.discard(chat_id)
                await asyncio.sleep(2)
                if chat_id not in self.config.watched or not self.config.enabled:
                    return
                if chat_id in self.sending:
                    self.pending.add(chat_id)
                    continue
                refreshed = await self.refresh(chat_id)
                if refreshed is None:
                    self.pending.add(chat_id)
                    continue
                # An outgoing final message means the user already answered.
                state = self.chat_state(chat_id)
                if self.followup_due(chat_id):
                    await self.generate_once(chat_id, followup=True)
                elif state.get('reply_kind') != 'followup' and state['messages'] and not state['messages'][-1]['out'] and self.can_draft(state['messages'][-1]):
                    revision = state['version']
                    if self.pending_auto_message(chat_id, state['messages'][-1]['id']):
                        state['status'] = f'Tự chat: đợi {AUTO_QUIET_SECONDS} giây để gom tin nhắn…'
                        for _ in range(AUTO_QUIET_SECONDS):
                            await asyncio.sleep(1)
                            if revision != state['version'] or self.stopping:
                                break
                        if self.stopping or not self.config.enabled or chat_id not in self.config.watched:
                            return
                        # Catch delayed events even if no notification reached this job.
                        refreshed = await self.refresh(chat_id)
                        if refreshed is None or revision != state['version'] or chat_id in self.sending:
                            self.pending.add(chat_id)
                            continue
                    if await self.generate_once(chat_id):
                        await self.auto_reply(chat_id)
                    elif revision != state['version']:
                        self.schedule(chat_id)
        except FloodWaitError as exc:
            self.retry_after = time.monotonic() + exc.seconds
            self.retry_chats[chat_id] = self.retry_after
            self.chat_state(chat_id)['status'] = 'Telegram yêu cầu nghỉ; sẽ thử lại sau'
        except Exception as exc:
            self.retry_chats[chat_id] = max(time.monotonic() + 60, self.retry_after)
            self.chat_state(chat_id)['status'] = 'Chưa tạo được gợi ý: ' + type(exc).__name__

    async def generate_once(self, chat_id, manual=None, previous=None, reply_index=None, followup=False, action=''):
        if chat_id in self.hidden_chats:
            return False
        if chat_id in self.sending:
            return False
        if manual is None and (not self.config.enabled or chat_id not in self.config.watched):
            return
        state = self.chat_state(chat_id)
        if not state['messages']:
            return
        public_comment = getattr(self, 'targets', {}).get(chat_id, {}).get('type') in ('public_post', 'comment', 'post')
        if public_comment:
            if reply_index is not None and reply_index >= PUBLIC_REPLY_COUNT:
                raise HTTPException(422, 'Bình luận công khai chỉ có 3 gợi ý')
            if previous:
                previous = previous[:PUBLIC_REPLY_COUNT]
        revision = state['version']
        config = self.config.model_dump()
        choice = manual.model_dump() if manual else config
        state['status'] = 'Đang chờ lượt AI…'
        async with self.semaphore:
            if revision != state['version'] or config != self.config.model_dump():
                return
            delay = 15 - (time.monotonic() - self.last_call.get(chat_id, 0))
            if delay > 0:
                state['status'] = 'Đang gom tin mới…'
                await asyncio.sleep(delay)
            if revision != state['version'] or config != self.config.model_dump():
                return
            now = time.monotonic()
            while self.calls and now - self.calls[0] >= 3600:
                self.calls.popleft()
            if len(self.calls) >= 120:
                self.retry_chats[chat_id] = self.calls[0] + 3601
                state['status'] = 'Đã đạt giới hạn 120 lượt AI/giờ; thử lại sau'
                if manual:
                    raise HTTPException(429, 'Đã đạt 120 lượt AI/giờ. Vui lòng thử lại sau.')
                return False
            state['status'] = 'Đang tạo gợi ý…'
            private = not (followup or public_comment)
            contact = self.contact_context(chat_id)
            profile = contact['profile']
            goal = '' if public_comment else ' '.join(profile.get('goal', '').split())
            samples = await self.style_samples(chat_id, profile['learn_edits'])
            images = [] if public_comment else await self.recent_images(chat_id, state['messages'])
            if revision != state['version'] or config != self.config.model_dump():
                return False
            personal = {
                'profile': {k: v for k, v in profile.items() if k != 'goal'}, 'style_samples': samples,
                'intent': choice.get('intent', ''), 'action': action, 'reply_index': reply_index, 'now': local_now(),
                # Before/after pairs teach what the owner keeps correcting, not just how they sound.
                'edit_examples': [{'ai': e['original'], 'self': e['edited']}
                                  for e in reversed(contact['examples'][:EDIT_EXAMPLE_LIMIT])] if profile['learn_edits'] else [],
                'style_traits': self.style_traits(chat_id, profile, samples) if private else {},
                'pick_habit': self.pick_habit(chat_id) if private else None,
                'goal': goal, 'goal_progress': contact['goal_progress'] if goal else None,
            }
            extra = {'followup': True} if followup else {}
            if public_comment:
                extra['public_comment'] = True
            candidates = [choice['model']] + ([choice['backup_model']] if choice.get('backup_model') else [])
            result = None
            for index, selected in enumerate(candidates):
                attempt_images = [] if selected in self.no_vision_models else images
                for _ in range(2):
                    if revision != state['version'] or config != self.config.model_dump():
                        return False
                    while self.calls and time.monotonic() - self.calls[0] >= 3600:
                        self.calls.popleft()
                    if len(self.calls) >= 120:
                        self.retry_chats[chat_id] = self.calls[0] + 3601
                        state['status'] = 'Đã đạt giới hạn 120 lượt AI/giờ; thử lại sau'
                        if manual:
                            raise HTTPException(429, 'Đã đạt giới hạn AI/giờ')
                        return False
                    self.calls.append(time.monotonic())
                    self.last_call[chat_id] = time.monotonic()
                    try:
                        result = await asyncio.to_thread(request_replies,
                            (self.proxy_url, selected, self.proxy_key, True, choice.get('styles') or [choice['style']]),
                            state['messages'].copy(), previous=previous,
                            personalization={**personal, 'images': attempt_images}, **extra)
                        break
                    except ImagesRejected:
                        # Remember text-only models so later drafts do not pay for a refused request.
                        self.no_vision_models.add(selected)
                        attempt_images = []
                        state['status'] = 'Model chưa đọc được ảnh; đang soạn từ nội dung chữ…'
                    except Exception:
                        if revision != state['version'] or config != self.config.model_dump():
                            return False
                        if index == len(candidates) - 1:
                            raise
                        state['status'] = 'Model chính lỗi; đang dùng model dự phòng…'
                        break
                if result is not None:
                    break
            if result is None:
                return False
            if revision == state['version'] and config == self.config.model_dump():
                self.retry_chats.pop(chat_id, None)
                state['mood'] = result.mood if private else None
                if private and result.hold:
                    state['auto_hold_reason'] = 'mood'
                elif not private or reply_index is None:
                    state.pop('auto_hold_reason', None)
                state['read'] = result.read if private else None
                state['directions'] = result.directions if private else []
                progress = result.goal if private and goal else None
                state['goal'] = progress
                if progress:
                    self.save_goal_progress(chat_id, goal, progress)
                # Agreement, hesitation, refusal or a missing assessment always wait for the owner.
                if (private and goal and (not progress or progress['stage'] in HOLD_GOAL_STAGES)
                        and state.get('auto_hold_reason') != 'mood' and (progress or reply_index is None)):
                    state['auto_hold_reason'] = 'goal'
                replies = result.replies
                if reply_index is not None:
                    sources = (state.get('source_replies', []) + [''] * len(previous))[:len(previous)]
                    sources[reply_index] = replies[reply_index]
                    state['source_replies'] = sources
                    drafts = previous.copy()
                    drafts[reply_index] = replies[reply_index]
                    replies = drafts
                if reply_index is None:
                    state['source_replies'] = replies.copy()
                state['best'] = result.best if private and [text.strip() for text in replies] == result.replies else None
                state['scores'] = result.scores if private else None
                if private and reply_index is not None and result.scores:
                    state['scores'] = [score if i < len(replies) and result.replies[i] == replies[i] else None
                                       for i, score in enumerate(result.scores)]
                # A manual rewrite must never become a pending automatic send.
                state['should_reply'] = result.should_reply if private and manual is None else None
                state['replies'] = replies
                state['reply_kind'] = 'followup' if followup else 'reply'
                state['used_model'] = selected
                state['status'] = ('Gợi chuyện sau 24 giờ · chờ anh duyệt gửi · ' if followup else f'Có {len(replies)} gợi ý · ') + selected
                if followup:
                    with closing(sqlite3.connect(self.send_db)) as db, db:
                        db.execute('UPDATE idle_suggestions SET suggested=1, drafts=? WHERE chat_id=?',
                                   (json.dumps(replies, ensure_ascii=False), chat_id))
                return True
        return False

    @staticmethod
    def auto_index(state):
        scores = state.get('scores')
        if (not isinstance(scores, list) or len(scores) != REPLY_COUNT or len(state['replies']) != REPLY_COUNT
                or any(type(n) is not int or not 0 <= n <= 100 for n in scores) or max(scores) < AUTO_MIN_SCORE):
            return None
        slot = (state.get('best') or {}).get('slot')
        if type(slot) is int and 1 <= slot <= len(scores) and scores[slot-1] == max(scores):
            return slot-1
        return scores.index(max(scores))

    def hold_auto_reply(self, state):
        reason = state.get('auto_hold_reason')
        if reason:
            state['status'] = ('Tự chat: mục tiêu đang ở bước quan trọng · chờ anh duyệt'
                               if reason == 'goal' else 'Tự chat: chờ anh xem và gửi')
        elif state.get('should_reply') is False:
            state['status'] = 'Tự chat: có thể kết thúc tại đây · không tự gửi'
        elif state.get('should_reply') is not True or self.auto_index(state) is None:
            state['status'] = f'Tự chat: thiếu đánh giá hoặc điểm dưới {AUTO_MIN_SCORE}% · chờ anh duyệt'
        else:
            return False
        return True

    async def auto_reply(self, chat_id):
        if not self.config.enabled or chat_id not in self.config.auto_chats:
            return
        state = self.chat_state(chat_id)
        if state.get('reply_kind') == 'followup':
            return
        if (not state['replies'] or not state['messages'] or state['messages'][-1]['out']
                or not state['messages'][-1].get('is_text', True)):
            return
        incoming_id = state['messages'][-1]['id']
        revision = state['version']
        if not self.pending_auto_message(chat_id, incoming_id):
            return
        if self.hold_auto_reply(state):
            return
        index = self.auto_index(state)
        text = state['replies'][index]
        state['status'] = f'Tự chat: ô {index+1} · chờ {AUTO_CANCEL_SECONDS} giây trước khi gửi; tắt Tự chat để dừng'
        await asyncio.sleep(AUTO_CANCEL_SECONDS)
        if not self.config.enabled or chat_id not in self.config.auto_chats or revision != state['version']:
            return
        if self.hold_auto_reply(state) or self.auto_index(state) != index or text != state['replies'][index]:
            return
        key = str(uuid5(NAMESPACE_URL, f'telegram-reply:auto:{chat_id}:{incoming_id}'))
        with closing(sqlite3.connect(self.send_db)) as db, db:
            count = db.execute('SELECT COUNT(*) FROM auto_attempts WHERE chat_id=? AND created>?', (chat_id, time.time()-3600)).fetchone()[0]
            if count >= 6:
                state['status'] = 'Tự chat tạm nghỉ: tối đa 6 lần gửi/giờ cho mỗi chat'
                return
            if db.execute('SELECT 1 FROM auto_attempts WHERE request_id=?', (key,)).fetchone():
                return
            db.execute('INSERT INTO auto_attempts VALUES (?,?,?)', (key, chat_id, time.time()))
        try:
            await self.send(chat_id, SendRequest(text=text, version=revision, request_id=key), automatic=True)
        except HTTPException as exc:
            state['status'] = 'Tự chat đã dừng: ' + str(exc.detail)
            return
        with closing(sqlite3.connect(self.send_db)) as db, db:
            db.execute('UPDATE auto_seen SET message_id=? WHERE chat_id=?', (incoming_id, chat_id))

    async def send(self, chat_id, request, automatic=False):
        if len(request.text) > getattr(self, 'max_send_length', 2000):
            raise HTTPException(400, 'Nội dung vượt giới hạn ký tự của nền tảng')
        digest = hashlib.sha256(request.text.encode('utf-8')).hexdigest()
        async with self.send_lock:
            if chat_id in self.hidden_chats:
                raise HTTPException(409, 'Hội thoại đã xóa khỏi app; chưa gửi')
            if getattr(self, 'block_uncertain_target', False):
                with closing(sqlite3.connect(self.send_db)) as db:
                    uncertain = db.execute('SELECT 1 FROM sends WHERE chat_id=? AND message_id IS NULL AND request_id<>?',
                                           (chat_id, request.request_id)).fetchone()
                if uncertain:
                    raise HTTPException(409, 'Lần gửi trước chưa xác định kết quả. Kiểm tra nền tảng trước; chưa gửi thêm.')
            with closing(sqlite3.connect(self.send_db)) as db, db:
                prior = db.execute('SELECT chat_id, text_hash, message_id FROM sends WHERE request_id=?',
                                   (request.request_id,)).fetchone()
            if prior:
                if prior[:2] != (chat_id, digest):
                    raise HTTPException(409, 'Mã gửi đã được dùng cho nội dung khác')
                if prior[2] is None:
                    raise HTTPException(409, 'Chưa xác định lần gửi trước đã thành công chưa. Kiểm tra Telegram trước khi gửi lại.')
                return {'ok': True, 'message_id': prior[2]}
            if chat_id not in self.chats or not self.connected:
                raise HTTPException(409, 'Hội thoại chưa sẵn sàng')
            try:
                await self.refresh(chat_id)
            except Exception:
                raise HTTPException(503, 'Chưa kiểm tra được tin nhắn mới. Chưa gửi; vui lòng thử lại.')
            if request.version != self.chat_state(chat_id)['version']:
                raise HTTPException(409, 'Hội thoại có thay đổi. Kiểm tra tin mới và gợi ý trước khi gửi.')
            if automatic and (not self.config.enabled or chat_id not in self.config.auto_chats):
                raise HTTPException(409, 'Tự chat đã tắt; chưa gửi')
            state = self.chat_state(chat_id)
            if automatic:
                if self.hold_auto_reply(state):
                    raise HTTPException(409, 'Anh cần xem gợi ý trước khi gửi')
                if (state.get('reply_kind') == 'followup' or not state['replies']
                        or state['replies'][self.auto_index(state)] != request.text or not state['messages']
                        or state['messages'][-1]['out'] or not state['messages'][-1].get('is_text', True)):
                    raise HTTPException(409, 'Tin mới hoặc gợi ý đã đổi; chưa Tự chat')
            originals = state.get('source_replies', [])
            best_slot = (state.get('best') or {}).get('slot')
            draft_kind = state.get('reply_kind') or 'reply'
            index = request.reply_index
            original = originals[index] if index is not None and index < len(originals) else ''
            ref_ok = request.draft_ref is not None and index is not None and hmac.compare_digest(
                request.draft_ref, self.draft_reference(chat_id, index, request.draft_ref.split(':')[0]))
            original_hash = self.draft_digest(original) if original else ''
            draft_hash = request.draft_ref.split(':')[0] if ref_ok else ''
            current_draft = bool(original) and (request.draft_ref is None or original_hash == draft_hash)
            if automatic:
                source = 'auto'
            elif draft_hash == self.draft_digest(request.text) or any(
                text and text.strip() == request.text.strip() for text in originals
            ):
                source = 'suggestion'
            elif ref_ok or current_draft:
                source = 'edited'
            elif index is not None or request.draft_ref is not None:
                source = 'unknown'  # A retained draft from a previous server process.
            else:
                source = 'typed'
            if automatic:
                slot = self.auto_index(state) + 1
            elif index is not None and source in ('suggestion', 'edited'):
                slot = index + 1
            elif source == 'suggestion':
                slot = next((i + 1 for i, text in enumerate(originals) if text and text.strip() == request.text.strip()), None)
            else:
                slot = None
            with closing(sqlite3.connect(self.send_db)) as db, db:
                db.execute('INSERT INTO sends(request_id,chat_id,text_hash,message_id) VALUES (?,?,?,NULL)',
                           (request.request_id, chat_id, digest))
                db.execute('INSERT INTO send_sources(request_id,source) VALUES (?,?)', (request.request_id, source))
            before_messages = state['messages'].copy()
            before_config = self.config.model_dump()
            remaining_drafts = state['replies'].copy()
            remaining_sources = originals.copy()
            if current_draft and index is not None:
                for values in (remaining_drafts, remaining_sources):
                    if index < len(values):
                        values[index] = ''
            learning_original = original if source == 'edited' and current_draft and self.contact_context(chat_id)['profile']['learn_edits'] else ''
            self.sending.add(chat_id)
            self.invalidate(chat_id)
            self.pending.discard(chat_id)
            self.retry_chats.pop(chat_id, None)
            try:
                sent = await asyncio.wait_for(self.client.send_message(chat_id, request.text,
                                              parse_mode=None, link_preview=False), timeout=getattr(self, 'send_timeout', 30))
                with closing(sqlite3.connect(self.send_db)) as db, db:
                    db.execute('UPDATE sends SET message_id=? WHERE request_id=?', (sent.id, request.request_id))
            except SendNotAttempted:
                with closing(sqlite3.connect(self.send_db)) as db, db:
                    db.execute('DELETE FROM send_sources WHERE request_id=?', (request.request_id,))
                    db.execute('DELETE FROM sends WHERE request_id=? AND message_id IS NULL', (request.request_id,))
                raise
            except Exception:
                raise HTTPException(502, 'Chưa xác định Telegram đã nhận tin chưa. Kiểm tra Telegram; app không tự gửi lại.')
            finally:
                self.sending.discard(chat_id)
                if chat_id in self.pending:
                    self.schedule(chat_id)
            # Bookkeeping failures must never turn a confirmed send into a retry.
            for record in (lambda: learning_original and self.learn_edit(chat_id, learning_original, request.text),
                           lambda: self.record_choice(request.request_id, chat_id, slot, best_slot, source, draft_kind)):
                try:
                    record()
                except sqlite3.Error:
                    pass
            try:
                await self.refresh(chat_id)
            except Exception:
                pass
            state = self.chat_state(chat_id)
            messages = state['messages']
            # Retain other cards only after observing this confirmed send with no other context change.
            if (not automatic and current_draft and request.reply_index is not None and remaining_drafts and self.config.model_dump() == before_config
                    and messages and messages[-1]['out'] and messages[-1]['id'] == sent.id
                    and messages[-1]['text'] == request.text
                    and len(messages) == min(CONTEXT_LIMIT, len(before_messages) + 1)
                    and messages[:-1] == before_messages[-(CONTEXT_LIMIT - 1):]):
                state['replies'] = remaining_drafts
                state['source_replies'] = remaining_sources
            self.chat_state(chat_id)['status'] = 'Đã gửi tin nhắn'
            return {'ok': True, 'message_id': sent.id}

    async def on_new_message(self, event):
        if not getattr(event, 'out', False):
            self.incoming_notification(event.chat_id, getattr(event, 'id', 0))
            try:
                stamp = getattr(getattr(event, 'message', None), 'date', None)
                self.mark_answered(event.chat_id, stamp.timestamp() if stamp else None)
            except sqlite3.Error:
                pass
        await self.on_message(event, edited=False)

    async def on_message(self, event, edited=True):
        chat_id = event.chat_id
        if edited and getattr(event, 'out', False):
            self.style_cache.pop(chat_id, None)
        message_date = getattr(getattr(event, 'message', None), 'date', None)
        if message_date is not None:
            self.chat_activity[chat_id] = max(self.chat_activity.get(chat_id,0), message_date.timestamp())
        if chat_id not in self.config.watched and chat_id not in self.states:
            return
        self.invalidate(chat_id)
        self.schedule(chat_id)

    async def on_delete(self, event):
        for chat_id, state in list(self.states.items()):
            if event.chat_id == chat_id or (event.chat_id is None and
                    any(m['id'] in event.deleted_ids for m in state['messages'])):
                self.style_cache.pop(chat_id, None)
                self.invalidate(chat_id)
                self.schedule(chat_id)

    async def _connect(self):
        if self.client:
            await self.client.disconnect()
        self.client = TelegramClient(str(self.data_dir / 'telegram.session'), self.api_id, self.api_hash,
                                     device_model='Telegram Reply sv222', system_version='Docker Linux',
                                     app_version='1.0', connection_retries=3)
        await asyncio.wait_for(self.client.connect(), 20)
        if not await asyncio.wait_for(self.client.is_user_authorized(), 20):
            raise RuntimeError('SessionUnauthorized')
        me = await asyncio.wait_for(self.client.get_me(), 20)
        self.account = me.first_name or 'Telegram'
        dialogs = await asyncio.wait_for(self.client.get_dialogs(limit=200), 25)
        for dialog in dialogs:
            date = getattr(dialog, 'date', None)
            if date is not None:
                self.chat_activity[dialog.id] = max(self.chat_activity.get(dialog.id,0),date.timestamp())
        self.chats = {d.id: d.name for d in dialogs if d.is_user and not getattr(d.entity, 'bot', False)
                      and d.id != me.id}
        self.client.add_event_handler(self.on_new_message, events.NewMessage())
        self.client.add_event_handler(self.on_message, events.MessageEdited())
        self.client.add_event_handler(self.on_delete, events.MessageDeleted())
        self.connected = True
        self.error = ''

    async def run(self):
        while not self.stopping:
            try:
                if time.monotonic() < self.retry_after:
                    await asyncio.sleep(min(30, self.retry_after - time.monotonic()))
                    continue
                if not self.connected or not self.client or not self.client.is_connected():
                    self.connected = False
                    await self._connect()
                for chat_id in self.config.watched:
                    if chat_id in self.chats and (chat_id not in self.jobs or self.jobs[chat_id].done()):
                        changed = await self.refresh(chat_id)
                        if changed or (chat_id in self.retry_chats and time.monotonic() >= self.retry_chats[chat_id]) or self.followup_due(chat_id) or self.needs_suggestion(chat_id):
                            self.schedule(chat_id)
                await asyncio.sleep(30)
            except FloodWaitError as exc:
                self.retry_after = time.monotonic() + exc.seconds
                self.error = 'Telegram yêu cầu nghỉ; sẽ thử lại sau'
            except Exception as exc:
                self.connected = False
                self.error = 'Kết nối chưa sẵn sàng: ' + type(exc).__name__
                await asyncio.sleep(15)

    async def stop(self):
        self.stopping = True
        tasks = list(self.jobs.values()) + ([self.worker] if self.worker else [])
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if self.client:
            await self.client.disconnect()


AI_FIELDS = ('model', 'backup_model', 'style', 'styles', 'enabled', 'vision')


class SharedAI:
    def __init__(self, engines):
        self.engines = engines
        self.lock = asyncio.Lock()
        # Migrate from Telegram preferences, conservatively preserving any AI-off switch.
        values = {k: getattr(engines[0].config, k) for k in AI_FIELDS}
        values['enabled'] = all(e.config.enabled for e in engines)
        self.values = values
        for e in engines:
            e.shared_ai = self
            merged = e.config.model_copy(update={**values, 'global_ai': False}, deep=True)
            if merged != e.config:
                e.persist_settings(merged)

    async def save(self, settings):
        async with self.lock:
            root = self.engines[0]
            values = {k: getattr(settings, k) for k in AI_FIELDS}
            if settings.enabled:
                if not root.models:
                    await root.load_models()
                if settings.model not in root.models or (settings.backup_model and settings.backup_model not in root.models):
                    raise ValueError('Model không có trong danh sách proxy')
            # Obtain all enable baselines before changing any account's configuration.
            baselines = []
            for e in self.engines:
                if settings.enabled and not e.config.enabled:
                    for cid in e.config.auto_chats:
                        if cid not in e.chats or not e.connected:
                            raise HTTPException(503, 'Chờ các tài khoản có Tự chat kết nối trước khi bật AI chung.')
                        if await e.refresh(cid) is None:
                            raise HTTPException(409, 'Có tin mới khi bật AI. Hãy thử lưu lại.')
                        baselines.append((e, cid, max((m['id'] for m in e.chat_state(cid)['messages']), default=0)))
            for e, cid, latest in baselines:
                with closing(sqlite3.connect(e.send_db)) as db, db:
                    db.execute('INSERT INTO auto_seen VALUES (?,?) ON CONFLICT(chat_id) DO UPDATE SET message_id=MAX(message_id,excluded.message_id)', (cid,latest))
            previous = [(e,e.config.model_copy(deep=True)) for e in self.engines]
            try:
                for e in self.engines:
                    e.persist_settings(e.config.model_copy(update={**values,'global_ai':False},deep=True))
            except OSError:
                for e,old in previous:
                    e.persist_settings(old)
                raise
            self.values = values
            for e in self.engines:
                e.settings_revision += 1
                for cid in list(e.states):
                    e.invalidate(cid)
                if settings.enabled:
                    for cid in e.config.watched:
                        e.schedule(cid)


def create_app(engine, token=None, start_engine=True, threads_engine=None, threads_inbox_engine=None, zalo_engine=None, zalo_second_engine=None):

    if zalo_engine or zalo_second_engine:
        SharedAI([engine] + [e for e in (zalo_engine,zalo_second_engine) if e])

    @asynccontextmanager
    async def lifespan(app):
        if start_engine:
            engine.worker = asyncio.create_task(engine.run())
            for companion in (threads_engine, threads_inbox_engine, zalo_engine, zalo_second_engine):
                if companion:
                    companion.worker = asyncio.create_task(companion.run())
        yield
        if start_engine:
            await engine.stop()
            for companion in (threads_engine, threads_inbox_engine, zalo_engine, zalo_second_engine):
                if companion:
                    await companion.stop()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=['192.168.50.222', '127.0.0.1', 'localhost', 'testserver'])

    @app.middleware('http')
    async def headers(request, call_next):
        if request.method not in ('GET', 'HEAD', 'OPTIONS'):
            origin = request.headers.get('origin')
            if (request.headers.get('x-requested-with') != 'TelegramReply' or
                    (origin and (urlsplit(origin).scheme not in ('http', 'https') or
                                 urlsplit(origin).netloc != request.headers.get('host')))):
                return Response('Yêu cầu phải xuất phát từ giao diện app', status_code=403)
        try:
            length = int(request.headers.get('content-length', '0'))
        except ValueError:
            return Response(status_code=400)
        if length > (65536 if request.url.path.endswith('/rewrite') else 16384):
            return Response(status_code=413)
        response = await call_next(request)
        response.headers['Cache-Control'] = 'no-store'
        response.headers['X-Content-Type-Options'] = 'nosniff'
        response.headers['X-Frame-Options'] = 'DENY'
        response.headers['Referrer-Policy'] = 'no-referrer'
        response.headers['Content-Security-Policy'] = "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; connect-src 'self'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
        return response

    @app.get('/health')
    async def health():
        return {'ok': True}

    @app.get('/auth/session')
    async def lock_status():
        return {'enabled': False, 'locked': False}

    @app.get('/auth/client.js')
    async def lock_client():
        return FileResponse(Path(__file__).parent / 'static' / 'idle-lock.js', media_type='application/javascript')

    @app.get('/')
    async def index(request: Request):
        if getattr(app.state, 'threads_browse', False) and request.query_params.get('view') != 'comments':
            return FileResponse(Path(__file__).parent / 'static' / 'threads.html')
        return FileResponse(Path(__file__).parent / 'static' / 'index.html')

    @app.get('/settings')
    @app.get('/settings/')
    async def settings_page():
        if getattr(engine, 'shared_ai', None) and engine.shared_ai.engines[0] is not engine:
            return RedirectResponse('/settings/', status_code=307)
        return FileResponse(Path(__file__).parent / 'static' / 'index.html')

    @app.get('/api/state')
    async def state():
        return engine.public_state()

    @app.get('/api/needs-reply')
    async def needs_reply():
        rows = []
        for source, prefix, label in ((engine, '', 'Telegram'), (zalo_engine, '/zalo', 'Zalo 1'),
                                       (zalo_second_engine, '/zalo-2', 'Zalo 2')):
            if source is None:
                continue
            with closing(sqlite3.connect(source.send_db)) as db:
                unread = dict(db.execute('SELECT chat_id, COUNT(*) FROM unread_messages GROUP BY chat_id'))
            for cid, name in source.chats.items():
                if cid in source.hidden_chats:
                    continue
                state = source.states.get(cid) or {}
                messages = state.get('messages') or []
                draft = bool(messages and any(state.get('replies', []))
                             and (not messages[-1]['out'] or state.get('reply_kind') == 'followup'))
                count = unread.get(cid, 0)
                if count or draft:
                    rows.append({'name': name, 'platform': label, 'href': f'{prefix}/?chat={cid}',
                                 'unread_count': count, 'draft_ready': draft,
                                 'activity': source.chat_activity.get(cid, 0)})
        rows.sort(key=lambda row: -row['activity'])
        return {'chats': rows}

    @app.get('/api/stats')
    async def stats():
        rows = []
        for source, label in ((engine, 'Telegram'), (zalo_engine, 'Zalo 1'), (zalo_second_engine, 'Zalo 2')):
            if source is not None:
                rows.append({'platform': label, **source.reply_stats()})
        return {'platforms': rows}

    media_slots = asyncio.Semaphore(3)

    @app.get('/api/chats/{chat_id}/messages/{message_id}/media')
    async def media_preview(chat_id: int, message_id: int):
        if chat_id in engine.hidden_chats or not hasattr(engine, 'media_for_message'):
            raise HTTPException(404, 'Không có ảnh này')
        media = engine.media_for_message(chat_id, message_id)
        if not media:
            raise HTTPException(404, 'Ảnh đã thu hồi hoặc chưa được đồng bộ')
        from media_preview import download_preview
        try:
            async with media_slots:
                content, kind = await asyncio.to_thread(download_preview, media['url'])
        except Exception:
            raise HTTPException(502, 'Chưa tải được ảnh; liên kết có thể đã hết hạn') from None
        if chat_id in engine.hidden_chats or engine.media_for_message(chat_id, message_id) != media:
            raise HTTPException(404, 'Ảnh đã thay đổi hoặc thu hồi')
        return Response(content, media_type=kind)

    @app.get('/api/models')
    async def models():
        try:
            return {'models': await engine.load_models()}
        except Exception:
            raise HTTPException(502, 'Không tải được danh sách model từ proxy')

    @app.post('/api/config')
    async def config(settings: Settings):
        try:
            shared = getattr(engine, 'shared_ai', None)
            if shared and settings.global_ai:
                await shared.save(settings)
            elif shared:
                async with shared.lock:
                    settings = Settings(**{**settings.model_dump(), **shared.values, 'global_ai': False})
                    await engine.save_settings(settings)
            else:
                settings.global_ai = False
                await engine.save_settings(settings)
            return engine.config.model_dump()
        except HTTPException:
            raise
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        except Exception:
            raise HTTPException(503, 'Chưa lưu được cấu hình; kiểm tra kết nối proxy hoặc ổ đĩa')

    def check_chat(chat_id):
        if chat_id not in engine.chats or chat_id in engine.hidden_chats:
            raise HTTPException(404, 'Không có chat riêng này')
        if not engine.connected:
            raise HTTPException(503, 'Nền tảng chưa kết nối')

    @app.get('/api/chat/{chat_id}')
    async def chat(chat_id: int):
        check_chat(chat_id)
        try:
            await engine.refresh_for_view(chat_id)
            snapshot = engine.chat_state(chat_id)
            notification = engine.notification(chat_id)
            notification['unread_through'] = min(notification['unread_through'], max((m['id'] for m in snapshot['messages']), default=0))
            return {**snapshot, **notification,
                    'draft_refs': engine.draft_refs(chat_id, snapshot.get('source_replies', []))}
        except HTTPException:
            raise
        except Exception:
            raise HTTPException(503, 'Chưa tải được hội thoại')

    @app.delete('/api/chat/{chat_id}')
    async def delete_chat(chat_id: int):
        return await engine.delete_chat(chat_id)

    @app.post('/api/chats/restore')
    async def restore_chats():
        return await engine.restore_chats()

    async def manual_generation(chat_id, choice, previous=None, expected_version=None, reply_index=None, action=''):
        check_chat(chat_id)
        shared = getattr(engine, 'shared_ai', None)
        if shared:
            choice = ManualRequest(**{k:v for k,v in shared.values.items() if k in ManualRequest.model_fields and k != 'intent'}, intent=choice.intent)
        try:
            if not engine.models:
                await engine.load_models()
            if choice.model not in engine.models:
                raise HTTPException(400, 'Model không có trong danh sách proxy. Hãy tải lại danh sách.')
            if choice.backup_model and choice.backup_model not in engine.models:
                raise HTTPException(400, 'Model dự phòng không có trong danh sách proxy.')
            refreshed = await engine.refresh(chat_id)
        except HTTPException:
            raise
        except Exception:
            raise HTTPException(503, 'Chưa tải được ngữ cảnh hoặc model. Vui lòng thử lại.')
        if refreshed is None or (expected_version is not None and expected_version != engine.chat_state(chat_id)['version']):
            raise HTTPException(409, 'Hội thoại đã thay đổi. Kiểm tra tin mới trước khi viết lại.')
        if not engine.chat_state(chat_id)['messages']:
            raise HTTPException(400, 'Hội thoại chưa có tin nhắn chữ để tạo gợi ý.')
        followup = engine.chat_state(chat_id).get('reply_kind') == 'followup' or engine.idle_context(chat_id)
        if reply_index is None:
            engine.invalidate(chat_id)
        try:
            if not await engine.generate_once(chat_id, manual=choice, previous=previous, reply_index=reply_index, followup=followup, action=action):
                raise HTTPException(409, 'Ngữ cảnh vừa thay đổi. Bấm tạo lại để dùng tin mới nhất.')
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(502, 'AI chưa tạo được gợi ý (' + type(exc).__name__ + '). Hãy thử lại hoặc đổi model.')
        return {'ok': True}

    @app.post('/api/chat/{chat_id}/generate')
    async def generate(chat_id: int, choice: ManualRequest):
        return await manual_generation(chat_id, choice)

    @app.post('/api/chat/{chat_id}/rewrite')
    async def rewrite(chat_id: int, request: RewriteRequest):
        choice = ManualRequest(model=request.model, backup_model=request.backup_model, style=request.style, styles=request.styles, intent=request.intent)
        return await manual_generation(chat_id, choice, request.previous, request.version, request.reply_index, request.action)

    class ReadRequest(BaseModel):
        model_config = ConfigDict(extra='forbid', strict=True)
        through: int = Field(ge=0)

    @app.post('/api/chat/{chat_id}/read')
    async def read_chat(chat_id: int, request: ReadRequest):
        check_chat(chat_id)
        return engine.mark_read(chat_id, request.through)

    @app.get('/api/chat/{chat_id}/contact')
    async def get_contact(chat_id: int):
        check_chat(chat_id)
        return engine.contact_context(chat_id)

    @app.post('/api/chat/{chat_id}/contact/propose')
    async def propose_contact(chat_id: int):
        check_chat(chat_id)
        return await engine.propose_contact(chat_id)

    @app.put('/api/chat/{chat_id}/contact')
    async def save_contact(chat_id: int, profile: ContactProfile):
        check_chat(chat_id)
        return await engine.update_contact(chat_id, profile=profile)

    @app.delete('/api/chat/{chat_id}/contact')
    async def reset_contact(chat_id: int):
        check_chat(chat_id)
        return await engine.update_contact(chat_id, reset=True)

    @app.delete('/api/chat/{chat_id}/contact/examples/{example_id}')
    async def remove_example(chat_id: int, example_id: int):
        check_chat(chat_id)
        return await engine.update_contact(chat_id, example_id=example_id)

    @app.post('/api/chat/{chat_id}/send')
    async def send(chat_id: int, request: SendRequest):
        check_chat(chat_id)
        return await engine.send(chat_id, request)

    def mount_threads(path, companion):
        threads_app = create_app(companion, start_engine=False)

        if path == '/threads' and threads_inbox_engine and hasattr(threads_inbox_engine, 'browser'):
            threads_app.state.threads_browse = False

            class BrowseRequest(BaseModel):
                model_config = ConfigDict(extra='forbid', strict=True)
                query: str = Field(default='', max_length=120)
                cursor: str = Field(default='', max_length=1100)
                refresh: bool = False

            @threads_app.post('/api/browse')
            async def browse_threads(request: BrowseRequest):
                try:
                    query, cursor = request.query.strip(), request.cursor
                    reason = ''
                    if cursor and not cursor.startswith(('web:', 'api:')):
                        raise HTTPException(409, 'Phiên lướt đã thay đổi. Hãy tải lại từ đầu.')
                    if query and not cursor.startswith('web:') and hasattr(companion, 'search_public'):
                        from threads_api import ThreadsSearchUnavailable
                        try:
                            result = await companion.search_public(query, cursor.removeprefix('api:'))
                            return {**result, 'cursor':'api:' + result['cursor'] if result['cursor'] else ''}
                        except ThreadsSearchUnavailable as exc:
                            if cursor.startswith('api:'):
                                raise HTTPException(409, 'API tìm kiếm vừa thay đổi. Hãy tìm lại từ đầu.') from None
                            reason = str(exc)
                    elif cursor.startswith('api:'):
                        raise HTTPException(409, 'Phiên tìm kiếm API đã hết. Hãy tìm lại từ đầu.')
                    browser = getattr(threads_inbox_engine, 'browse_browser', threads_inbox_engine.browser)
                    extra = {'force': True} if request.refresh else {}
                    result = await browser.browse(query, cursor.removeprefix('web:'), **extra)
                    return {**result, 'source':'web', 'search_note':reason,
                            'cursor':'web:' + result['cursor'] if result['cursor'] else ''}
                except HTTPException:
                    raise
                except Exception:
                    raise HTTPException(503, 'Chưa đọc được Threads. Thử tải lại hoặc mở VNC kiểm tra đăng nhập.') from None

        if hasattr(companion, 'search_public'):
            class SearchRequest(BaseModel):
                model_config = ConfigDict(extra='forbid', strict=True)
                query: str = Field(min_length=1, max_length=120)
                cursor: str = Field(default='', max_length=1000)

            class SelectPostRequest(BaseModel):
                model_config = ConfigDict(extra='forbid', strict=True)
                post_id: str = Field(pattern=r'^\d{1,100}$')

            @threads_app.post('/api/search')
            async def search_posts(request: SearchRequest):
                from threads_api import ThreadsSearchUnavailable
                query = request.query.strip()
                if not query:
                    raise HTTPException(400, 'Nhập từ khóa để tìm bài.')
                try:
                    return await companion.search_public(query, request.cursor)
                except ThreadsSearchUnavailable as exc:
                    raise HTTPException(403, str(exc)) from None

            @threads_app.post('/api/search/deselect')
            async def deselect_post(request: SelectPostRequest):
                return await companion.deselect_public_post(request.post_id)

            @threads_app.post('/api/search/select')
            async def select_post(request: SelectPostRequest):
                return await companion.select_public_post(request.post_id)

        class TargetRequest(BaseModel):
            model_config = ConfigDict(extra='forbid')
            url: str = Field(min_length=1, max_length=1000)

        @threads_app.post('/api/targets')
        async def add_target(request: TargetRequest):
            try:
                return await companion.add_url(request.url)
            except ValueError as exc:
                raise HTTPException(400, str(exc))
            except Exception:
                raise HTTPException(503, 'Chưa thêm được mục Threads. Kiểm tra kết nối tài khoản.')

        if hasattr(companion, 'configure_token'):
            class ConnectionRequest(BaseModel):
                model_config = ConfigDict(extra='forbid')
                access_token: str = Field(min_length=20, max_length=8192)

            @threads_app.post('/api/connection')
            async def connect_threads(request: Request):
                try:
                    payload = ConnectionRequest.model_validate(await request.json())
                    await companion.configure_token(payload.access_token)
                    return {'ok': True}
                except Exception as exc:
                    # Only expose fixed local messages; validation errors may contain the token.
                    safe_errors = {
                        'Token thuộc tài khoản khác; cần tách dữ liệu trước khi đổi tài khoản.',
                        'Chưa xác định chủ dữ liệu đã lưu; chưa thay token.',
                    }
                    if isinstance(exc, ValueError) and str(exc) in safe_errors:
                        raise HTTPException(400, str(exc)) from None
                    raise HTTPException(400, 'Token Threads chưa hợp lệ hoặc thiếu quyền. Kiểm tra token do Meta cấp.')

        app.mount(path, threads_app)

    if not threads_engine and threads_inbox_engine:
        @app.get('/threads')
        @app.get('/threads/')
        async def threads_inbox_redirect():
            return RedirectResponse('/threads-inbox/', status_code=307)
    if threads_engine:
        mount_threads('/threads', threads_engine)
    if threads_inbox_engine:
        mount_threads('/threads-inbox', threads_inbox_engine)
    def mount_zalo(path, companion):
        zalo_app = create_app(companion, start_engine=False)

        @zalo_app.post('/api/login')
        async def login_zalo():
            try:
                return await companion.start_login()
            except Exception:
                raise HTTPException(503, 'Chưa tạo được phiên đăng nhập Zalo. Vui lòng thử lại.') from None

        @zalo_app.post('/api/sync-phone', status_code=202)
        async def sync_phone(request: PhoneSyncRequest = PhoneSyncRequest()):
            return await companion.start_phone_sync(request.model_dump(exclude_unset=True))

        app.mount(path, zalo_app)

    if zalo_engine:
        mount_zalo('/zalo', zalo_engine)
    if zalo_second_engine:
        mount_zalo('/zalo-2', zalo_second_engine)
    return app


def configured_app():
    os.umask(0o077)
    engine = Engine(os.environ.get('DATA_DIR', '/data'), os.environ['PROXY_URL'],
                    os.environ['PROXY_API_KEY'], int(os.environ['TG_API_ID']), os.environ['TG_API_HASH'])
    threads_engine = None
    inbox_engine = None
    zalo_engine = None
    zalo_second_engine = None
    if os.environ.get('THREADS_API_ENABLED'):
        from threads_api import ThreadsAPIEngine
        threads_engine = ThreadsAPIEngine(engine.data_dir / 'threads-api', engine.proxy_url, engine.proxy_key)
    if os.environ.get('THREADS_CDP_URL'):
        from threads_web import ThreadsEngine
        inbox_engine = ThreadsEngine(engine.data_dir / 'threads', engine.proxy_url, engine.proxy_key, 0, '')
    if os.environ.get('ZALO_BRIDGE_URL'):
        from zalo import ZaloEngine
        zalo_engine = ZaloEngine(engine.data_dir / 'zalo', engine.proxy_url, engine.proxy_key,
                                 bridge_url=os.environ['ZALO_BRIDGE_URL'])
    if os.environ.get('ZALO_SECOND_BRIDGE_URL'):
        from zalo import ZaloEngine
        zalo_second_engine = ZaloEngine(engine.data_dir / 'zalo-2', engine.proxy_url, engine.proxy_key,
                                        bridge_url=os.environ['ZALO_SECOND_BRIDGE_URL'])
    for companion in (threads_engine, inbox_engine, zalo_engine, zalo_second_engine):
        if companion:
            if not companion.config_path.exists():
                shared = engine.config.model_dump(exclude={'watched', 'auto_chats'})
                companion.persist_settings(Settings(**shared))
            companion.calls = engine.calls
            companion.semaphore = engine.semaphore
    app = create_app(engine, threads_engine=threads_engine, threads_inbox_engine=inbox_engine, zalo_engine=zalo_engine, zalo_second_engine=zalo_second_engine)
    lock_path = engine.data_dir / 'app-lock.json'
    if lock_path.exists():
        from access_lock import IdleLock
        credential = json.loads(lock_path.read_text('utf-8'))
        # Invalid credentials fail startup instead of silently disabling the lock.
        if len(bytes.fromhex(credential['salt'])) != 16 or len(bytes.fromhex(credential['hash'])) != 64:
            raise ValueError('Invalid app lock configuration')
        app.add_middleware(IdleLock, credential=credential)
    return app
