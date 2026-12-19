import io
import json
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.error import HTTPError
from uuid import uuid4

from fastapi.testclient import TestClient

from ai import ImagesRejected, request_replies
from core import build_prompt, conversation_context, parse_replies
from server import ContactProfile, Engine, ManualRequest, SendRequest, create_app
import test_authored_style as fixtures
from test_authored_style import msg
from zalo import ZaloEngine

REPLIES = ['ừ 7h nha', 'hay để 8h cho thong thả', 'tới liền nè', 'mà ăn gì trước không']
READ = {'wants': 'Muốn chốt giờ gặp', 'unanswered': 'Mấy giờ đi?', 'subtext': ''}
DIRECTIONS = [{'label': 'Đồng ý', 'intent': 'đồng ý 7h'}, {'label': 'Dời giờ', 'intent': 'xin dời sang 8h'},
              {'label': 'Hỏi lại', 'intent': 'hỏi đi đâu'}]
CLEAR = {'guess': 'chưa rõ', 'signals': '', 'confidence': 'thấp'}
CONFIG = ('http://localhost/v1', 'fixture', '', True, 'natural')


def payload(**extra):
    return json.dumps({'mood': CLEAR, 'hold': False, 'replies': REPLIES, 'read': READ,
                       'directions': DIRECTIONS, **extra}, ensure_ascii=False)


class PromptTests(unittest.TestCase):
    def test_local_time_gaps_and_image_markers(self):
        messages = [{'id': 1, 'out': True, 'text': 'đi chưa', 'date': '2026-12-19T01:00:00+00:00'},
                    {'id': 2, 'out': False, 'text': '[Ảnh]', 'is_text': False, 'kind': 'image',
                     'date': '2026-12-19T04:30:00+00:00'}]
        rows = conversation_context(messages, image_ids=[2])
        self.assertEqual(rows[0]['date'], '19/12 08:00')
        self.assertEqual(rows[1]['gap'], 'sau 3 giờ')
        self.assertEqual(rows[1]['attached_image'], 1)
        self.assertNotIn('gap', rows[0])

    def test_personalization_reaches_the_model(self):
        personal = {'edit_examples': [{'ai': 'Dạ vâng ạ', 'self': 'ok'}], 'global_style_samples': ['ừ để tối nha'],
                    'pick_habit': {'chosen': {'1': 4}, 'edited_before_send': 1, 'total': 4},
                    'goal': 'rủ đi cafe thứ 7', 'goal_progress': {'stage': 'lưỡng lự', 'concerns': 'bận', 'next': ''}}
        system, user = build_prompt([], ['natural', 'persuasive'], personalization=personal)
        context = json.loads(user['content'])
        self.assertEqual(context['edit_examples'], [{'ai': 'Dạ vâng ạ', 'self': 'ok'}])
        self.assertNotIn('global_style_samples', context)
        self.assertEqual(context['goal'], 'rủ đi cafe thứ 7')
        self.assertIn('giờ Việt Nam', context['now'])
        for needle in ('"read"', '"directions"', '"goal"', 'nên dừng', 'không nài thêm', 'pick_habit', 'Thuyết phục'):
            self.assertIn(needle, system['content'])
        followup = build_prompt([], 'natural', followup=True, personalization=personal)
        self.assertNotIn('"directions"', followup[0]['content'])
        self.assertNotIn('pick_habit', json.loads(followup[1]['content']))
        public = build_prompt([], 'natural', public_comment=True, personalization=personal)
        self.assertNotIn('goal', json.loads(public[1]['content']))

    def test_images_become_multimodal_content(self):
        messages = [{'id': 5, 'out': False, 'text': '[Ảnh]', 'is_text': False, 'kind': 'image'}]
        image = {'message_id': 5, 'mime': 'image/jpeg', 'data': b'\xff\xd8\xffdata'}
        content = build_prompt(messages, 'natural', personalization={'images': [image]})[1]['content']
        self.assertEqual(content[0]['type'], 'text')
        self.assertTrue(content[1]['image_url']['url'].startswith('data:image/jpeg;base64,'))
        self.assertEqual(json.loads(content[0]['text'])['conversation'][0]['attached_image'], 1)


class ParsingTests(unittest.TestCase):
    def test_reads_notes_directions_and_goal(self):
        result = parse_replies(payload(goal={'stage': 'lưỡng lự', 'concerns': 'sợ kẹt xe', 'next': 'đề xuất quán gần'}))
        self.assertEqual(result.read, READ)
        self.assertEqual(result.directions, DIRECTIONS)
        self.assertEqual(result.goal['stage'], 'lưỡng lự')

    def test_bad_metadata_never_drops_replies(self):
        bad = parse_replies(payload(read={'wants': 3}, directions=[{'label': 'x'}], goal={'stage': 'thắng'}))
        self.assertEqual(bad.replies, REPLIES)
        self.assertIsNone(bad.read)
        self.assertEqual(bad.directions, [])
        self.assertIsNone(bad.goal)
        empty = parse_replies(payload(read={'wants': '', 'unanswered': '', 'subtext': ''}))
        self.assertIsNone(empty.read)


class RequestTests(unittest.TestCase):
    def test_image_refusal_is_reported_separately(self):
        error = HTTPError('http://localhost/v1', 400, 'bad', {}, io.BytesIO(b'{}'))
        images = [{'message_id': 1, 'mime': 'image/png', 'data': b'\x89PNG'}]
        with patch('ai.request_completion', side_effect=error):
            with self.assertRaises(ImagesRejected):
                request_replies(CONFIG, [], personalization={'images': images})
            with self.assertRaises(HTTPError):
                request_replies(CONFIG, [])

    def test_drafts_cannot_copy_other_chats_or_private_notes(self):
        with patch('ai.request_completion', return_value=payload()) as complete:
            request_replies(CONFIG, [], personalization={'global_style_samples': ['Lan có thai']})
            self.assertNotIn('Lan có thai', str(complete.call_args))
        leaked = payload(read=READ | {'subtext': 'có vẻ chưa thật sự muốn đi lắm đâu'},
                         replies=['có vẻ chưa thật sự muốn đi lắm đâu', *REPLIES[1:]])
        with patch('ai.request_completion', return_value=leaked):
            with self.assertRaisesRegex(ValueError, 'nhận xét riêng'):
                request_replies(CONFIG, [])


class EngineTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.ProvenanceTests.asyncSetUp

    async def generate(self, response, **kwargs):
        self.engine.last_call.clear()
        with patch('server.request_replies', return_value=response) as ai:
            self.assertTrue(await self.engine.generate_once(1, manual=ManualRequest(), **kwargs))
        return self.engine.chat_state(1), ai

    async def test_state_carries_notes_and_examples_reach_the_model(self):
        self.engine.learn_edit(1, 'Dạ em xin phép xác nhận ạ', 'ok e')
        state, ai = await self.generate(parse_replies(payload()))
        self.assertEqual((state['read'], state['directions']), (READ, DIRECTIONS))
        personal = ai.call_args.kwargs['personalization']
        self.assertEqual(personal['edit_examples'], [{'ai': 'Dạ em xin phép xác nhận ạ', 'self': 'ok e'}])
        self.assertIn('giờ Việt Nam', personal['now'])
        self.engine.client.messages.append(msg(51, 'tin mới'))
        await self.engine.refresh(1)
        self.assertIsNone(state['read'])
        self.assertEqual(state['directions'], [])

    async def test_goal_progress_is_saved_and_holds_auto_send(self):
        await self.engine.update_contact(1, profile=ContactProfile(goal='rủ đi cafe'))
        progress = {'stage': 'lưỡng lự', 'concerns': 'bận cuối tuần', 'next': 'gợi ý tối thứ 6'}
        state, _ = await self.generate(parse_replies(payload(goal=progress)))
        self.assertEqual(state['goal'], progress)
        self.assertEqual(state['auto_hold_reason'], 'goal')
        self.assertEqual(self.engine.contact_context(1)['goal_progress'], progress)
        _, ai = await self.generate(parse_replies(payload(goal=progress | {'stage': 'đang tiến'})))
        self.assertEqual(ai.call_args.kwargs['personalization']['goal_progress'], progress)
        self.assertNotIn('auto_hold_reason', self.engine.chat_state(1))
        state, _ = await self.generate(parse_replies(payload()))  # goal set but no assessment
        self.assertEqual(state['auto_hold_reason'], 'goal')
        await self.engine.update_contact(1, profile=ContactProfile(goal='xin số điện thoại'))
        self.assertIsNone(self.engine.contact_context(1)['goal_progress'])

    async def test_text_only_model_is_remembered_after_image_refusal(self):
        self.assertFalse(self.engine.config.vision)
        self.engine.config.vision = True
        self.engine.client.messages.append(SimpleNamespace(id=51, raw_text='', out=False, date=msg(0, '').date,
                                                           media=SimpleNamespace(photo=object())))
        await self.engine.refresh(1)
        self.assertEqual(self.engine.chat_state(1)['messages'][-1]['kind'], 'image')
        self.assertTrue(self.engine.can_draft(self.engine.chat_state(1)['messages'][-1]))
        self.engine.load_image = AsyncMock(return_value={'mime': 'image/jpeg', 'data': b'\xff\xd8\xff'})
        calls = []

        def fake(config, messages, previous=None, personalization=None, **kwargs):
            calls.append(len(personalization['images']))
            if personalization['images']:
                raise ImagesRejected('no')
            return parse_replies(payload())
        self.engine.last_call.clear()
        with patch('server.request_replies', side_effect=fake):
            self.assertTrue(await self.engine.generate_once(1, manual=ManualRequest()))
            self.engine.last_call.clear()
            self.assertTrue(await self.engine.generate_once(1, manual=ManualRequest()))
        self.assertEqual(calls, [1, 0, 0])
        self.engine.config.vision = False
        self.assertFalse(self.engine.can_draft(self.engine.chat_state(1)['messages'][-1]))

    async def test_choices_habits_and_stats(self):
        engine = self.engine
        for _ in range(3):
            state, _ = await self.generate(parse_replies(payload(best={'slot': 2, 'reason': 'hợp lúc này'})))
            refs = engine.draft_refs(1, state['source_replies'])
            await engine.send(1, SendRequest(text=state['replies'][1], version=state['version'], reply_index=1,
                                             draft_ref=refs[1], request_id=str(uuid4())))
            engine.client.messages.append(msg(engine.client.messages[-1].id + 1, 'ừ'))
            engine.mark_answered(1)
            await engine.refresh(1)
        await engine.send(1, SendRequest(text='tự gõ', version=engine.chat_state(1)['version'], request_id=str(uuid4())))
        habit = engine.pick_habit(1)
        self.assertEqual(habit['chosen']['2'], 3)
        stats = engine.reply_stats()
        self.assertEqual(stats['sources']['suggestion'], 3)
        self.assertEqual(stats['sources']['typed'], 1)
        self.assertEqual(stats['best_hit_rate'], 100)
        self.assertEqual(stats['answered_rate_ai'], 100)
        self.assertIsNone(stats['answered_rate_typed'])  # still inside its 24-hour window
        later = engine.reply_stats(now=time.time() + 90000)
        self.assertEqual(later['answered_rate_typed'], 0)
        _, ai = await self.generate(parse_replies(payload()))
        self.assertEqual(ai.call_args.kwargs['personalization']['pick_habit']['total'], 3)

    async def test_shared_voice_is_numeric_and_scoped(self):
        profile = ContactProfile(relationship='Bạn thân').model_dump()
        self.engine.style_traits(2, profile, ['Lan có thai'] * 5)
        traits = self.engine.style_traits(1, profile, [])
        self.assertEqual(traits['avg_words'], 3)
        self.assertNotIn('Lan', str(self.engine.voice_traits))
        self.assertFalse(self.engine.style_traits(1, dict(profile, relationship='khách'), []))
        await self.engine.update_contact(2, reset=True)
        self.assertFalse(self.engine.style_traits(1, profile, []))

    async def test_images_opt_in_and_replaced(self):
        e = self.engine
        e.load_image = AsyncMock(side_effect=[{'data': b'first'}, {'data': b'new'}])
        messages = [dict(id=4, kind='image', out=False)]
        self.assertFalse(await e.recent_images(1, messages))
        e.load_image.assert_not_awaited()
        e.config.vision = True
        for expected in (b'first', b'new'):
            self.assertEqual((await e.recent_images(1, messages))[0]['data'], expected)

    async def test_burst_counts_last_send_only(self):
        e = self.engine
        for i in range(3):
            e.record_choice(str(i), 1, 1, None, 'suggestion', 'reply')
        e.mark_answered(1)
        e.mark_answered(1)
        stats = e.reply_stats(now=time.time()+90000)
        self.assertEqual(stats['answered_sample_ai'], 1)
        self.assertEqual(stats['answered_rate_ai'], 100)

    async def test_auto_filter_and_rewrite(self):
        e = self.engine
        result = parse_replies(payload(scores=[80,95,83,90], should_reply=True))
        state, _ = await self.generate(result)
        self.assertTrue(e.hold_auto_reply(state))  # manual
        for decision, scores in ((False, result.scores), (None, result.scores), (True, None), (True, [74]*4)):
            state.update(should_reply=decision, scores=scores)
            self.assertTrue(e.hold_auto_reply(state))
        state.update(should_reply=True, scores=result.scores)
        self.assertFalse(e.hold_auto_reply(state))
        self.assertEqual(e.auto_index(state), 1)
        await self.generate(result, previous=['edited', *REPLIES[1:]], reply_index=2)
        self.assertEqual(state['scores'], [None,95,83,90])
        self.assertTrue(e.hold_auto_reply(state))
        e.invalidate(1)
        self.assertIsNone(state['scores'])


class MediaKindTests(unittest.TestCase):
    def test_telegram_media_labels(self):
        sticker = SimpleNamespace(attributes=[SimpleNamespace(alt='😂')])
        cases = [(SimpleNamespace(media=SimpleNamespace(photo=object())), 'image', '[Ảnh]'),
                 (SimpleNamespace(media=object(), sticker=sticker), 'sticker', '[Sticker 😂]'),
                 (SimpleNamespace(media=object(), voice=object()), 'voice', '[Tin nhắn thoại]'),
                 (SimpleNamespace(media=SimpleNamespace(webpage=object())), None, None)]
        for message, kind, label in cases:
            with self.subTest(kind=kind):
                self.assertEqual(Engine.media_kind(message), (kind, label))
        context = Engine.message_context(SimpleNamespace(id=1, out=False, raw_text='', media=SimpleNamespace(photo=1)))
        self.assertEqual((context['kind'], context['text']), ('image', '[Ảnh]'))


class AppTests(unittest.TestCase):
    def test_stats_endpoint_and_shared_vision_setting(self):
        with tempfile.TemporaryDirectory() as d:
            tg = Engine(Path(d) / 'tg', '', '', 0, '')
            zalo = ZaloEngine(Path(d) / 'zalo', '', '', bridge=AsyncMock())
            client = TestClient(create_app(tg, start_engine=False, zalo_engine=zalo))
            self.assertIn('vision', tg.shared_ai.values)
            body = client.get('/api/stats').json()
            self.assertEqual([row['platform'] for row in body['platforms']], ['Telegram', 'Zalo 1'])
            tg.chats, tg.connected, tg.models = {1: 'Fixture'}, True, ['gemini-3.8-flash']
            tg.client = fixtures.FixtureClient([msg(1, 'hello')])
            with patch('server.request_replies', return_value=parse_replies(payload())):
                response = client.post('/api/chat/1/generate', json={'intent': 'đồng ý 7h'},
                                       headers={'X-Requested-With': 'TelegramReply'})
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(client.get('/api/chat/1').json()['directions'], DIRECTIONS)

    def test_zalo_reply_marks_earlier_sends_answered(self):
        with tempfile.TemporaryDirectory() as d:
            zalo = ZaloEngine(Path(d), '', '', bridge=AsyncMock())
            chat = zalo.map_chat('contact', 'Fixture')
            zalo.record_choice('r1', chat, 1, None, 'suggestion', 'reply')
            sent_at = time.time()
            zalo.store_message(chat, {'id': 'old', 'out': False, 'text': 'cũ', 'is_text': True, 'source': 'live',
                                      'timestamp_ms': int((sent_at - 60) * 1000)})
            with closing(sqlite3.connect(zalo.send_db)) as db:
                self.assertIsNone(db.execute('SELECT answered_at FROM send_choices').fetchone()[0])
            zalo.store_message(chat, {'id': 'new', 'out': False, 'text': 'ok', 'is_text': True, 'source': 'live',
                                      'timestamp_ms': int((sent_at + 5) * 1000)})
            with closing(sqlite3.connect(zalo.send_db)) as db:
                self.assertIsNotNone(db.execute('SELECT answered_at FROM send_choices').fetchone()[0])


if __name__ == '__main__':
    unittest.main()
