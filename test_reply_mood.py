import json
import sqlite3
import unittest
from contextlib import closing
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from fastapi import HTTPException

from ai import request_replies
from core import build_prompt, parse_replies
from server import ManualRequest, SendRequest, Settings
import test_authored_style as fixtures
from test_authored_style import msg

REPLIES = ['Cậu muốn kể thêm không?', 'Tớ nghe đây', 'Nghỉ chút nhé']
DISTRESS = {'guess': 'Có vẻ hụt hẫng', 'signals': 'Hai tin sau khi hẹn bị hủy đều ngắn hơn thường lệ',
            'confidence': 'thấp'}
CLEAR = {'guess': 'chưa rõ', 'signals': '', 'confidence': 'thấp'}


def result(replies=None, mood=DISTRESS, hold=True):
    return parse_replies(json.dumps({'replies': replies or REPLIES, 'mood': mood, 'hold': hold}))


class MoodParsingTests(unittest.TestCase):
    def test_valid_and_legacy_formats(self):
        self.assertEqual(result().mood, DISTRESS)
        self.assertTrue(result().hold)
        legacy = parse_replies(json.dumps(REPLIES))
        self.assertEqual(legacy.replies, REPLIES)
        self.assertIsNone(legacy.mood)
        self.assertTrue(legacy.hold)
        missing = parse_replies(json.dumps({'replies': REPLIES, 'hold': False}))
        self.assertEqual(missing.replies, REPLIES)
        self.assertIsNone(missing.mood)
        self.assertTrue(missing.hold)
        self.assertEqual(result(mood=CLEAR, hold=False).mood, CLEAR)
        self.assertFalse(result(mood=CLEAR, hold=False).hold)

    def test_invalid_metadata_does_not_drop_replies(self):
        for mood in (None, {}, DISTRESS | {'confidence': 'chắc chắn'}, DISTRESS | {'signals': []}):
            with self.subTest(mood=mood):
                self.assertEqual(result(mood=mood, hold=False).replies, REPLIES)
                self.assertIsNone(result(mood=mood, hold=False).mood)
                self.assertTrue(result(mood=mood, hold=False).hold)
        self.assertEqual(result(mood=DISTRESS | {'signals': ''}, hold=False).mood, CLEAR)
        self.assertTrue(result(mood=DISTRESS | {'signals': ''}, hold=False).hold)
        self.assertTrue(result(hold=False).hold)
        uncertain = CLEAR | {'signals': 'Họ nói “mình buồn lắm”'}
        self.assertTrue(result(mood=uncertain, hold=False).hold)

    def test_model_cannot_put_private_note_in_sendable_draft(self):
        raw = json.dumps({'mood': DISTRESS, 'hold': True,
                          'replies': ['Nhận xét: ' + DISTRESS['guess'], *REPLIES[1:], 'Phương án khác']})
        config = ('http://localhost/v1', 'fixture', '', True, 'natural')
        for payload in (raw, json.dumps({'replies': ['Nhận xét riêng: vui', *REPLIES[1:], 'Phương án khác']})):
            with patch('ai.request_completion', return_value=payload):
                with self.assertRaisesRegex(ValueError, 'nhận xét riêng'):
                    request_replies(config, [])

    def test_private_only_prompt_and_guardrails(self):
        private = build_prompt([], 'natural')[0]['content']
        self.assertIn('"mood"', private)
        self.assertIn('trả lời chậm', private)
        self.assertIn('tội lỗi', private)
        for options in ({'followup': True}, {'public_comment': True}):
            prompt = build_prompt([], 'natural', **options)[0]['content']
            self.assertNotIn('"mood"', prompt)


class MoodFlowTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.ProvenanceTests.asyncSetUp

    async def generate(self, response=None, **kwargs):
        self.engine.last_call.clear()
        with patch('server.request_replies', return_value=response or result()):
            self.assertTrue(await self.engine.generate_once(1, manual=ManualRequest(), **kwargs))
        return self.engine.chat_state(1)

    async def test_single_rewrite_new_message_and_manual_send(self):
        state = await self.generate()
        replacement = ['bỏ qua ô này', 'Tớ nghe cậu nói đây', 'bỏ qua ô này']
        drafts = ['đã sửa ô thứ nhất', REPLIES[1], REPLIES[2]]
        await self.generate(result(replies=replacement), previous=drafts, reply_index=1)
        self.assertEqual(state['replies'], [drafts[0], replacement[1], drafts[2]])
        self.assertEqual(state['mood'], DISTRESS)
        self.engine.client.messages.append(msg(51, 'Tin mới'))
        await self.engine.refresh(1)
        self.assertIsNone(state.get('mood'))
        state = await self.generate()
        request = SendRequest(text=state['replies'][0], version=state['version'],
                              reply_index=0, request_id=str(uuid4()))
        await self.engine.send(1, request)
        self.assertEqual(self.engine.client.messages[-1].raw_text, REPLIES[0])
        self.assertNotIn(DISTRESS['guess'], self.engine.client.messages[-1].raw_text)
        self.assertEqual(self.engine.contact_context(1)['profile']['facts'], '')
        self.assertIsNone(state.get('mood'))

    async def test_auto_hold_including_during_wait_and_neutral_send(self):
        engine = self.engine
        engine.config = Settings(watched=[1], auto_chats=[1])
        engine.schedule = lambda chat_id: None
        with closing(sqlite3.connect(engine.send_db)) as db, db:
            db.execute('INSERT INTO auto_seen VALUES (?,?)', (1, 49))
        state = await self.generate()
        with patch('server.asyncio.sleep', new_callable=AsyncMock) as sleep:
            await engine.auto_reply(1)
            sleep.assert_not_awaited()
        self.assertEqual(len(engine.client.messages), 50)
        with self.assertRaises(HTTPException):
            await engine.send(1, SendRequest(text=REPLIES[0], version=state['version'],
                                             request_id=str(uuid4())), automatic=True)

        engine.client.messages.append(msg(51, 'Cậu còn file PDF không?'))
        await engine.refresh(1)
        state = await self.generate(result(mood=CLEAR, hold=False))
        state.update(replies=REPLIES + ['four'], scores=[92,75,77,80], should_reply=True)
        async def detected_during_wait(_):
            state['auto_hold_reason'] = 'mood'
        with patch('server.asyncio.sleep', side_effect=detected_during_wait):
            await engine.auto_reply(1)
        self.assertEqual(len(engine.client.messages), 51)
        state.pop('auto_hold_reason', None)
        with self.assertRaises(HTTPException):
            await engine.send(1, SendRequest(text='Bản nháp đã bị thay', version=state['version'],
                                             request_id=str(uuid4())), automatic=True)
        with patch('server.asyncio.sleep', new_callable=AsyncMock):
            await engine.auto_reply(1)
        self.assertEqual(len(engine.client.messages), 52)
        self.assertEqual(engine.client.messages[-1].raw_text, REPLIES[0])

    async def test_followup_and_public_never_keep_mood(self):
        state = await self.generate(followup=True)
        self.assertIsNone(state.get('mood'))
        with closing(sqlite3.connect(self.engine.send_db)) as db:
            self.assertEqual(json.loads(db.execute('SELECT drafts FROM idle_suggestions').fetchone()[0]), REPLIES)
        for target_type in ('public_post', 'comment', 'post'):
            with self.subTest(target_type=target_type):
                self.engine.targets = {1: {'type': target_type}}
                state = await self.generate()
                self.assertIsNone(state.get('mood'))
                self.assertFalse(state.get('auto_hold_reason'))
