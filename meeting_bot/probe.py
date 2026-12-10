"""Offline browser recording with two synthetic speaker indicators and real ASR."""
import base64
import tempfile
from pathlib import Path
from playwright.sync_api import sync_playwright
from .telemost import CAPTURE
from .transcribe import transcribe
from .recover_audio import read_verified


def run():
    sample = Path(__file__).with_name("check-speech.webm").read_bytes()
    names = ["Анна Ёлкина", "Test Alex"]
    with sync_playwright() as pw, tempfile.TemporaryDirectory() as tmp:
        browser = pw.chromium.launch(args=["--autoplay-policy=no-user-gesture-required"])
        page = browser.new_page()
        page.set_content('<div data-speaking="true"><span class="display-name">Анна Ёлкина</span></div>')
        page.evaluate("""async raw=>{
          window.ctx=new AudioContext();
          await ctx.resume();
          window.buf=await ctx.decodeAudioData(Uint8Array.from(atob(raw),c=>c.charCodeAt(0)).buffer);
          window.dest=ctx.createMediaStreamDestination();
          window.__CALLRECMeetingRemoteAudio=()=>new Map([['test',dest.stream.getAudioTracks()[0]]]);
        }""",base64.b64encode(sample).decode())
        page.evaluate(CAPTURE,dict(action="start"))
        for name in names:
            page.evaluate("""async name=>{
              document.querySelector('span').innerText=name;
              const s=ctx.createBufferSource(); s.buffer=buf; s.connect(dest);
              await new Promise(resolve=>{s.onended=resolve;s.start(ctx.currentTime+1)});
            }""",name)
            page.wait_for_timeout(800)
        data=page.evaluate(CAPTURE,dict(action="stop"))
        browser.close()
        path=Path(tmp)/"record.webm"
        path.write_bytes(base64.b64decode(data["chunk"]))
        assert not data["remaining"] and not data["encoder_error"]
        print("BROWSER_OK",path.stat().st_size,len(data["observations"]))
        out=Path(tmp)/"output"
        transcribe([(path,0)],project="_transcription",meeting_id="test",started_at=None,
                   evidence=data["observations"],result_dir=out)
        body,rendered=read_verified(out,dict(id="test",project="_transcription"))
        print(rendered)
        for name in names:
            words=" ".join(s["text"] for s in body["segments"] if s["speaker"]==name).lower().replace("ё","е")
            assert sum(w in words for w in ("встреч","проект","отчет","пятниц"))>=2
        print("SPEAKERS_OK")


if __name__=="__main__":
    run()
