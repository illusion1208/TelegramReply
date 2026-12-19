import sqlite3
import unittest
from contextlib import closing
from unittest.mock import patch

import test_authored_style as fixtures
from core import ReplyResult
from server import Settings, AUTO_QUIET_SECONDS, AUTO_CANCEL_SECONDS


class QuietTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.ProvenanceTests.asyncSetUp

    async def run_burst(self, outgoing):
        engine = self.engine
        engine.config = Settings(watched=[1], auto_chats=[1])
        engine.schedule = lambda chat_id: None
        engine.pending.add(1)
        with closing(sqlite3.connect(engine.send_db)) as db, db:
            db.execute('INSERT INTO auto_seen VALUES (1,49)')
        waits = []

        async def sleep(seconds):
            waits.append(seconds)
            if waits.count(1) == 4 and seconds == 1:
                engine.client.messages.append(fixtures.msg(51, 'second', out=outgoing))
                await engine.refresh(1)

        result = ReplyResult(['one', 'two', 'three', 'four'], hold=False, scores=[77,78,94,81], should_reply=True)
        with patch('server.asyncio.sleep', side_effect=sleep), patch('server.request_replies', return_value=result) as ai:
            await engine._process(1)
        return ai, waits

    async def test_burst_restarts_wait_before_generation(self):
        ai, waits = await self.run_burst(False)
        ai.assert_called_once()
        self.assertEqual([m['id'] for m in ai.call_args.args[1][-2:]], [50, 51])
        self.assertEqual(waits.count(1), 4 + AUTO_QUIET_SECONDS)
        self.assertEqual(waits[-1], AUTO_CANCEL_SECONDS)
        self.assertEqual(self.engine.client.messages[-1].raw_text, 'three')
        with closing(sqlite3.connect(self.engine.send_db)) as db:
            self.assertEqual(db.execute('SELECT slot,source FROM send_choices').fetchone(), (3,'auto'))

    async def test_phone_reply_cancels_generation(self):
        ai, waits = await self.run_burst(True)
        ai.assert_not_called()
        self.assertEqual(len(self.engine.client.messages), 51)
        self.assertEqual(waits.count(1), 4)
