import json
import unittest
from unittest.mock import patch
from uuid import uuid4

from ai import request_replies
from core import build_prompt, parse_replies
from server import ManualRequest, RewriteRequest, SendRequest
import test_authored_style as fixtures

REPLIES = ['Ừ, tớ hiểu.', 'Cũng còn cách khác đó.', 'Vậy là thêm một vòng gửi xe rồi.', 'Hay thử đổi sang sáng thứ Bảy?']
BEST = {'slot': 4, 'reason': 'Đưa ra lựa chọn cụ thể để nối tiếp câu chuyện.'}


class RecommendationTests(unittest.TestCase):
    def test_four_replies_and_optional_valid_recommendation(self):
        for best, expected in ((BEST, BEST), ({'slot': 5, 'reason': 'x'}, None),
                               ({'slot': True, 'reason': 'x'}, None), (None, None)):
            result = parse_replies(json.dumps({'replies': REPLIES, 'best': best}))
            self.assertEqual(result.replies, REPLIES)
            self.assertEqual(result.best, expected)

    def test_fourth_draft_supported_without_changing_public_threads_count(self):
        RewriteRequest(version=1, previous=REPLIES, reply_index=3, action='natural')
        self.assertIn('không chỉ đổi chữ', build_prompt([], 'natural')[0]['content'])
        self.assertNotIn('"best"', build_prompt([], 'natural', followup=True)[0]['content'])
        self.assertIn('đúng 3 chuỗi', build_prompt([], 'natural', public_comment=True)[0]['content'])
        config = ('http://localhost/v1', 'fixture', '', True, 'natural')
        with patch('ai.request_completion', return_value=json.dumps(REPLIES[:3])):
            self.assertEqual(request_replies(config, [], public_comment=True).replies, REPLIES[:3])
            with self.assertRaises(ValueError):
                request_replies(config, [])
        with patch('ai.request_completion', return_value=json.dumps(REPLIES[:3] + [REPLIES[2].upper()+'!'])):
            with self.assertRaisesRegex(ValueError, 'trùng'):
                request_replies(config, [])

    def test_reason_cannot_be_copied_into_suggestion(self):
        config = ('http://localhost/v1', 'fixture', '', True, 'natural')
        payload = {'replies': [*REPLIES[:3], BEST['reason']], 'best': BEST}
        with patch('ai.request_completion', return_value=json.dumps(payload)):
            with self.assertRaisesRegex(ValueError, 'nhận xét riêng'):
                request_replies(config, [])


class RecommendationFlowTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.ProvenanceTests.asyncSetUp

    async def test_rewrite_and_send_fourth_only_send_reply_text(self):
        engine = self.engine
        with patch('server.request_replies', return_value=parse_replies(json.dumps({'replies': REPLIES, 'best': BEST}))):
            self.assertTrue(await engine.generate_once(1, manual=ManualRequest()))
        state = engine.chat_state(1)
        self.assertEqual(state['best'], BEST)
        newer = REPLIES[:3] + ['Hay tớ gửi hai khung giờ để cậu chọn?']
        engine.last_call.clear()
        with patch('server.request_replies', return_value=parse_replies(json.dumps({'replies': newer, 'best': BEST}))):
            self.assertTrue(await engine.generate_once(1, manual=ManualRequest(), previous=REPLIES, reply_index=3))
        self.assertEqual(state['replies'], newer)
        refs = engine.draft_refs(1, state['source_replies'])
        await engine.send(1, SendRequest(text=newer[3], version=state['version'], draft_ref=refs[3],
                                         reply_index=3, request_id=str(uuid4())))
        self.assertEqual(engine.client.messages[-1].raw_text, newer[3])
        self.assertEqual(state['replies'], [*REPLIES[:3], ''])
        self.assertIsNone(state.get('best'))
