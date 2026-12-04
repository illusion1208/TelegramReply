import sqlite3
import time
import unittest
from contextlib import closing
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

from core import ReplyResult
from server import Settings
import test_authored_style as fixtures


class IdleFollowupTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.ProvenanceTests.asyncSetUp

    async def test_worker_creates_new_topic_once_after_24_hours_regardless_of_last_sender_or_media(self):
        engine = self.engine
        engine.config = Settings(watched=[1], auto_chats=[1])
        engine.schedule = lambda chat_id: None
        engine.auto_reply = AsyncMock()
        base = int(time.time()) - 90000
        for case, outgoing, last_out, media in (
            ('two unanswered outgoing', True, True, None),
            ('incoming last', True, False, None),
            ('media last', False, True, {'kind': 'sticker'}),
        ):
            with self.subTest(case=case):
                stamp = datetime.fromtimestamp(base, timezone.utc)
                latest = fixtures.msg(101, '' if media else 'Tin cuối', last_out, media)
                latest.date = stamp
                first = fixtures.msg(100, 'Tin trước đó', outgoing)
                first.date = datetime.fromtimestamp(base - 60, timezone.utc)
                engine.client.messages = [first, latest]
                await engine.refresh(1)
                self.assertFalse(engine.followup_due(1, now=base + 86399))
                self.assertTrue(engine.followup_due(1, now=base + 86400))
                result = ReplyResult(['Dạo này sao rồi?', 'Hôm nay thế nào?', 'Bữa nay rảnh không?', 'Hôm nay có gì vui không?'])
                engine.pending.add(1)
                engine.last_call.clear()
                with patch('server.request_replies', return_value=result) as ai, patch('server.asyncio.sleep', new_callable=AsyncMock):
                    await engine._process(1)
                    ai.assert_called_once()
                    self.assertTrue(ai.call_args.kwargs['followup'])
                self.assertEqual(engine.chat_state(1)['reply_kind'], 'followup')
                self.assertFalse(engine.followup_due(1))
                with closing(sqlite3.connect(engine.send_db)) as db:
                    self.assertEqual(db.execute('SELECT suggested FROM idle_suggestions WHERE chat_id=1').fetchone()[0], 1)
                engine.auto_reply.assert_not_awaited()
                base += 10
        engine.client.messages.append(fixtures.msg(102, 'Tin mới hơn'))
        await engine.refresh(1)
        self.assertFalse(engine.followup_due(1))
        self.assertEqual(engine.chat_state(1)['replies'], [])
