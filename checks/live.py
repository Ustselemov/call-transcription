"""Only for an explicitly reserved empty room. Run inside the meeting container."""
import sys
import base64
import time
import wave
import tempfile
from pathlib import Path
from playwright.sync_api import sync_playwright
from faster_whisper.audio import decode_audio
from meeting_bot import telemost as tm, queue
from meeting_bot.recover_audio import read_verified

url=queue.meeting_url(sys.argv[1])
root=Path('/data')
names=['Тест Анна','Тест Алексей']
actor='selftest'
project='_transcription'
with tempfile.TemporaryDirectory() as tmp, sync_playwright() as pw:
    wav=Path(tmp)/'test.wav'
    audio=decode_audio('/app/meeting_bot/check-speech.webm',sampling_rate=48000)
    with wave.open(str(wav),'wb') as w:
        w.setparams((1,2,48000,0,'NONE','NONE'))
        w.writeframes((audio*30000).astype('<i2').tobytes())
    browser=pw.chromium.launch(args=['--use-fake-device-for-media-stream',
        '--autoplay-policy=no-user-gesture-required','--use-file-for-fake-audio-capture='+str(wav)])
    rooms=[]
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
    for name in names:
        ctx=browser.new_context(locale='ru-RU',permissions=['camera','microphone'])
        sample=base64.b64encode(Path('/app/meeting_bot/check-speech.webm').read_bytes()).decode()
        ctx.add_init_script("""(()=>{
          const media=navigator.mediaDevices;
          if(!media)return;
          const original=media.getUserMedia.bind(media);
          media.getUserMedia=async constraints=>{
            if(!constraints.audio)return original(constraints);
            const ctx=new AudioContext({sinkId:{type:'none'}});
            await ctx.resume();
            const dest=ctx.createMediaStreamDestination(), src=ctx.createBufferSource();
            src.buffer=await ctx.decodeAudioData(Uint8Array.from(atob('SAMPLE'),c=>c.charCodeAt(0)).buffer);
            src.loop=true;src.connect(dest);src.start();
            (window.testSources ||= []).push([ctx,src,dest]);
            if(constraints.video)for(const t of (await original({video:constraints.video})).getVideoTracks())dest.stream.addTrack(t);
            return dest.stream;
          };
        })()""".replace('SAMPLE',sample))
        tm.DISPLAY=name
        for attempt in range(3):
            page=ctx.new_page()
            try:
                room,_=tm.join(page,url,35,lambda:False)
                break
            except tm.MeetingError:
                page.close()
                if attempt==2:raise
        rooms.append(room)
        print('JOIN',name)
        time.sleep(3)
        assert count(room)==len(rooms),'Empty room not confirmed'
    job=queue.enqueue(root,project=project,actor=actor,url=url)
    def status():
        return queue.status(root,job,project,actor)
    assert not status().get('presence_only')
    try:
        for _ in range(100):
            if status()['joined_confirmed']: break
            if status()['status']=='failed': raise RuntimeError(status()['error'])
            time.sleep(1)
        else: raise TimeoutError('Guest not admitted')
        print('BOT_JOINED')
        for i,room in enumerate(rooms):
            room.get_by_test_id('turn-on-mic-button').click(timeout=5000)
            time.sleep(2)
            print('MIC',room.evaluate("""()=>Array.from(document.querySelectorAll('button')).filter(b=>/микро|mic|audio/i.test(b.title+' '+b.dataset.testid)).map(b=>[b.title,b.dataset.testid])"""))
            print('PROMPT',room.locator('body').inner_text()[:600])
            for retry in range(3):
                if not room.get_by_test_id('turn-on-mic-button').is_visible():break
                room.get_by_test_id('turn-on-mic-button').click(timeout=5000)
                time.sleep(1)
            seen=set()
            for _ in range(20):
                time.sleep(1)
                assert count(room)==3,'Room membership changed'
                classes=rooms[1-i].evaluate("""name=>{
                  const result=[];
                  for(let n of document.querySelectorAll('*')){
                    if(n.children.length || n.textContent.trim()!==name || !n.getClientRects().length)continue;
                    for(let j=0;n&&j<8;j++,n=n.parentElement){
                      result.push(j+' '+String(n.className)+' '+n.getAttribute('data-testid'));
                      if(j===6)for(const e of n.querySelectorAll('[class]')){
                        result.push('child '+e.getAttribute('class'));
                      }
                    }
                  }
                  return result;
                }""",names[i])
                for c in set(classes)-seen: print('TILE',c[:300])
                seen.update(classes)
            off=room.get_by_test_id('turn-off-mic-button')
            if off.is_visible(): off.click()
            elif not room.get_by_test_id('turn-on-mic-button').is_visible():
                tm.button(room,'^(выключить|отключить) микрофон').last.click(timeout=3000)
            time.sleep(2)
        queue.stop(root,job,project,actor)
        for _ in range(30):
            if count(rooms[0])==2:
                print('BOT_LEFT_GUESTS_STILL_CONNECTED')
                break
            time.sleep(1)
        else:
            raise TimeoutError('Departure not confirmed')
    finally:
        queue.stop(root,job,project,actor)
        browser.close()
for _ in range(180):
    j=status()
    if j['status']=='done':break
    if j['status'] in ('failed','empty'):raise RuntimeError(j['error'])
    time.sleep(1)
else:raise TimeoutError('ASR')
body,_=read_verified(queue.directory(root)/'results'/job,j)
for s in body['segments']:
    print('SEGMENT',s['start'],s['end'],s['speaker'] if s['speaker'] in names else '?')
assert all(any(s['speaker']==name for s in body['segments']) for name in names)
order=[names.index(s['speaker']) for s in body['segments'] if s['speaker'] in names]
assert order==sorted(order),'Unexpected speaker order'
for name in names:
    text=' '.join(s['text'] for s in body['segments'] if s['speaker']==name).lower().replace('ё','е')
    assert sum(w in text for w in ('встреч','проект','отчет','пятниц','задач','результат'))>=2
print('LIVE_OK',len(order),'named of',len(body['segments']),'segments')
for name in names:
    print('EXAMPLE',name,next(s['text'] for s in body['segments'] if s['speaker']==name))
