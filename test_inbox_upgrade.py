import tempfile
import unittest
from pathlib import Path
from fastapi.testclient import TestClient
from server import Engine, create_app
from zalo import ZaloEngine
from unittest.mock import AsyncMock

class InboxUpgradeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        p = Path(tmp.name)
        self.tg = Engine(p/'tg', '', '', 0, '')
        self.first = ZaloEngine(p/'one', '', '', bridge=AsyncMock())
        self.second = ZaloEngine(p/'two', '', '', bridge=AsyncMock())
        self.client = TestClient(create_app(self.tg, start_engine=False, zalo_engine=self.first, zalo_second_engine=self.second))

    def test_aggregate_is_scoped_sorted_and_reports_only_pending(self):
        for i, engine in enumerate((self.tg,self.first,self.second)):
            engine.chats = {7:f'Fixture {i}',8:'Hidden',9:'Answered'}
            engine.hidden_chats.add(8)
            engine.chat_activity[7] = 10 + i
            engine.incoming_notification(8, 88)
            engine.chat_state(7).update(messages=[{'id':11,'out':False,'text':'Fixture body'}], replies=['Private draft'])
            engine.chat_state(9).update(messages=[{'id':19,'out':True,'text':'sent'}], replies=['Retained draft'])
        self.tg.incoming_notification(7, 11)
        self.second.chat_state(7)['auto_hold_reason'] = 'uncertain'
        response = self.client.get('/api/needs-reply')
        self.assertEqual(response.status_code,200)
        rows = response.json()['chats']
        self.assertEqual([r['href'] for r in rows],['/zalo-2/?chat=7','/zalo/?chat=7','/?chat=7'])
        self.assertEqual([r['unread_count'] for r in rows],[0,0,1])
        self.assertTrue(all(r['draft_ready'] for r in rows))
        self.assertNotIn('Private draft',response.text)
        self.tg.chat_state(7)['replies'] = []
        self.tg.mark_read(7,11)
        self.assertEqual(len(self.client.get('/api/needs-reply').json()['chats']),2)

    def test_validate_range_and_send_only_to_selected_bridge(self):
        headers = {'X-Requested-With':'TelegramReply'}
        self.second.bridge.call = AsyncMock(return_value={'ok':True})
        self.first.bridge.call = AsyncMock()
        for invalid in (0, 91, 15, '30', True):
            resp = self.client.post('/zalo-2/api/sync-phone', json={'days':invalid}, headers=headers)
            self.assertEqual(resp.status_code, 422)
        for valid in (7,30,90):
            resp = self.client.post('/zalo-2/api/sync-phone', json={'days':valid}, headers=headers)
            self.assertEqual(resp.status_code,202)
            self.second.bridge.call.assert_awaited_with('POST','/sync-phone',{'days':valid})
        self.assertEqual(self.second.bridge.call.await_count,3)
        self.first.bridge.call.assert_not_awaited()

    def test_zalo_open_uses_local_history_while_bridge_unavailable(self):
        chat_id = self.second.map_chat('fixture-contact', 'Fixture')
        self.second.store_message(chat_id, {'id': '101', 'out': False, 'text': 'Tin đã đồng bộ',
                                             'is_text': True})
        self.second.connected = True
        self.second.bridge.call = AsyncMock(side_effect=TimeoutError)
        response = self.client.get(f'/zalo-2/api/chat/{chat_id}')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['messages'][0]['text'], 'Tin đã đồng bộ')
        self.second.bridge.call.assert_not_awaited()
