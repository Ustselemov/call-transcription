"""WSL orchestrator. Use only fresh, private test links in state/synthetic-rooms.txt."""
import concurrent.futures
import hashlib
import json
import os
import re
import subprocess
import sys
import threading
from pathlib import Path

WORDS = [('березы','яблоки','море'), ('гору','помидоры','футбол'), ('газета','кино','шоколад')]
PHRASES = [('высокие берёзы','красные яблоки','на море'),
           ('высокую гору','свежие помидоры','играть в футбол'),
           ('новая газета','смотреть кино','горячий шоколад')]
SENTENCES = [
    ('У нас за окном выросли высокие берёзы','Сегодня в корзине лежат красные яблоки','Завтра мы поедем отдыхать на море'),
    ('Сейчас мы поднимаемся на высокую гору','Сегодня мы купили свежие помидоры','Завтра мы будем играть в футбол'),
    ('На столе лежит новая газета','Сегодня мы будем смотреть кино','Завтра мы будем пить горячий шоколад')]
BASE = ['docker','compose','-p','CALLREC-assistant','exec','-T']


def report(index, **data):
    print(json.dumps(dict(room=index+1,**data),ensure_ascii=False),flush=True)


def gateway(*args):
    flags = []
    if os.environ.get('CALLREC_REAL_INVITES') == '1':
        flags.extend(['-e','CALLREC_REAL_INVITES=1'])
    p = subprocess.run([*BASE,*flags,'telegram','python','-u','-m','checks.telegram_verify',*map(str,args)],
                       capture_output=True,text=True,timeout=310)
    if p.returncode:
        # The verifier prints only sanitized diagnostics.
        print('TELEGRAM_CHECK_FAILED',args[0],p.stderr[-500:],flush=True)
        raise ValueError('Telegram '+args[0])
    return json.loads(p.stdout.splitlines()[-1])


def test(index,url,actor,ready,joined):
    def sync(barrier):
        try:
            barrier.wait(timeout=100)
            return True
        except threading.BrokenBarrierError:
            return False
    p = subprocess.Popen([*BASE,'--index',str(index+1),'meeting','timeout','1400','python',
                          '-u','-m','checks.room',str(index),url],
                          stdin=subprocess.PIPE,stdout=subprocess.PIPE,text=True)
    def respond(payload):
        p.stdin.write(json.dumps(payload)+'\n')
        p.stdin.flush()
    result = None
    try:
        for line in p.stdout:
            event = json.loads(line)
            stage = event['stage']
            report(index,**event)
            if stage == 'ready':
                sync(ready)
                report(index,stage='invite',actor=actor)
                invite = gateway('invite',actor,url)
                report(index,stage='invited',**invite)
                respond(invite)
            elif stage == 'joined':
                concurrent = sync(joined)
                respond(True)
            elif stage == 'leave':
                if index==0 and os.environ.get('CALLREC_UI_EXIT')=='1':
                    import select
                    if select.select([p.stdout],[],[],65)[0]:
                        continue
                report(index,stage='command',**gateway('leave',invite['job'],actor))
            elif stage == 'done':
                other = [w for k,words in enumerate(WORDS) if k!=index for w in words]
                doc = gateway('verify',invite['job'],actor,invite['msg'],*PHRASES[index],*other)
                report(index,stage='readback',**doc)
                content = subprocess.check_output([*BASE,'telegram','cat',
                    '/data/meetings/results/'+invite['job']+'/transcript.txt'],timeout=15)
                assert hashlib.sha256(content).hexdigest()==doc['sha256']
                body = content.decode('utf-8')
                assert 'МСК' in body and 'Пропуск записи' not in body and 'Полнота записи' not in body
                rows = [line for line in body.splitlines() if line.startswith('[')]
                assert rows and all(re.match(r'^\[\d+:\d+:\d+.*?\] \[Спикер [^\]]+\] .+',line) for line in rows)
                def norm(s):
                    return ' '.join(re.findall(r'\w+',s.lower().replace('ё','е')))
                all_speech = norm(' '.join(line.split('] ',2)[-1] for line in rows))
                report(index,stage='clean_txt',ok=True,full_sentences=[
                    all_speech.count(norm(s)) for s in SENTENCES[index]])
                result = dict(concurrent=concurrent,controls_ok=doc['controls_ok'],**event)
        if p.wait() or not result:
            raise ValueError('room incomplete')
        return result
    except Exception as e:
        ready.abort()
        joined.abort()
        report(index,stage='incomplete',reason=type(e).__name__)
        return None
    finally:
        p.stdin.close()
        p.stdout.close()
        try: p.wait(timeout=10)
        except subprocess.TimeoutExpired: p.terminate()


def main(urls):
    if not urls:
        urls = Path('state/synthetic-rooms.txt').read_text('utf-8-sig').split()
    if not 1 <= len(urls) <= 3 or any(not re.fullmatch(
        r'https://telemost\.(?:360\.)?yandex\.(?:ru|com)/j/\d+',u) for u in urls):
        raise ValueError('Expected up to three reserved test links')
    if len({url.split('/')[-1] for url in urls}) != len(urls):
        raise ValueError('Duplicate rooms')
    targets = gateway('targets')
    print('TARGETS',json.dumps(targets),flush=True)
    dm = targets.get('dm') or targets['group']
    actors = [dm,targets.get('group') or dm,dm]
    if not dm: raise ValueError('No authorized chat')
    quick = os.environ.get('CALLREC_QUICK')=='1'
    indices = [0,2] if quick else list(range(len(urls)))
    if quick:
        assert len(urls)==3 and targets.get('group')
        actors[2]=targets['group']
    ready,joined = (threading.Barrier(len(indices)) for _ in range(2))
    with concurrent.futures.ThreadPoolExecutor(len(urls)) as pool:
        futures = [pool.submit(test,i,urls[i],actors[i],ready,joined) for i in indices]
        results = [f.result() for f in futures]
    if len(urls)==1 and results[0]:
        results.append(test(1,urls[0],actors[1],ready,joined))
    hashes = [h for r in results if r for h in r['hashes']]
    success = (len(urls)==3 and targets.get('dm') and targets.get('group')
               and all(r and r['concurrent'] and r['controls_ok'] and r['exit_ok'] and r['names_ok'] for r in results)
               and len(hashes)==len(set(hashes)))
    print(('LIVE_QUICK' if quick else 'LIVE_E2E')+('_OK' if success else '_PARTIAL'),flush=True)
    return 0 if success else 1


if __name__=='__main__':
    sys.exit(main(sys.argv[1:]))
