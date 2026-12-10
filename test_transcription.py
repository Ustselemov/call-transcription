import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as S
from unittest.mock import patch
from meeting_bot import chat, queue, transcribe as asr


class TestFlow(unittest.TestCase):
    def test_leave_one(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(chat,'ROOT',Path(tmp)), patch.object(chat,'api'):
            db=sqlite3.connect(':memory:')
            self.addCleanup(db.close)
            db.execute('create table calls(id primary key,actor,msg,last,finished)')
            for i in range(3):
                m=dict(chat=dict(id=9,type='private'),message_id=i+1,text=f'https://telemost.yandex.ru/j/1234567{i}')
                chat.handle(db,m,'bot')
            jobs=[queue.claim(tmp,3)['id'] for _ in range(3)]
            def tap(action,msg=5,chat_id=9):
                chat.callback(db,dict(id='q',data=action+'|'+jobs[1],message=dict(chat=dict(id=chat_id),message_id=msg)))
            def flags():
                return [queue.status(tmp,id_,chat.KEY,'9/0')['stop_requested'] for id_ in jobs]
            chat.handle(db,dict(m,text='/stop'),'bot')
            tap('ask')
            tap('no')
            tap('yes')
            tap('yes',6,10)
            self.assertEqual(flags(),[False]*3)
            tap('yes',6)
            tap('yes',6)
            self.assertEqual(flags(),[False,True,False])

    def test_delivery(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(chat,'ROOT',Path(tmp)), patch.object(chat,'api') as api:
            db=sqlite3.connect(':memory:')
            self.addCleanup(db.close)
            db.execute('create table calls(id primary key,actor,msg,last,finished)')
            m=dict(chat=dict(id=9,type='private'),message_id=4,text='https://telemost.yandex.ru/j/12345678')
            chat.handle(db,m,'bot')
            chat.handle(db,m,'bot')
            chat.tick(db)
            job=queue.claim(tmp)
            audio=Path(tmp)/'audio'
            audio.write_bytes(b'sample')
            words=[S(start=i,end=i+1,word=w) for i,w in enumerate(['Да',' нет',' да'])]
            model=S(transcribe=lambda *a,**kw:([S(start=0,end=3,text='Да нет да',words=words)],S(duration=3)))
            ev=[dict(t=i,ui_active_labels=l) for i,l in enumerate([['Ёж 7'],['Anna'],['Anna','Ёж 7']])]
            out=queue.directory(tmp)/'results'/job['id']
            data=asr.transcribe([(audio,0)],project=chat.KEY,meeting_id=job['id'],started_at=queue.now(),
                                result_dir=out,model=model,evidence=ev)
            self.assertEqual([s['speaker'] for s in data['segments']],['Ёж 7','Anna',None])
            queue.finish(tmp,job)
            chat.tick(db)
            chat.tick(db)
            chat.handle(db,dict(m,text='/file',chat=dict(id=10,type='private')),'bot')
            docs=[c for c in api.call_args_list if c.args[0]=='sendDocument']
            self.assertEqual([c.kwargs['chat_id'] for c in docs],[9])

    def test_stale(self):
        s=dict(start=4,end=5)
        asr.assign_names([s],[dict(t=0,ui_active_labels=['А'])])
        self.assertNotIn('speaker',s)
