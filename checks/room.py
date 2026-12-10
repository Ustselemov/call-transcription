"""Two synthetic guests. Only for a reserved empty test room. JSON-lines control."""
import base64
import hashlib
import json
import select
import sqlite3
import sys
import time
from contextlib import closing
from pathlib import Path

from playwright.sync_api import sync_playwright
from meeting_bot import telemost as tm, queue
from meeting_bot.recover_audio import read_verified

ROOT = Path('/data')
KEY = '_transcription'
NAMES = ['Тест Анна', 'Тест Алексей']

MEDIA = """(()=>{
  const media=navigator.mediaDevices;
  if(!media)return;
  const original=media.getUserMedia.bind(media), mics=[];
  window.playSample=async sample=>{
    let duration=0;
    for (const [ctx,dest] of mics) {
      if(dest.stream.getAudioTracks()[0].readyState!='live') continue;
      await ctx.resume();
      const buffer=await ctx.decodeAudioData(Uint8Array.from(atob(sample),c=>c.charCodeAt(0)).buffer);
      // Repeat each sentence once to tolerate voice indicator and codec warm-up.
      for(let i=0;i<2;i++) {
        const src=ctx.createBufferSource();src.buffer=buffer;src.connect(dest);
        src.start(ctx.currentTime+i*(buffer.duration+0.35));
      }
      duration=buffer.duration*2+0.35;
    }
    return duration;
  };
  media.getUserMedia=async c=>{
    if(!c.audio)return original(c);
    const ctx=new AudioContext({sinkId:{type:'none'}});
    await ctx.resume();
    const dest=ctx.createMediaStreamDestination();
    const zero=ctx.createConstantSource();zero.offset.value=0;zero.connect(dest);zero.start();
    mics.push([ctx,dest]);
    if(c.video)for(const t of (await original({video:c.video})).getVideoTracks())dest.stream.addTrack(t);
    return dest.stream;
  };
})()"""


def count(room):
    return room.evaluate(r"""()=>{
      for(const b of document.querySelectorAll('button,[role="button"]')){
        if(!b.getClientRects().length)continue;
        for(const s of [b.title,b.getAttribute('aria-label'),b.innerText]){
          if(!s || !/участник|participant/i.test(s))continue;
          const m=(s+' '+b.innerText).match(/\d+/);
          if(m)return Number(m[0]);
        }
      }
      return null;
    }""")


def emit(stage, **kwargs):
    print(json.dumps(dict(stage=stage, **kwargs)), flush=True)


def receive(timeout):
    if not select.select([sys.stdin], [], [], timeout)[0]:
        raise TimeoutError('controller offline')
    return json.loads(sys.stdin.readline())


def run(index, url):
    rooms = []
    job = None
    url = queue.meeting_url(url)
    with queue.db(ROOT) as jobs, closing(sqlite3.connect(queue.directory(ROOT)/'chat.sqlite')) as chat:
        for ident,stage in jobs.execute('select id,status from jobs where url=?',(url,)):
            if stage not in ('done','empty','failed','cancelled') or not chat.execute(
                    'select 1 from synthetic_tests where id=?',(ident,)).fetchone():
                raise AssertionError('Not a reserved test room')
    with sync_playwright() as pw:
        browser = pw.chromium.launch(args=['--use-fake-device-for-media-stream',
                                           '--autoplay-policy=no-user-gesture-required'])
        try:
            for name in NAMES:
                ctx = browser.new_context(locale='ru-RU', permissions=['camera','microphone'])
                ctx.add_init_script(MEDIA)
                tm.DISPLAY = name
                for attempt in range(2):
                    page = ctx.new_page()
                    try:
                        room, _ = tm.join(page,url,35,lambda:False)
                        break
                    except tm.MeetingError:
                        page.close()
                        if attempt: raise
                rooms.append(room)
                time.sleep(3)
                if count(room) != len(rooms):
                    raise AssertionError('Empty test room not confirmed')
            emit('ready')
            invite = receive(480)
            actor = invite['actor']
            expected = hashlib.sha256(json.dumps([KEY, actor, str(invite['msg'])],ensure_ascii=False).encode()).hexdigest()[:32]
            if invite['job'] != expected:
                raise AssertionError('Not a new test invitation')
            status = lambda: queue.status(ROOT, expected, KEY, actor)
            if status().get('presence_only') or status().get('url') != url:
                raise AssertionError('Not a test job')
            job = expected
            for _ in range(150):
                s = status()
                if s['status'] in ('failed','cancelled','empty'):
                    raise AssertionError('Bot join failed')
                if s['joined_confirmed'] and count(rooms[0]) == 3: break
                time.sleep(1)
            else: raise TimeoutError('bot join')
            emit('joined',job=job)
            receive(180)
            for part in range(3):
                room = rooms[part%2]
                if count(room) != 3:
                    raise AssertionError('Room membership changed')
                on = room.get_by_test_id('turn-on-mic-button')
                off = room.get_by_test_id('turn-off-mic-button')
                for _ in range(3):
                    if off.is_visible(): break
                    on.click(timeout=5000)
                    time.sleep(1.5)
                off.wait_for(timeout=5000)
                wav = Path(__file__).with_name(str(index*3+part)+'.wav')
                started = time.monotonic()
                duration = room.evaluate('s=>window.playSample(s)',base64.b64encode(wav.read_bytes()).decode())
                if not duration:
                    raise AssertionError('No synthetic microphone')
                # Conservative start of silence, before the final WAV trailing silence.
                silence = started+duration-1.0
                time.sleep(duration+1)
                off.click(timeout=5000)
                time.sleep(1)
            automatic = index == 1
            emit('silent' if automatic else 'leave')
            deadline = silence + (320 if automatic else 100)
            while time.monotonic() < deadline:
                people = count(rooms[0])
                if people == 2 and count(rooms[1]) == 2: break
                if people and people > 3: raise AssertionError('Unexpected guest')
                time.sleep(.5)
            else: raise TimeoutError('bot departure')
            elapsed = round(time.monotonic()-silence,2)
            emit('left',guests=2,seconds_after_speech=elapsed)
            job = None
        finally:
            if job and not status()['processing_audio']:
                queue.stop(ROOT,job,KEY,actor)
            browser.close()
    for _ in range(360):
        j = status()
        if j['status'] == 'done': break
        if j['status'] in ('failed','empty','cancelled'): raise AssertionError('ASR failed')
        time.sleep(1)
    else: raise TimeoutError('ASR')
    body,_ = read_verified(queue.directory(ROOT)/'results'/expected,j)
    from checks.run_rooms import WORDS
    known = [s for s in body['segments'] if s.get('speaker') in NAMES]
    names_ok = all(any(s['speaker'] == NAMES[k%2] and word in s['text'].lower().replace('ё','е')
                       for s in known) for k,word in enumerate(WORDS[index]))
    reason = body.get('stop_reason')
    emit('done',asr_seconds=body['asr_seconds'],reason=reason,segments=len(body['segments']),
         named_segments=len(known),names_ok=names_ok,gaps=len(body['gaps']),
         audio_seconds=round(sum(r['duration'] for r in body['recordings']),3),
         hashes=[r['sha256'] for r in body['recordings']],
         exit_ok=(elapsed <= 300 and reason == 'silence_limit_300s') if automatic else reason == 'stop_requested')


if __name__ == '__main__':
    try:
        run(int(sys.argv[1]),sys.argv[2])
    except Exception as exc:
        import traceback
        emit('error',kind=type(exc).__name__,line=traceback.extract_tb(exc.__traceback__)[1].lineno,
             detail=str(exc) if type(exc) in (AssertionError,TimeoutError,tm.MeetingError) else '')
        sys.exit(1)
