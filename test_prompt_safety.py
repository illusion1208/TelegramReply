import json
import unittest
from unittest.mock import patch

from core import build_prompt, parse_replies
from ai import request_replies


def payload(**extra):
    return json.dumps({'replies': ['Một câu', 'Hai câu', 'Ba câu', 'Bốn câu'], **extra}, ensure_ascii=False)


class PromptSafetyTests(unittest.TestCase):
    def test_scores_and_should_reply_validation(self):
        r = parse_replies(payload(scores=[90, 80, 70, 60], should_reply=False,
                                  best={'slot': 2, 'reason': 'Phù hợp'}))
        self.assertEqual(r.scores, [90, 80, 70, 60])
        self.assertIs(r.should_reply, False)
        self.assertIsNone(r.best)
        for scores in ([True, 1, 2, 3], [101, 1, 2, 3], [1, 2, 3], '1234'):
            r = parse_replies(payload(scores=scores, should_reply=1))
            self.assertIsNone(r.scores)
            self.assertIsNone(r.should_reply)
        self.assertIsNone(parse_replies(payload()).should_reply)

    def test_legacy_three(self):
        r = parse_replies(json.dumps(['a', 'b', 'c']))
        self.assertEqual(r.replies, ['a', 'b', 'c'])
        self.assertIsNone(r.scores)

    def test_prompt_only_aggregate_traits(self):
        prompt = build_prompt([], 'natural', personalization={'global_style_samples': ['SECRET OTHER CHAT'],
                                                               'style_traits': {'length': 'short'}})
        self.assertNotIn('SECRET OTHER CHAT', str(prompt))
        self.assertIn('style_traits', str(prompt))
        self.assertIn('should_reply', prompt[0]['content'])
        self.assertIn('scores', prompt[0]['content'])

    def test_prior_private_goal_never_echoed_even_on_followup(self):
        personal = {'goal': 'Mục tiêu riêng', 'goal_progress': {'concerns': 'Lo ngại riêng', 'next': 'Ghi chú bước sau'}}
        for note in [personal['goal'], *personal['goal_progress'].values()]:
            for followup in [True, False]:
                replies = [note, 'B', 'C', 'D']
                raw = json.dumps(replies) if followup else payload(replies=replies, should_reply=True, scores=[99,40,50,60])
                with self.subTest(note=note, followup=followup), patch('ai.request_completion', return_value=raw):
                    with self.assertRaisesRegex(ValueError, 'nhận xét riêng'):
                        request_replies(('http://localhost', 'x', '', True, 'natural'), [], followup=followup, personalization=personal)

    def test_short_private_notes_rejected(self):
        for field, value in [('read', {'wants': 'cần tiền'}),
                             ('goal', {'stage': 'mới', 'concerns': '', 'next': 'gọi lại'}),
                             ('directions', [{'label': 'từ chối', 'intent': 'nói không'},
                                             {'label': 'hẹn sau', 'intent': 'hẹn ngày'}])]:
            data = {'replies': ['Mình cần tiền', 'Bạn gọi lại nhé', 'Mình nói không', 'Để hôm khác'], field: value}
            with self.subTest(field=field), patch('ai.request_completion', return_value=json.dumps(data, ensure_ascii=False)):
                with self.assertRaises(ValueError):
                    request_replies(('http://localhost', 'x', '', True, 'natural'), [])

if __name__ == '__main__':
    unittest.main()
