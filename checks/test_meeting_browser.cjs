// Isolated Chromium media test; embedded page only, no user browser or microphone.
const fs = require("node:fs");
const path = require("node:path");
const { spawn } = require("node:child_process");
const { setTimeout: delay } = require("node:timers/promises");

async function fixture(capture) {
    const stage = name => window.CALLRECTestStage(name);
    // Let Edge finish media device initialization before the first synchronous
    // RTCPeerConnection constructor. Enumeration does not open a device or create a track.
    stage("инициализация списка устройств тестового браузера");
    await navigator.mediaDevices.enumerateDevices();
    stage("единственный участник без приёмников звука");
    const soloButton = document.createElement("button");
    soloButton.setAttribute("aria-label","Участники (1)");
    soloButton.textContent = "Участники";
    document.body.appendChild(soloButton);
    stage("инициализация пустой записи");
    await capture({action:"start",activeSelector:""});
    stage("сбор тишины без входящих дорожек");
    await new Promise(resolve=>setTimeout(resolve,1500));
    const silentPull = await capture({action:"pull"});
    stage("завершение пустой записи");
    const silentTail = await capture({action:"stop"});
    const empty = {solo:silentPull.solo_observed && silentTail.solo_observed,
                   remote:silentPull.ever_remote || silentTail.ever_remote,
                   chunks:[silentPull.chunk,silentTail.chunk]};
    soloButton.remove();
    stage("создание отправляющего RTCPeerConnection");
    const sender = new RTCPeerConnection({iceServers:[]});
    stage("создание принимающего RTCPeerConnection");
    const receiver = new RTCPeerConnection({iceServers:[]});
    const audio = document.createElement("audio");
    const speaking = document.createElement("span");
    speaking.className = "speaking";
    speaking.textContent = "Тестовый участник";
    const participants = document.createElement("button");
    participants.setAttribute("aria-label","Участники (2)");
    document.body.append(audio, speaking, participants);
    stage("генерация PCM 440 Гц");
    const track = new MediaStreamTrackGenerator({kind:"audio"});
    stage("подготовка потока PCM");
    const writer = track.writable.getWriter();
    const generated = new MediaStream([track]);
    const sampleRate = 48000, block = 960;
    let frames=0, closing=false, producerError=null, muted=false;
    async function produceTone() {
        const epoch=performance.now();
        while(!closing) {
            const samples=new Float32Array(block);
            if(!muted) for(let i=0;i<block;i++)samples[i]=0.5*Math.sin(2*Math.PI*440*(frames+i)/sampleRate);
            const packet=new AudioData({format:"f32",sampleRate,numberOfFrames:block,numberOfChannels:1,
                                        timestamp:Math.round(frames*1000000/sampleRate),data:samples});
            try { await writer.write(packet); } finally { packet.close(); }
            frames+=block;
            const wait=Math.max(0, epoch+frames*1000/sampleRate-performance.now());
            await new Promise(resolve=>setTimeout(resolve,wait));
        }
    }
    // Two in-process peers send the synthetic tone over WebRTC; no STUN server or devices.
    stage("прикрепление исходящей дорожки");
    sender.addTrack(track, generated);
    // Send usable candidates as they appear; adapter probes can outlast an already valid local connection.
    const iceErrors=[];
    function forwardIce(from,to) {
        const early=[];
        function send(candidate) {
            to.addIceCandidate(candidate).catch(e=>iceErrors.push(e.name));
        }
        from.onicecandidate=({candidate})=>{
            if(!candidate)return;
            if(to.remoteDescription)send(candidate);
            else early.push(candidate);
        };
        return ()=>early.splice(0).forEach(send);
    }
    const forwardSender=forwardIce(sender,receiver), forwardReceiver=forwardIce(receiver,sender);
    let remote;
    receiver.ontrack=({track})=>{
        remote=track;
        audio.srcObject=new MediaStream([track]);
        audio.muted=true;
        audio.play().catch(()=>{});
    };
    try {
        stage("обмен SDP");
        const offer=await sender.createOffer();
        await sender.setLocalDescription(offer);
        await receiver.setRemoteDescription(offer);
        forwardSender();
        const answer=await receiver.createAnswer();
        await receiver.setLocalDescription(answer);
        await sender.setRemoteDescription(answer);
        forwardReceiver();
        // Start the synthetic clock only after both peers have finished setup;
        // the first frame must not race native WebRTC initialization.
        produceTone().catch(error=>{if(!closing)producerError=error});
        stage("ожидание входящего WebRTC-звука");
        for(let i=0;i<120 && (!remote || remote.muted);i++)await new Promise(r=>setTimeout(r,100));
        if(!remote || remote.muted)throw Error("Не поступил синтетический WebRTC-поток. ICE "+receiver.iceConnectionState+"; кандидатов "+
            [sender,receiver].map(peer=>peer.localDescription.sdp.split("a=candidate:").length-1).join("/")+"; ошибки "+iceErrors.join(","));
        if(producerError)throw producerError;
        // The local preview must be excluded even though it has the same source as the sent track.
        const preview=document.createElement("audio");
        preview.srcObject=generated;
        document.body.appendChild(preview);
        stage("инициализация MediaRecorder");
        await capture({action:"start", activeSelector:".speaking"});
        const chunks = [], observations=[], pulls=[];
        let tracks = 0;
        const take = async (action) => {
            const part = await capture({action});
            chunks.push(part.chunk);
            observations.push(...part.observations);
            tracks = Math.max(tracks, part.tracks);
            pulls.push({tracks:part.tracks, audible:part.audible, participants:part.participants});
            if(part.solo_observed || !part.ever_remote) throw Error("После появления участников потеряна история комнаты");
        };
        stage("запись WebM");
        await take("pull");
        for(let i=0; i<10; i++) {
            await new Promise(resolve=>setTimeout(resolve,300));
            await take("pull");
        }
        muted = true;
        participants.setAttribute("aria-label","Участники (1)");
        for(let i=0; i<5; i++) {
            await new Promise(resolve=>setTimeout(resolve,300));
            await take("pull");
        }
        stage("последняя порция WebM");
        await take("stop");
        if(producerError)throw producerError;
        return {chunks, observations, tracks, pulls,empty,clock:frames/sampleRate,settings:remote.getSettings()};
    } finally {
        sender.close();
        receiver.close();
        closing=true;
        track.stop();
        writer.abort().catch(()=>{});
    }
}

async function main() {
    const [executable, temporary] = process.argv.slice(2);
    let fixtureRequests=0;
    const pageUrl="http://127.0.0.1/fixture";
    const fixtureBody=Buffer.from("<!doctype html><meta charset=utf-8><title>CALLREC WebRTC test</title><body>").toString("base64");
    const args = ["--headless=new","--disable-gpu","--disable-sync","--disable-crashpad-for-testing","--disable-extensions",
                  "--no-first-run","--no-default-browser-check","--remote-debugging-port=0","--disable-background-networking",
                  "--allow-loopback-in-peer-connection","--disable-features=WebRtcHideLocalIpsWithMdns",
                  "--use-fake-device-for-media-stream","--disable-audio-input","--disable-audio-output",
                  "--autoplay-policy=no-user-gesture-required","--disable-renderer-backgrounding","--disable-background-timer-throttling",
                  "--user-data-dir="+temporary,"about:blank"];
    const browser = spawn(executable,args,{windowsHide:true,stdio:["ignore","ignore","pipe"]});
    let diagnostic="";
    browser.stderr.on("data",chunk=>{diagnostic=(diagnostic+chunk.toString()).slice(-4000)});
    let ws, serial = 0, stage="запуск Edge", timedOut=false;
    const exited = new Promise(resolve=>browser.once("exit",resolve));
    const calls = new Map();
    const call = (method,params={},sessionId) => new Promise((ok,fail)=>{
        const id=++serial;
        calls.set(id,{ok,fail});
        ws.send(JSON.stringify({id,method,params,sessionId}));
    });
    const timeout = setTimeout(()=>{timedOut=true;ws?.close();browser.kill()},45000);
    try {
        const portFile=path.join(temporary,"DevToolsActivePort");
        let port,endpoint;
        const startup=Date.now();
        while(browser.exitCode===null && !timedOut && Date.now()-startup<20000) {
            try {
                [port,endpoint]=fs.readFileSync(portFile,"utf8").trim().split(/\r?\n/);
                if(/^\d+$/.test(port) && endpoint?.startsWith("/devtools/browser/"))break;
            } catch(error) {
                if(error.code!=="ENOENT" && error.code!=="EBUSY")throw error;
            }
            await delay(80);
        }
        if(!endpoint?.startsWith("/devtools/browser/"))throw Error("Edge не объявил адрес DevTools.");
        stage="соединение с локальной тестовой вкладкой";
        ws=new WebSocket("ws://127.0.0.1:"+port+endpoint);
        await new Promise((ok,fail)=>{ws.onopen=ok;ws.onerror=fail});
        ws.onclose=()=>{const cause=timedOut?"Таймаут 45 с":"Браузер закрыл соединение";
            for(const pending of calls.values())pending.fail(new Error(cause));calls.clear()};
        ws.onmessage=e=>{
            const msg=JSON.parse(e.data), task=calls.get(msg.id);
            if(msg.method==="Fetch.requestPaused" && msg.params.request.url===pageUrl) {
                fixtureRequests++;
                call("Fetch.fulfillRequest",{requestId:msg.params.requestId,responseCode:200,
                    responseHeaders:[{name:"Content-Type",value:"text/html; charset=utf-8"}],body:fixtureBody},msg.sessionId)
                    .catch(()=>{});
            }
            if(msg.method==="Runtime.bindingCalled" && msg.params.name==="CALLRECTestStage")stage=msg.params.payload;
            if(!task)return;
            calls.delete(msg.id);
            if(msg.error)task.fail(new Error(msg.error.message));else task.ok(msg.result);
        };
        const {targetId}=await call("Target.createTarget",{url:"about:blank"});
        const {sessionId}=await call("Target.attachToTarget",{targetId,flatten:true});
        await call("Page.enable",{},sessionId);
        await call("Runtime.enable",{},sessionId);
        // Serve only the fixture HTML through DevTools. WebRTC and media devices stay native.
        await call("Fetch.enable",{patterns:[{urlPattern:pageUrl,requestStage:"Request"}]},sessionId);
        await call("Page.bringToFront",{},sessionId);
        stage="переход к локальной тестовой странице";
        const navigation=await call("Page.navigate",{url:pageUrl},sessionId);
        if(navigation.errorText)throw Error(navigation.errorText+"; запросов к fixture: "+fixtureRequests);
        stage="проверка загруженной страницы и браузерных media API";
        const checks=JSON.stringify(pageUrl);
        let page;
        for(let i=0;i<60;i++) {
            const check=await call("Runtime.evaluate",{expression:
                `({loaded: location.href===${checks} && document.readyState==='complete' && document.title==='CALLREC WebRTC test',
                   secure: window.isSecureContext, media: typeof navigator.mediaDevices?.enumerateDevices==='function',
                   document:document.documentURI===${checks}?'fixture':document.documentURI.split(':')[0],
                   ready:document.readyState})`,
                returnByValue:true},sessionId);
            page=check.result.value;
            if(page?.loaded)break;
            await delay(80);
        }
        if(!fixtureRequests || !page?.loaded || !page.secure || !page.media)
            throw Error("Проверка страницы: "+JSON.stringify(page)+"; запросов к fixture: "+fixtureRequests);
        await call("Runtime.addBinding",{name:"CALLRECTestStage"},sessionId);
        await call("Page.bringToFront",{},sessionId);
        const observe=fs.readFileSync(path.join(__dirname,"..","meeting_bot","receivers.js"),"utf8");
        await call("Runtime.evaluate",{expression:observe},sessionId);
        const code=fs.readFileSync(path.join(__dirname,"..","meeting_bot","capture.js"),"utf8");
        const response=await call("Runtime.evaluate",{expression:"("+fixture.toString()+")("+code+")",awaitPromise:true,returnByValue:true,userGesture:true},sessionId);
        if(response.exceptionDetails)throw new Error(response.exceptionDetails.exception?.description || response.exceptionDetails.text);
        process.stdout.write(JSON.stringify(response.result.value));
    } catch (error) {
        const last=diagnostic.split(/\r?\n/).filter(line=>/error|failed|fatal/i.test(line)).slice(-3);
        for(const line of last)console.error(line.slice(0,240));
        // Keep the actual failure last, including when Chromium emitted long device logs.
        const message=String(error?.message || error).split(/\r?\n/)[0].slice(0,600);
        throw Error("Этап «"+stage+"». "+message+" (HTML-запросов: "+fixtureRequests+")");
    } finally {
        clearTimeout(timeout);
        if(ws?.readyState===WebSocket.OPEN) {
            const closed=call("Browser.close").catch(()=>{});
            await Promise.race([closed,delay(1200)]);
            ws.close();
        }
        if(browser.exitCode===null) {
            await Promise.race([exited,delay(1500)]);
            if(browser.exitCode===null)browser.kill();
            await Promise.race([exited,delay(2500)]);
        }
    }
}
main().catch(e=>{console.error(String(e));process.exitCode=1});
