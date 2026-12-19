import io
import json
import hashlib
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

from fastapi.testclient import TestClient

from ai import MAX_REQUEST_BYTES, MAX_RESPONSE_BYTES, request_completion, request_replies
from core import CONTEXT_LIMIT, build_prompt, parse_memory
from server import ContactProfile, Engine, SendRequest, Settings, create_app
from zalo import ZaloEngine


class FixtureClient:
    def __init__(self, messages):
        self.messages = messages
        self.limits = []

    async def get_messages(self, chat_id, limit):
        self.limits.append(limit)
        return list(reversed(self.messages[-limit:]))

    async def send_message(self, chat_id, text, **kwargs):
        message = msg(self.messages[-1].id + 1, text, out=True)
        self.messages.append(message)
        return message


def msg(mid, text, out=False, media=None):
    return SimpleNamespace(id=mid, raw_text=text, out=out, media=media,
                           date=datetime.now(timezone.utc))


class ProvenanceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name)
        self.engine = Engine(self.path, '', '', 0, '')
        self.engine.client = FixtureClient([msg(i, str(i)) for i in range(1, 51)])
        self.engine.chats = {1: 'Fixture'}
        self.engine.connected = True
        await self.engine.refresh(1)

    def lookup(self, request):
        with closing(sqlite3.connect(self.engine.send_db)) as db:
            return db.execute('SELECT message_id,source FROM sends JOIN send_sources USING(request_id) '
                              'WHERE request_id=?', (request.request_id,)).fetchone()

    async def test_sources_and_full_window_retention(self):
        engine = self.engine
        state = engine.chat_state(1)
        state.update(source_replies=['AI one', 'AI two', 'AI three'], replies=['AI one', 'edited already', 'AI three'])
        refs = engine.draft_refs(1, state['source_replies'])
        request = SendRequest(text='AI one', version=state['version'], reply_index=0, draft_ref=refs[0],
                              request_id=str(uuid4()))
        await engine.send(1, request)
        await engine.send(1, request)  # idempotent, no duplicate platform send
        self.assertEqual(self.lookup(request), (51, 'suggestion'))
        self.assertEqual(state['replies'], ['', 'edited already', 'AI three'])
        self.assertEqual(state['messages'][0]['id'], 2)
        self.assertEqual(len(state['messages']), CONTEXT_LIMIT)
        self.assertEqual(set(engine.client.limits), {CONTEXT_LIMIT})

        # An AI draft retained after a new incoming message is still recognized without trusting client text.
        engine.client.messages.append(msg(52, 'New incoming'))
        await engine.refresh(1)
        stale = SendRequest(text='AI three', version=state['version'], reply_index=2, draft_ref=refs[2],
                            request_id=str(uuid4()))
        await engine.send(1, stale)
        self.assertEqual(self.lookup(stale), (53, 'suggestion'))
        edited = SendRequest(text='I rewrote this', version=state['version'], reply_index=1, draft_ref=refs[1],
                             request_id=str(uuid4()))
        await engine.send(1, edited)
        self.assertEqual(self.lookup(edited), (54, 'edited'))
        typed = SendRequest(text='My text', version=state['version'], request_id=str(uuid4()))
        await engine.send(1, typed)
        self.assertEqual(self.lookup(typed), (55, 'typed'))
        engine.client.messages.append(msg(56, 'Another incoming'))
        await engine.refresh(1)
        state.update(replies=['Auto text', 'B', 'C', 'D'], scores=[90,80,70,60], should_reply=True)
        engine.config = Settings(watched=[1], auto_chats=[1])
        auto = SendRequest(text='Auto text', version=state['version'], request_id=str(uuid4()))
        await engine.send(1, auto, automatic=True)
        self.assertEqual(self.lookup(auto), (57, 'auto'))
        self.assertEqual(await engine.style_samples(1), ['I rewrote this', 'My text'])
        self.assertEqual(await engine.style_samples(1, False), ['My text'])
        self.assertEqual([m['source'] for m in state['messages'] if m['out']],
                         ['suggestion', 'suggestion', 'edited', 'typed', 'auto'])

    async def test_legacy_sources_media_length_and_history(self):
        engine = self.engine
        client = engine.client
        client.messages += [msg(51, 'auto old', True), msg(52, 'old app', True),
                            msg(53, 'write outside the app', True), msg(54, 'media caption', True, object()),
                            msg(55, 'x'*500, True), msg(56, 'unconfirmed send', True)]
        with closing(sqlite3.connect(engine.send_db)) as db, db:
            # Legacy process can still write with its positional four-column SQL.
            db.executemany('INSERT INTO sends VALUES (?,?,?,?)', [
                ('auto', 1, '', 51), ('old', 1, '', 52),
                ('pending', 1, hashlib.sha256(b'unconfirmed send').hexdigest(), None)])
            db.execute('INSERT INTO auto_attempts VALUES (?,?,?)', ('auto', 1, 0))
        engine.style_history = AsyncMock(return_value=[{'id': -i, 'out': True, 'text': f'older {i}'}
                                                       for i in range(1, 66)])
        await engine.refresh(1)
        samples = await engine.style_samples(1)
        self.assertEqual(len(samples), 60)
        self.assertEqual(samples[0], 'older 59')
        self.assertEqual(samples[-1], 'write outside the app')
        self.assertEqual([m['source'] for m in engine.chat_state(1)['messages'] if m['out']],
                         ['auto', 'unknown', 'external', 'external', 'external', 'unknown'])
        await engine.style_samples(1)
        engine.style_history.assert_awaited_once()

    async def test_zalo_receipt_and_event_share_local_id(self):
        bridge = SimpleNamespace(call=AsyncMock())
        zalo = ZaloEngine(self.path / 'zalo', '', '', bridge=bridge)
        chat_id = zalo.map_chat('external-chat')
        zalo.connected = True
        zalo.sync = AsyncMock()
        external_id = '18446744073709551091'
        bridge.call.return_value = {'ok': True, 'message_id': external_id}
        zalo.store_message(chat_id, {'id': '101', 'out': False, 'text': 'Hey', 'is_text': True,
                                     'timestamp_ms': int(time.time()*1000)-1000})
        await zalo.refresh(chat_id)
        state = zalo.chat_state(chat_id)
        state.update(source_replies=['Zalo original'], replies=['Zalo original'])
        request = SendRequest(text='Zalo original', version=state['version'], reply_index=0, request_id=str(uuid4()))
        sent = await zalo.send(chat_id, request)
        echo_id, fresh = zalo.store_message(chat_id, {'id': external_id, 'out': True, 'text': 'Zalo original',
                                                     'is_text': True, 'timestamp_ms': int(time.time()*1000),
                                                     'source': 'live'})
        self.assertFalse(fresh)
        self.assertEqual(sent['message_id'], echo_id)
        stored = await zalo.client.get_messages(chat_id, CONTEXT_LIMIT)
        self.assertEqual([m.id for m in stored if m.out], [echo_id])
        with closing(sqlite3.connect(zalo.send_db)) as db:
            self.assertEqual(db.execute('SELECT message_id FROM sends').fetchone()[0], echo_id)
        self.assertEqual(await zalo.style_samples(chat_id), [])


class MemoryAndPromptTests(unittest.TestCase):
    def test_proposal_is_read_only_until_saved(self):
        with tempfile.TemporaryDirectory() as d:
            engine = Engine(Path(d), '', '', 0, '')
            engine.chats = {1: 'contact'}
            engine.connected = True
            engine.client = FixtureClient([msg(1, 'Fixture')])
            profile = ContactProfile(self_pronoun='tôi', facts='saved')
            client = TestClient(create_app(engine, start_engine=False))
            path = '/api/chat/1/contact'
            headers = {'X-Requested-With': 'TelegramReply'}
            self.assertEqual(client.put(path, json=profile.model_dump(), headers=headers).status_code, 200)
            proposed = {'facts': 'new', 'open_topics': 'still open'}
            with patch('server.request_contact_memory', return_value=proposed) as call:
                response = client.post(path + '/propose', headers=headers)
            self.assertEqual((response.status_code, response.json()), (200, proposed))
            self.assertEqual(call.call_args.args[-1]['facts'], 'saved')
            self.assertEqual(client.get(path).json()['profile']['facts'], 'saved')
            self.assertEqual(client.put(path, json=profile.model_dump() | proposed, headers=headers).status_code, 200)
            self.assertEqual(client.get(path).json()['profile']['facts'], 'new')

    def test_prompt_window_bounds_and_sources(self):
        messages = [{'out': True, 'source': 'suggestion', 'text': '🙂' * 8000,
                     'date': '2026-12-03T00:00:00+00:00'} for _ in range(75)]
        personal = {'profile': {'self_pronoun': 'tôi', 'facts': 'ễ'*1500, 'open_topics': '🙂'*1500},
                    'style_samples': ['🙂'*240]*60, 'intent': 'Không hứa lịch khác'}
        previous = ['🙂'*2000]*3
        prompt = build_prompt(messages, 'natural', previous, personalization=personal)
        payload = json.loads(prompt[1]['content'])
        self.assertEqual(len(payload['conversation']), 50)
        self.assertEqual(payload['conversation'][0]['source'], 'suggestion')
        self.assertEqual(len(payload['style_samples']), 60)
        self.assertEqual(payload['intent'], personal['intent'])
        self.assertIn('không ép cãi', prompt[0]['content'])
        reply = {'choices': [{'finish_reason': 'stop', 'message': {'content': '["a","b","c","d"]'}}]}
        opener = Mock()
        opener.open.return_value = io.BytesIO(json.dumps(reply).encode())
        with patch('ai.urllib.request.build_opener', return_value=opener):
            self.assertEqual(request_replies(('http://localhost/v1', 'test', '', True, 'natural'),
                                             messages, previous, personalization=personal).replies, ['a','b','c','d'])
        self.assertLess(len(opener.open.call_args.args[0].data), MAX_REQUEST_BYTES)
        self.assertRaises(ValueError, request_completion, 'http://localhost/v1', 'x', '', ['x'*MAX_REQUEST_BYTES], .2)
        opener.open.return_value = io.BytesIO(b'x'*(MAX_RESPONSE_BYTES+1))
        with patch('ai.urllib.request.build_opener', return_value=opener):
            self.assertRaisesRegex(ValueError, 'quá lớn', request_completion, 'http://localhost/v1', 'x', '', [], .2)
        self.assertRaises(ValueError, parse_memory, '{"facts":"a","open_topics":[]}')
