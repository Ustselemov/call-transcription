"""Telegram gateway for the isolated transcription queue."""
import json
import math
import errno
import http.client
import os
import re
import socket
import sqlite3
import time
import uuid
import urllib.request
from pathlib import Path

from . import queue, txt, timings

ROOT = Path('/data')
KEY = '_transcription'
HELP = 'Пришли ссылку Телемоста. В группе отметь меня или ответь на моё сообщение. Предупреди участников о записи. TXT придёт сюда автоматически.\n/status — активные встречи\n/leave — выбрать встречу и вывести бота\n/file — последняя расшифровка\n/retry — повторить распознавание'
LABEL = dict(queued='Ссылка получена', running='Подключаюсь…', recording='На встрече. Идёт запись.',
             processing='Расшифровываю запись…',retrying='Повторяю распознавание…',
             failed='Не удалось завершить расшифровку.',empty='В комнате никого не было.',
             cancelled='Вызов отменён.',done='Расшифровка готова')
TERMINAL = ('done','failed','empty','cancelled')


class NotSubmitted(OSError):
    """Connection failed before any document could have reached Telegram."""


class DocumentConnection(http.client.HTTPSConnection):
    def connect(self):
        try:
            super().connect()
        except OSError as exc:
            raise NotSubmitted() from exc


class DocumentHandler(urllib.request.HTTPSHandler):
    def https_open(self, request):
        return self.do_open(DocumentConnection, request)


def api(method, file=None, filename=None, **payload):
    url = 'https://api.telegram.org/bot'+os.environ['CALLREC_TELEGRAM_TOKEN']+'/'+method
    kind = 'application/json'
    body = json.dumps(payload).encode()
    if file:
        boundary = uuid.uuid4().hex
        kind = 'multipart/form-data; boundary='+boundary
        prefix = '--'+boundary+'\r\nContent-Disposition: form-data; name='
        body = ''.join(prefix+'"'+k+'"\r\n\r\n'+(v if isinstance(v,str) else json.dumps(v))+'\r\n' for k,v in payload.items()).encode()
        body += (prefix+'"document"; filename="'+filename+'"\r\nContent-Type: text/plain; charset=utf-8\r\n\r\n').encode()
        try:
            body += file.read_bytes()+('\r\n--'+boundary+'--\r\n').encode()
        except OSError as exc:
            raise NotSubmitted() from exc
    request = urllib.request.Request(url,body,{'Content-Type':kind})
    opener = urllib.request.build_opener(DocumentHandler()).open if file else urllib.request.urlopen
    with opener(request,timeout=20) as r:
        data = json.load(r)
        if data.get('ok') is not True:
            raise ValueError('Некорректный ответ Telegram.')
        return data['result']


def target(actor):
    chat,topic = map(int,actor.split('/'))
    return dict(chat_id=chat,**({'message_thread_id':topic} if topic else {}))


def send(actor,text,buttons=None,reply=None):
    dest = target(actor)
    if reply:
        dest['reply_parameters'] = dict(message_id=reply,allow_sending_without_reply=True)
    return api('sendMessage',**dest,text=text,reply_markup={'inline_keyboard':[buttons]} if buttons else {'remove_keyboard':True})


def scope(m):
    return f"{m['chat']['id']}/{m.get('message_thread_id',0) if m.get('is_topic_message') else 0}"


def can_leave(j):
    return j['status'] in ('queued','running') and not j['processing_audio'] and not j['stop_requested']


def button(label,action,id_):
    return dict(text=label,callback_data=action+'|'+id_)


def card(actor,j,text,invite=None):
    buttons=[button('Выйти из встречи' if j['joined_confirmed'] else 'Отменить вызов','ask',j['id'])] if can_leave(j) else None
    if invite is None:
        send(actor,text+'\nТелемост '+j['url'].split('/')[-1],buttons)
    else:
        return send(actor,text,buttons,reply=invite)


def callback(db,q):
    m=q.get('message')
    action,_,id_=q.get('data','').partition('|')
    def answer(text):
        try:
            api('answerCallbackQuery',callback_query_id=q['id'],text=text)
        except urllib.error.HTTPError as exc:
            if exc.code!=400: raise
    if not m or action not in ('ask','yes','no'):
        return answer('Открой /status.')
    actor=scope(m)
    if not db.execute('select 1 from calls where actor=? and id=?',(actor,id_)).fetchone():
        return answer('Встреча недоступна в этом чате.')
    j=queue.status(ROOT,id_,KEY,actor)
    if not can_leave(j):
        return answer('Выход уже запрошен или встреча закончилась.')
    if action=='ask':
        answer('Проверь номер встречи.')
        send(actor,'Вывести бота из Телемоста '+j['url'].split('/')[-1]+'?\nУже записанную речь расшифрую. Остальные звонки продолжатся.',
             [button('Да, вывести','yes',id_),button('Оставить','no',id_)])
        return
    # A cancelled confirmation must stay cancelled even with delayed taps.
    db.execute('create table if not exists decisions(actor,msg,choice,primary key(actor,msg))')
    db.execute('insert or ignore into decisions values(?,?,?)',(actor,m['message_id'],action))
    if db.execute('select choice from decisions where actor=? and msg=?',(actor,m['message_id'])).fetchone()[0]!=action:
        return answer('Выбор уже сделан. Открой /status.')
    if action=='yes':
        queue.stop(ROOT,id_,KEY,actor)
        db.execute("insert or replace into leave_cards values(?,?,?,?)",(id_,actor,m['message_id'],''))
        answer('Запрос принят')
        update_leave(db,id_,actor,'Выхожу из встречи…' if j['joined_confirmed'] else 'Отменяю вызов…')
    else:
        answer('Встреча продолжается')
        edit(actor,m['message_id'],'Остаюсь на встрече. Запись продолжается.' if j['joined_confirmed'] else 'Вызов остаётся в силе.')


def edit(actor,msg,text):
    api('editMessageText',chat_id=target(actor)['chat_id'],message_id=msg,
        text=text,reply_markup={'inline_keyboard':[]})


def update_leave(db,id_,actor,text):
    row=db.execute('select msg,body from leave_cards where id=? and actor=?',(id_,actor)).fetchone()
    if not row:
        return False
    if row[1]!=text:
        try:
            edit(actor,row[0],text)
        except Exception as exc:
            # An unavailable confirmation must never block the TXT delivery.
            print('leave edit',type(exc).__name__)
            return False
        db.execute('update leave_cards set body=? where id=?',(text,id_))
    return True


def estimate(seconds,device,profile):
    if not seconds:
        return ''
    minutes=math.ceil(seconds/60)
    if not device or not profile:
        return ''
    low,high=timings.forecast(queue.directory(ROOT),seconds,device,profile)
    duration=f'{minutes} мин' if seconds>=60 else 'меньше минуты'
    return f'\nДлительность записи — {duration}.\nОриентировочное время расшифровки ({"GPU" if device=="cuda" else "CPU"}) — {low}–{high} мин.'


def reaction(actor,msg,emoji):
    try:
        api('setMessageReaction',chat_id=target(actor)['chat_id'],message_id=msg,
            reaction=[dict(type='emoji',emoji=emoji)])
    except Exception:
        pass


def describe(j):
    stage=j['status']
    if stage=='running':
        stage='processing' if j['processing_audio'] else 'recording' if j['joined_confirmed'] else stage
    text=LABEL[stage]
    if stage=='processing' and j.get('stop_requested'):
        text='Вышел из встречи. Расшифровываю запись…'
    elif stage in ('running','recording') and j.get('stop_requested'):
        text='Выхожу из встречи…'
    elif stage=='failed' and j.get('stop_requested') and not j['retained_audio']:
        return stage,'Вызов остановлен. Записи нет.'
    if stage=='processing':
        text+=estimate(j.get('recorded_seconds'),j.get('asr_device'),j.get('asr_profile'))
    if stage=='failed':
        # Only worker-generated summaries, never raw exceptions, URLs or transcripts.
        reason = j.get('error') or ''
        if 'речь отсутствует' in reason:
            text+=' Речь не обнаружена.'
        elif 'Модель' in reason:
            text+=' Модель недоступна.'
        elif j['retained_audio']:
            text+=' Ошибка обработки аудио.'
        elif j['joined_confirmed']:
            text+=' Аудио не обнаружено.'
        else:
            text+=' Не удалось войти в комнату. Проверь ссылку и гостевой вход.'
        if j['retained_audio']:
            text+=' Запись сохранена. Для повтора используй /retry.'
    if j.get('backup_warning') or j.get('low_disk'):
        text+=' Проверь свободное место и резервную копию.'
    return stage,text


def init(db):
    db.execute('create table if not exists calls(id primary key,actor,msg,last,finished)')
    db.execute('create table if not exists leave_cards(id primary key, actor, msg, body)')
    db.execute('create table if not exists cursor(id primary key,offset)')
    db.execute('''create table if not exists outbox(
        id, request integer, actor, msg integer, state, filename, sha256,
        attempts integer default 0, next_at real default 0, problem, notified integer default 0,
        chat_id integer, message_id integer, file_id, file_unique_id, thread_id integer,
        reply_id integer, acknowledged_at real, primary key(id,request))''')


def register(db,id_,actor,msg,request=0):
    with db:
        db.execute("""insert or ignore into outbox(id,request,actor,msg,state)
                      values(?,?,?,?,'pending')""",(id_,request,actor,msg))


def failure(exc,attempts):
    delay = min(300,5*2**min(attempts,6))
    if isinstance(exc,urllib.error.HTTPError):
        if exc.code==429:
            try:
                delay = max(delay,int(json.load(exc)['parameters']['retry_after']))
            except Exception:
                delay = max(delay,60)
            return 'pending',delay
        if 400<=exc.code<500 and exc.code!=408:
            return 'blocked',0
    cause = getattr(exc,'reason',exc)
    if isinstance(cause,(NotSubmitted,ConnectionRefusedError,socket.gaierror)) or (
            isinstance(cause,OSError) and cause.errno in (errno.ENETUNREACH,errno.EHOSTUNREACH)):
        return 'pending',delay
    # The server might have committed the send. Telegram supplies no idempotency key.
    return 'uncertain',0


def receipt(result,dest,msg,filename,size):
    doc = result.get('document') or {}
    chat_id = result.get('chat',{}).get('id')
    message = result.get('message_id')
    thread = result.get('message_thread_id',0) if result.get('is_topic_message') else 0
    reply = result.get('reply_to_message',{}).get('message_id')
    if (chat_id!=dest['chat_id'] or type(message) is not int or message<=0
            or thread!=dest.get('message_thread_id',0)
            or ((chat_id<0 or reply is not None) and reply!=msg)
            or not doc.get('file_id') or not doc.get('file_unique_id')
            or doc.get('file_name')!=filename or doc.get('file_size',size)!=size):
        raise ValueError('Недостоверная квитанция Telegram.')
    return chat_id,message,doc['file_id'],doc['file_unique_id'],thread,reply


def deliver(db,key,actor,msg,attempts):
    id_,request = key
    j = queue.status(ROOT,id_,KEY,actor)
    if j['status']!='done' or j.get('presence_only'):
        return
    try:
        file,filename,digest,_ = txt.prepare(queue.directory(ROOT)/'results'/id_,j)
    except ValueError:
        with db:
            db.execute("update outbox set state='invalid' where id=? and request=?",key)
        return
    size = file.stat().st_size
    dest = target(actor)
    dest['reply_parameters'] = dict(message_id=msg,allow_sending_without_reply=dest['chat_id']>0)
    caption = LABEL['done']
    with db:
        updated = db.execute("""update outbox set state='sending',filename=?,sha256=?,attempts=attempts+1
                                where id=? and request=? and state='pending'""",(filename,digest,*key))
    if not updated.rowcount:
        return
    try:
        result = api('sendDocument',file=file,filename=filename,**dest,caption=caption,protect_content=False)
        ack = receipt(result,dest,msg,filename,size)
    except Exception as exc:
        state,delay = failure(exc,attempts)
        problem = str(exc.code) if isinstance(exc,urllib.error.HTTPError) else type(exc).__name__
        with db:
            db.execute("update outbox set state=?,problem=?,next_at=? where id=? and request=?",
                       (state,problem,time.time()+delay,*key))
        return
    with db:
        db.execute("""update outbox set state='sent',problem=null,chat_id=?,message_id=?,file_id=?,
                      file_unique_id=?,thread_id=?,reply_id=?,acknowledged_at=? where id=? and request=?""",
                   (*ack,time.time(),*key))


def flush(db):
    # Single polling gateway. A previous process that died after committing 'sending'
    # might also have received an acknowledgement that never reached SQLite.
    with db:
        db.execute("update outbox set state='uncertain',problem='Interrupted' where state='sending'")
    for id_,req,actor,msg,attempts in db.execute(
            "select id,request,actor,msg,attempts from outbox where state='pending' and next_at<=?",
            (time.time(),)).fetchall():
        try:
            deliver(db,(id_,req),actor,msg,attempts)
        except Exception as exc:
            print('outbox',type(exc).__name__)
    for id_,req,actor,msg,state,filename in db.execute(
            """select id,request,actor,msg,state,filename from outbox where notified=0
               and state in ('sent','uncertain','blocked','invalid') and next_at<=?""",(time.time(),)).fetchall():
        try:
            if state=='uncertain':
                send(actor,f'Не получил подтверждение доставки {filename}. Если файла нет, ответь на это сообщение командой /file {id_}')
            elif state=='blocked':
                send(actor,f'Telegram отклонил отправку {filename}. Проверь разрешение на отправку файлов и ответь командой /file {id_}')
            elif state=='invalid':
                send(actor,f'Расшифровка пуста или повреждена. Для повтора ответь командой /retry {id_}')
            with db:
                if req==0:
                    db.execute('update calls set finished=1,last=? where id=?',(state,id_))
                db.execute('update outbox set notified=1 where id=? and request=?',(id_,req))
            if not req:
                reaction(actor,msg,'🔥' if state=='sent' else '😢')
        except Exception as exc:
            print('notice',type(exc).__name__)
            with db:
                db.execute('update outbox set next_at=? where id=? and request=?',(time.time()+60,id_,req))


def handle(db,m,username):
    raw=m.get('text','')
    tag=re.compile(r'(?<![\w/@])@'+re.escape(username)+r'(?!\w)',re.I)
    words=tag.sub(' ',raw).strip(' ,:').split()
    if not words:
        return
    actor=scope(m)
    cmd,_,bot=words[0].partition('@') if words[0].startswith('/') else (words[0],'','')
    if bot and bot.casefold()!=username.casefold():
        return
    private=m['chat']['type']=='private'
    author=m.get('reply_to_message',{}).get('from',{})
    reply=author.get('is_bot') and author.get('username','').casefold()==username.casefold()
    if not private and not (bot or tag.search(raw) or reply):
        return
    init(db)
    if cmd in ('/start','/help'):
        return send(actor,HELP)
    if cmd in ('/stop','/leave','/status') or ' '.join(words).lower() in ('выйди','выйди со встречи','выйди из встречи'):
        found=False
        for (id_,) in db.execute('select id from calls where actor=? and finished=0 order by rowid desc',(actor,)):
            j=queue.status(ROOT,id_,KEY,actor)
            if j['status'] not in TERMINAL and (cmd=='/status' or can_leave(j)):
                card(actor,j,describe(j)[1])
                found=True
        if not found:
            send(actor,'Активных встреч в этом чате нет. Последняя расшифровка — /file.')
        return
    if cmd in ('/file','/retry'):
        rows=db.execute('select id,msg,finished from calls where actor=? order by rowid desc',(actor,))
        for id_,invite,finished in rows:
            if len(words)>1 and words[1]!=id_:
                continue
            j=queue.status(ROOT,id_,KEY,actor)
            if cmd=='/file' and j['status']=='done':
                if not finished:
                    return send(actor,'Файл уже в очереди отправки.')
                return register(db,id_,actor,m['message_id'],request=m['message_id'])
            if cmd=='/retry' and (j['status']=='failed' or j['status']=='done' and not queue.valid_result(queue.directory(ROOT)/'results'/id_,j)):
                queue.retry_recording(ROOT,id_,KEY,actor)
                db.execute("update outbox set state='pending',notified=0,next_at=0 where id=? and request=0 and state='invalid'",(id_,))
                db.execute("update calls set finished=0,last='' where id=?",(id_,))
                return
        return send(actor,'Подходящей встречи в этом чате нет.')
    links=[w for w in words if w.startswith('https://telemost.')]
    if not links and cmd!='/join':
        return
    if len(links)!=1:
        return send(actor,HELP)
    msg=m['message_id']
    id_=queue.enqueue(ROOT,project=KEY,actor=actor,url=links[0],event_id=str(msg),
                      creator_uid=m.get('from',{}).get('id'))
    if queue.status(ROOT,id_,KEY,actor).get('presence_only'):
        with queue.db(ROOT) as jobs:
            same = jobs.execute("""select 1 from presence_subscriptions s join jobs j on j.id=s.job
                                   where s.id=? and j.actor=? and j.project=?""",(id_,actor,KEY)).fetchone()
        if same:
            return reaction(actor,msg,'👀')
        return send(actor,'Бот уже вызван. Файл придёт в чат первого вызова.')
    db.execute("insert or ignore into calls values(?,?,?,'',0)",(id_,actor,msg))
    reaction(actor,msg,'👀')


def tick(db):
    init(db)
    for id_,actor,msg,last in db.execute('select id,actor,msg,last from calls where finished=0').fetchall():
        try:
            j=queue.status(ROOT,id_,KEY,actor)
            stage,text=describe(j)
            if stage=='done':
                update_leave(db,id_,actor,LABEL['done'])
                register(db,id_,actor,msg)
                continue
            if stage in ('processing','retrying') or stage in TERMINAL:
                edited=update_leave(db,id_,actor,text)
                if stage in TERMINAL and edited:
                    db.execute('update calls set last=?,finished=1 where id=?',(text,id_))
                    reaction(actor,msg,dict(failed='😢',empty='🤔',cancelled='👍').get(stage,'👍'))
                    continue
            if stage=='recording' and can_leave(j):
                text=LABEL['recording']
                if last.startswith(text) or last.startswith('🤝 '+text):
                    continue
                # Commit before sending so a lost response cannot repeat the card.
                with db:
                    db.execute('update calls set last=? where id=?',(text,id_))
                reaction(actor,msg,'🤝')
                try:
                    posted=card(actor,j,text,invite=msg)
                    if isinstance(posted,dict) and posted.get('message_id'):
                        db.execute("insert or ignore into leave_cards values(?,?,?,?)",
                                   (id_,actor,posted['message_id'],text))
                except Exception as exc:
                    if failure(exc,0)[0]=='pending':
                        db.execute('update calls set last=? where id=?',(last,id_))
                    raise
                continue
            if stage not in TERMINAL or text==last:
                continue
            card(actor,j,text,invite=msg)
            db.execute('update calls set last=?,finished=? where id=?',(text,stage in TERMINAL,id_))
            emoji=dict(failed='😢',empty='🤔',cancelled='👍').get(stage)
            if emoji:
                reaction(actor,msg,emoji)
        except Exception as exc:
            print('delivery',type(exc).__name__)
    flush(db)


def main():
    db=sqlite3.connect(queue.directory(ROOT)/'chat.sqlite',isolation_level=None)
    init(db)
    try:
        timings.initialize(queue.directory(ROOT))
    except Exception as exc:
        print('timing history',type(exc).__name__)
    username=api('getMe')['username']
    commands=[dict(command=c,description=d) for c,d in zip(
        ['join','status','leave','file','retry','help'],
        ['Вызвать по ссылке','Активные встречи','Вывести бота из встречи','Получить файл','Повторить распознавание','Помощь'])]
    for audience in ('default','all_private_chats','all_group_chats','all_chat_administrators'):
        api('setMyCommands',commands=commands,scope={'type':audience})
    while True:
        try:
            tick(db)
            offset=(db.execute('select offset from cursor').fetchone() or [0])[0]
            for u in api('getUpdates',offset=offset,timeout=3,allowed_updates=['message','callback_query']):
                m=u.get('message',{})
                try:
                    if 'callback_query' in u:
                        callback(db,u['callback_query'])
                    else:
                        handle(db,m,username)
                except ValueError as exc:
                    if m:
                        send(scope(m),str(exc)[:500])
                except urllib.error.HTTPError as exc:
                    if exc.code not in (400,403):
                        raise
                db.execute('replace into cursor values(1,?)',(u['update_id']+1,))
            Path('/tmp/poll').touch()
        except Exception as exc:
            print('poll',type(exc).__name__)
            time.sleep(4)


if __name__=='__main__':
    main()
