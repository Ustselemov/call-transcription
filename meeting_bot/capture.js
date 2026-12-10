// Runs in the admitted test meeting only. Reads negotiated inbound tracks in this guest browser.
async ({ action, activeSelector }) => {
  const key = '__CALLRECMeetingCaptureV1';
  const bounded = async (promise, milliseconds, message) => {
    let timer;
    try {
      return await Promise.race([promise,new Promise((_,reject)=>{
        timer=setTimeout(()=>reject(new Error(message)),milliseconds);
      })]);
    } finally { clearTimeout(timer); }
  };
  let state = window[key];
  if (action === 'start') {
    if (state) throw new Error('Already capturing');
    if (typeof window.__CALLRECMeetingRemoteAudio !== 'function') throw new Error('No WebRTC observer');
    const localPeer = window.__CALLRECPrepareMeetingAudio?.();
    const audio = new AudioContext({sinkId:{type:'none'}});
    try {
      await bounded(audio.resume(),6500,'Аудиоконтекст не запустился за 6,5 с.');
    } catch (error) {
      localPeer?.close();
      audio.close().catch(()=>{});
      throw error;
    }
    const destination = audio.createMediaStreamDestination();
    const analyser = audio.createAnalyser();
    analyser.fftSize = 8192;
    const samples = new Float32Array(analyser.fftSize);
    // Keep the encoder clock running during mute and between incoming tracks.
    const clock = audio.createConstantSource();
    clock.offset.value = 0;
    clock.connect(destination);
    clock.start();
    if (audio.state !== 'running' || !MediaRecorder.isTypeSupported('audio/webm;codecs=opus')) {
      localPeer?.close();
      audio.close().catch(()=>{});
      throw new Error('Audio capture unavailable');
    }
    const recorder = new MediaRecorder(destination.stream, {mimeType:'audio/webm;codecs=opus', audioBitsPerSecond:64000});
    state = { audio, recorder, destination, sources:new Map(), chunks:[], observations:[], lastEvidence:'', epoch:performance.now(),
              audible:false, participants:null, error:false, alwaysSolo:true, everRemote:false, lastScan:performance.now(),
              localPeer, lastSound:null };
    window[key] = state;
    state.rescan = () => {
      const current = performance.now();
      const continuous = state.alwaysSolo && current - state.lastScan < 2500;
      state.alwaysSolo = false;
      state.lastScan = current;
      const tracks = window.__CALLRECMeetingRemoteAudio();
      state.interrupted = tracks.interrupted;
      if (tracks.size) state.everRemote = true;
      for (const [id, entry] of state.sources) {
        if (tracks.get(id) !== entry.track) {entry.source.disconnect(); state.sources.delete(id);}
      }
      for (const [id, track] of tracks) {
        if (!state.sources.has(id)) {
          const source = audio.createMediaStreamSource(new MediaStream([track]));
          source.connect(destination);
          source.connect(analyser);
          state.sources.set(id,{track,source});
        }
      }
      const active = [];
      try {
        // Telemost's grid uses a stroke on the speaking tile. CSS suffixes change by build.
        if (!activeSelector) for (const tile of document.querySelectorAll('[class*="rootStroke_"]')) {
          if (!tile.getClientRects().length || getComputedStyle(tile).visibility !== 'visible') continue;
          const names = [...tile.querySelectorAll('[class*="TextName_"]')].filter(n => n.getClientRects().length);
          active.push(names.length === 1 ? names[0].innerText.trim() : '');
        }
        for (const n of document.querySelectorAll(activeSelector || '[data-speaking="true"],[data-is-speaking="true"],[class*="speaking" i],[aria-label^="Говорит "],[aria-label^="Говорит:"],[aria-label^="Speaking:"]')) {
          if (!n.getClientRects().length || getComputedStyle(n).visibility !== 'visible') continue;
          const label = n.getAttribute('aria-label') || '';
          const explicit = /^(?:говорит|speaking)[: ]+(.+)$/i.exec(label);
          if (!activeSelector && !explicit && !n.matches('[data-speaking="true"],[data-is-speaking="true"]')
              && !Array.from(n.classList).some(c=>/(?:^|[_-])speaking(?:__\w+)?$/i.test(c) && !/not|non|inactive/i.test(c))) continue;
          const names = n.querySelectorAll('[data-participant-name],[class*="name" i]');
          const name = explicit?.[1] || n.dataset.participantName ||
            (names.length===1 && (names[0].dataset.participantName || names[0].innerText)) ||
            (activeSelector && (label || n.innerText)) || '';
          active.push(name.trim().slice(0,100));
        }
      } catch { active.length=0; }
      // Only trust an explicit, visible participants control with one unambiguous count.
      const counts = new Set();
      for (const control of document.querySelectorAll('button,[role="button"]')) {
        if (!control.getClientRects().length || getComputedStyle(control).visibility !== 'visible') continue;
        const titles = [control.getAttribute('aria-label'),control.getAttribute('title')];
        const body = (control.innerText || control.textContent || '').trim();
        if (titles.some(title=>/^(?:Участники|Participants)$/i.test(title?.trim())) && /^\d{1,4}$/.test(body)) {
          counts.add(Number(body));
        }
        for (const label of [...titles, body]) {
          const value = label?.trim().replace(/\s+/g,' ');
          const match = /^(?:Участники|Participants)\s*[:,·]?\s*\(?(\d{1,4})\)?$/i.exec(value)
                     || /^(\d{1,4})\s+(?:участник(?:а|ов)?|participants?)$/i.exec(value);
          if (match) counts.add(Number(match[1]));
        }
      }
      state.participants = counts.size === 1 ? [...counts][0] : null;
      state.alwaysSolo = continuous && state.participants === 1 && active.length === 0;
      const snapshot = {track_ids:[...tracks.keys()].slice(0,100).sort(),
        ui_active_labels:tracks.size && !state.interrupted ? active : [], participant_count:state.participants};
      const signature = JSON.stringify(snapshot);
      if (signature !== state.lastEvidence || active.length) {
        state.observations.push({...snapshot, t:(performance.now()-state.epoch)/1000});
        state.lastEvidence = signature;
      }
    };
    state.rescan();
    recorder.ondataavailable = ev => { if (ev.data.size) state.chunks.push(ev.data); };
    recorder.onerror = () => { state.error = true; };
    recorder.start(1000);
    state.levelTimer = setInterval(()=>{
      if (!state.sources.size) return;
      analyser.getFloatTimeDomainData(samples);
      let sum = 0;
      for (const sample of samples) sum += sample*sample;
      if (sum/samples.length > 0.000001) {
        state.audible = true;
        state.alwaysSolo = false;
        state.lastSound = (performance.now()-state.epoch)/1000;
      }
    },100);
    state.timer = setInterval(state.rescan,400);
    return true;
  }
  if (!state) return null;
  if (action === 'stop') {
    clearInterval(state.timer);
    clearInterval(state.levelTimer);
    state.rescan();
    if (state.recorder.state !== 'inactive') {
      try {
        const stopped = new Promise(resolve=>state.recorder.addEventListener('stop',resolve,{once:true}));
        state.recorder.stop();
        await bounded(stopped,5000,'Регистратор не завершил последний блок за 5 с.');
      } finally { state.audio.close().catch(()=>{}); state.localPeer?.close(); }
    }
    else { state.audio.close().catch(()=>{}); state.localPeer?.close(); }
  }
  const count = state.chunks.length;
  const blob = new Blob(state.chunks.slice(0,count));
  const limit = 2*1024*1024;
  const buf = new Uint8Array(await blob.slice(0,limit).arrayBuffer());
  let raw = '';
  for (let i=0; i<buf.length; i+=8192) raw += String.fromCharCode(...buf.subarray(i,i+8192));
  const remaining = blob.size > limit;
  const result = {chunk:btoa(raw), tracks:state.sources.size, observations:state.observations.splice(0), remaining,
                  interrupted:state.interrupted,
                  audible:state.audible,
                  last_audible_age:state.lastSound === null ? null : (performance.now()-state.epoch)/1000-state.lastSound,
                  participants:state.participants,
                  solo_observed:state.alwaysSolo && performance.now()-state.lastScan < 2500,
                  ever_remote:state.everRemote,
                  encoder_error:state.error || (action === 'pull' &&
                    (state.recorder.state !== 'recording' || state.audio.state !== 'running'))};
  state.chunks.splice(0,count);
  if (remaining) state.chunks.unshift(blob.slice(limit));
  state.audible = false;
  if (state.recorder.state === 'inactive' && !remaining && action !== 'pull') delete window[key];
  return result;
}
