"""Isolated tests. No Telegram traffic, real recordings, or production SQLite files."""
import io
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import urllib.error
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch, Mock

from meeting_bot import chat, queue, transcribe, txt


class TestTXT(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.root = Path(tmp.name)
        self.addCleanup(tmp.cleanup)
        p = patch.object(chat, 'ROOT', self.root)
        p.start()
        self.addCleanup(p.stop)
        self.db = None
        self.restart()
        self.addCleanup(lambda: self.db.close())
        self.docs = []
        self.error = None
        self.api = chat.api
        p = patch.object(chat, 'api', side_effect=self.fake)
        self.mock_api = p.start()
        self.addCleanup(p.stop)

    def restart(self):
        if self.db:
            self.db.close()
        self.db = sqlite3.connect(self.root / 'chat.sqlite', isolation_level=None)
        chat.init(self.db)

    def fake(self, method, **kw):
        if method != 'sendDocument':
            return
        blob = kw['file'].read_bytes()
        self.docs.append((kw, blob))
        if self.error:
            raise self.error
        thread = kw.get('message_thread_id', 0)
        return dict(chat=dict(id=kw['chat_id']), message_id=900+len(self.docs),
                    is_topic_message=bool(thread), message_thread_id=thread,
                    reply_to_message=kw.get('reply_parameters', {}),
                    document=dict(file_id='file', file_unique_id='unique',
                                  file_size=len(blob), file_name=kw['filename']))

    def message(self, dst=12, msg=8, thread=0):
        return dict(chat=dict(id=dst, type='supergroup' if dst<0 else 'private'),
                    message_id=msg, message_thread_id=thread, is_topic_message=bool(thread),
                    text=f'@TestBot https://telemost.yandex.ru/j/100000{msg}')

    def handle(self,m):
        chat.handle(self.db, m, 'TestBot')

    def record(self, m=None):
        self.handle(m or self.message())
        return queue.claim(self.root,3)

    def complete(self,job,empty=False):
        data = dict(project=chat.KEY, meeting_id=job['id'], started_at='2026-12-04T21:31:10+00:00',
                    recordings=[dict(offset=0, duration=7, sha256='0'*64)],
                    segments=[dict(start=n,end=n+1,text=job['id']+' '+word,
                                   speaker_id=None,speaker=name,speaker_source='telemost' if name else None)
                              for n,word,name in [(0,'начало','Аня'),(3,'середина',None),(6,'конец','Лев')]],
                    gaps=[dict(start=1,end=3,reason='Нет аудио')])
        if empty:
            data['segments']=[]
        transcribe.write_result(queue.directory(self.root)/'results'/job['id'],data)
        queue.finish(self.root,job)

    def states(self):
        return [r[0] for r in self.db.execute("SELECT state FROM outbox ORDER BY request")]

    def test_group_requires_explicit_address(self):
        m=self.message(-20)
        for text in ('/status','/join '+m['text'].split()[1],'/help@otherbot','@TestBot_other /file'):
            self.handle(dict(m,text=text))
        self.mock_api.assert_not_called()
        self.handle(dict(m,text='/status@testbot'))
        self.handle(dict(m,text='/help',reply_to_message={'from':dict(is_bot=True,username='testbot')}))
        self.assertEqual(self.mock_api.call_count,2)

    def test_parallel_and_dedup(self):
        messages=[self.message(12),self.message(-44,9,77),self.message(-44,10,88)]
        jobs=[self.record(m) for m in messages]
        self.handle(dict(messages[1],message_id=18))
        self.handle(dict(messages[2],message_id=19,text=messages[1]['text']))
        self.assertEqual(self.db.execute('select count(*) from calls').fetchone()[0],3)
        for job in reversed(jobs):
            self.complete(job)
        chat.tick(self.db)
        self.restart()
        chat.tick(self.db)
        self.assertEqual(self.states(),['sent']*3)
        self.assertEqual(len(self.docs),3)
        for kw,blob in self.docs:
            idx=next(i for i,m in enumerate(messages) if m['message_thread_id']==kw.get('message_thread_id',0))
            m,job=messages[idx],jobs[idx]
            self.assertFalse(kw['protect_content'])
            self.assertNotIn('reply_markup',kw)
            self.assertEqual(kw['reply_parameters']['message_id'],m['message_id'])
            self.assertEqual(kw['reply_parameters']['allow_sending_without_reply'],not idx)
            self.assertEqual(kw['chat_id'],m['chat']['id'])
            self.assertEqual(kw['filename'],"Расшифровка_2026-12-05_00-31-10_МСК.txt")
            content=blob.decode()
            for phrase in ('начало','середина','конец','[Спикер неизвестен]','[Спикер ≈ «Аня»]','[Спикер ≈ «Лев»]','00:00:06'):
                self.assertIn(phrase,content)
            self.assertIn('[00:00:01–00:00:03] [Пропуск записи]',content)
            self.assertNotIn('Нет аудио',content)
            self.assertEqual(kw['caption'],chat.LABEL['done'])
            for j in jobs:
                self.assertEqual(content.count(j['id']),3 if j==job else 0)
            ack=self.db.execute('SELECT sha256,chat_id,file_id FROM outbox WHERE id=?',(job['id'],)).fetchone()
            self.assertEqual(ack,(sha256(blob).hexdigest(),kw['chat_id'],'file'))

    def test_leave_progress_survives_restart(self):
        m=self.message(-40,thread=7)
        j=self.record(m)
        folder=queue.directory(self.root)/'audio'/j['id']
        folder.mkdir(parents=True,exist_ok=True)
        (folder/'capture-start.json').write_text('{"joined_confirmed":true}')
        chat.tick(self.db)
        chat.callback(self.db,dict(message=dict(m,message_id=88),id='q',data='yes|'+j['id']))
        self.restart()
        (folder/'capture-complete.json').write_text(
            '{"started_at":"2026-12-01T10:00:00Z","ended_at":"2026-12-01T11:00:00Z"}')
        queue.report_asr(self.root,j,'cuda','fast')
        chat.tick(self.db)
        chat.tick(self.db)
        queue.report_asr(self.root,j,'cpu','recovery')
        chat.tick(self.db)
        self.complete(j)
        chat.tick(self.db)
        edits=[c.kwargs for c in self.mock_api.call_args_list if c.args[0]=='editMessageText']
        self.assertEqual([e['message_id'] for e in edits],[88]*4)
        self.assertEqual(edits[0]['text'],'Выхожу из встречи…')
        self.assertIn('60 мин',edits[1]['text'])
        self.assertIn('4–6 мин',edits[1]['text'])
        self.assertIn('GPU',edits[1]['text'])
        self.assertIn('CPU',edits[2]['text'])
        self.assertIn('17–25 мин',edits[2]['text'])
        self.assertEqual(edits[3]['text'],'Расшифровка готова')
        self.assertEqual(chat.LABEL['recording'],'На встрече. Идёт запись.')
        self.assertEqual(len(self.docs),1)

    def test_quiet_flow(self):
        m=self.message(-40)
        self.handle(m)
        chat.tick(self.db)
        j=queue.claim(self.root,3)
        chat.tick(self.db)
        self.handle(dict(m,message_id=19))
        self.handle(dict(m,message_id=20,text='@TestBot спасибо'))
        folder=queue.directory(self.root)/'audio'/j['id']
        folder.mkdir(parents=True,exist_ok=True)
        (folder/'capture-start.json').write_text('{"joined_confirmed":true}')
        chat.tick(self.db)
        self.restart()
        chat.tick(self.db)
        queue.stop(self.root,j['id'],chat.KEY,chat.scope(m))
        chat.tick(self.db)
        (folder/'capture-complete.json').write_text('{}')
        chat.tick(self.db)
        self.complete(j)
        chat.tick(self.db)
        calls=self.mock_api.call_args_list
        msgs=[c for c in calls if c.args[0]=='sendMessage']
        self.assertEqual(len(msgs),1)
        self.assertEqual(msgs[0].kwargs['text'],chat.LABEL['recording'])
        self.assertEqual(msgs[0].kwargs['reply_parameters']['message_id'],m['message_id'])
        self.assertIn('Выйти',msgs[0].kwargs['reply_markup']['inline_keyboard'][0][0]['text'])
        self.assertEqual([c.kwargs['reaction'][0]['emoji'] for c in calls if c.args[0]=='setMessageReaction'],
                         ['👀','👀','🤝','🔥'])
        self.assertEqual(len(self.docs),1)

    def test_empty_room_and_prejoin_do_not_warn(self):
        data=dict(recordings=[dict(offset=15)],
                  gaps=[dict(start=0,end=15,reason='Вход или восстановление связи'),
                        dict(start=99,end=102,reason='Аудиопотоки участников не наблюдались')])
        self.assertFalse(txt.recording_gaps(data))
        data['gaps'].append(dict(start=104,end=109,reason='Вход или восстановление связи'))
        self.assertEqual(txt.recording_gaps(data),[(104,109)])

    def test_restart_during_send(self):
        j=self.record()
        self.complete(j)
        self.error=SystemExit()
        with self.assertRaises(SystemExit):
            chat.tick(self.db)
        self.restart()
        self.assertEqual(self.states(),['sending'])
        self.error=None
        chat.tick(self.db)
        self.assertEqual(self.states(),['uncertain'])
        self.assertEqual(len(self.docs),1)
        manual=dict(self.message(msg=11),text='/file '+j['id'])
        self.handle(manual)
        self.handle(manual)
        chat.tick(self.db)
        self.assertEqual(self.states(),['uncertain','sent'])
        self.assertEqual(len(self.docs),2)

    def test_hard_exit_after_mock_acceptance(self):
        self.complete(self.record())
        child = """
import os,sys,sqlite3
from pathlib import Path
from meeting_bot import chat
chat.ROOT = root = Path(sys.argv[1])
def accepted(method,**kw):
    if method == 'sendDocument':
        (root/'accepted.txt').write_bytes(kw['file'].read_bytes())
        os._exit(67)
chat.api = accepted
chat.tick(sqlite3.connect(root/'chat.sqlite',isolation_level=None))
"""
        result = subprocess.run([sys.executable,'-c',child,str(self.root)],timeout=25)
        self.assertEqual(result.returncode,67)
        self.restart()
        self.assertEqual(self.states(),['sending'])
        chat.tick(self.db)
        self.assertEqual(self.states(),['uncertain'])
        self.assertFalse(self.docs)
        self.assertEqual(sha256((self.root/'accepted.txt').read_bytes()).hexdigest(),
                         self.db.execute('select sha256 from outbox').fetchone()[0])

    def test_offline_and_restart(self):
        self.complete(self.record())
        self.error=urllib.error.URLError(chat.NotSubmitted())
        chat.tick(self.db)
        self.restart()
        self.assertEqual(self.states(),['pending'])
        self.db.execute('UPDATE outbox SET next_at=0')
        self.error=None
        chat.tick(self.db)
        self.assertEqual(self.states(),['sent'])
        self.assertEqual(self.docs[0][1],self.docs[1][1])
        self.assertEqual(chat.failure(TimeoutError(),1)[0],'uncertain')
        flood=urllib.error.HTTPError('',429,'',{},io.BytesIO(b'{"parameters":{"retry_after":80}}'))
        self.assertEqual(chat.failure(flood,0),('pending',80))
        flood.close()

    def test_invalid_receipt(self):
        self.complete(self.record())
        with patch.object(chat,'api',return_value=dict(chat=dict(id=12),message_id=99)):
            chat.tick(self.db)
        self.assertEqual(self.states(),['uncertain'])

    def test_empty(self):
        self.complete(self.record(),empty=True)
        chat.tick(self.db)
        self.assertEqual(self.states(),['invalid'])
        self.assertEqual(len(self.docs),0)

    def test_multipart(self):
        self.complete(self.record(self.message(-44,9,77)))
        chat.tick(self.db)
        kw,blob=self.docs[0]
        opener=Mock()
        opener.open.return_value=io.BytesIO(b'{"ok":true,"result":{}}')
        with patch.dict(os.environ,CALLREC_TELEGRAM_TOKEN='test'), patch('urllib.request.build_opener',return_value=opener):
            self.api('sendDocument',**kw)
        body=opener.open.call_args.args[0].data
        self.assertIn(blob,body)
        self.assertIn(('filename="'+kw['filename']+'"').encode(),body)
        self.assertIn(b'"allow_sending_without_reply": false',body)
