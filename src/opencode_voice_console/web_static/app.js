'use strict';
const $ = id => document.getElementById(id);
const browser = sessionStorage.lokiBrowser || (sessionStorage.lokiBrowser = crypto.randomUUID());
const client = sessionStorage.lokiClient || (sessionStorage.lokiClient = crypto.randomUUID());
function tellBackend(capturing) {
  fetch('/api/client/heartbeat', {method:'POST', headers:{'Content-Type':'application/json'},
    body:JSON.stringify({id:client, capturing:!!capturing})}).catch(()=>{});
}
function leaveBackend() {
  fetch('/api/client/leave', {method:'POST', headers:{'Content-Type':'application/json'},
    body:JSON.stringify({id:client}), keepalive:true}).catch(()=>{});
}
tellBackend(false);
setInterval(()=>tellBackend(!!stream), 4000);
window.addEventListener('pagehide', leaveBackend);
let selected = '', generation = '', refreshEpoch = 0, pending = [], sending = false;
async function api(path, body) {
  const r = await fetch(path, body ? {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body)} : {});
  const data = await r.json(); if (!r.ok) throw new Error(data.error || 'Connection failed'); return data;
}
const errors = new Map();
function renderErrors() { $('error').textContent = [...errors.values()].join('\n'); }
function showError(e, source='operation') { errors.set(source, e.message); renderErrors(); }
function clearError(source) { errors.delete(source); renderErrors(); }
function stopAudio() { window.dispatchEvent(new Event('loki-stop-audio')); api('/api/audio/cancel',{}).catch(()=>{}); }
async function select() {
  const epoch = ++refreshEpoch; stopAudio(); speechBaseline=true; generation = ''; selected = $('sessions').value;
  $('history').replaceChildren(); $('pending').replaceChildren(); $('title').textContent = 'Loading session';
  delete $('history').dataset.signature;
  delete $('pending').dataset.signature;
  $('activity').textContent = '';
  const binding = await api('/api/select', {browser, session:selected});
  if (epoch !== refreshEpoch) return;
  generation = binding.generation; sessionStorage.lokiSession = selected; await state();
}
async function sessions() {
  const rows = await api('/api/sessions'); const old = selected || sessionStorage.lokiSession;
  $('sessions').replaceChildren(...rows.map(s => {const o = document.createElement('option'); o.value=s.id; o.textContent=s.title; return o;}));
  if (rows.some(s => s.id === old)) $('sessions').value = old;
  if ($('sessions').value && (!generation || selected !== $('sessions').value)) await select();
}
const WORKER_STATE_LABELS = {ready:'Worker ready',busy:'Worker active',unavailable:'Worker unavailable',blocked:'Worker blocked'};
function shortWorkerModel(value) {
  const text = String(value || '').split('/').pop().trim();
  return text.length > 30 ? text.slice(0, 29) + '…' : text;
}
function workerModel(data) {
  const worker = data.worker || {};
  const preferred = shortWorkerModel(worker.model);
  if (preferred || !data.busy) return preferred;
  const rows = Array.isArray(data.history) ? data.history : [];
  for (let i = rows.length - 1; i >= 0; i--) {
    const row = rows[i];
    if (row && row.route === 'action' && row.worker_model) return shortWorkerModel(row.worker_model);
  }
  return '';
}
function renderWorkerStatus(data) {
  const el = $('worker'); if (!el) return;
  const pending = Array.isArray(data.pending) ? data.pending : [];
  const rows = Array.isArray(data.history) ? data.history : [];
  const worker = data.worker || {};
  const uncertain = rows.some(row => row.state === 'uncertain');
  const model = workerModel(data);
  let text;
  if (pending.length) text = 'Worker awaiting your answer';
  else if (uncertain) text = 'Worker receipt uncertain · not retried';
  else {
    text = WORKER_STATE_LABELS[String(worker.state || '').toLowerCase()]
      || (data.busy ? 'Worker active' : 'Worker idle');
    if (model) text += ' · ' + model;
  }
  el.textContent = text;
  const reason = String(worker.reason || '').trim();
  el.title = [reason, worker.model && worker.model !== model ? worker.model : ''].filter(Boolean).join('\n');
}
async function state() {
  if (!selected || !generation) return;
  const session = selected, epoch = refreshEpoch;
  const data = await api('/api/state?session=' + encodeURIComponent(session));
  if (selected !== session || epoch !== refreshEpoch) return;
  clearError('poll');
  $('connection').textContent = 'Local connection'; $('title').textContent = data.title;
  renderWorkerStatus(data);
  const latestTurn=data.history[data.history.length-1];
  if(!$('activity').dataset.audio) $('activity').textContent=latestTurn?.state==='conversing'
    ? ($('readiness').dataset.shared==='true'?'Waiting for shared model…':'Waiting for a reply…')
    : latestTurn?.state || '';
  // Completed failures remain in history; only unresolved receipts need a persistent banner.
  const uncertain=data.history.find(t=>t.state==='uncertain');
  if(uncertain) showError(new Error(uncertain.result || 'Delivery uncertain. Not retried.'),'turn');
  else clearError('turn');
  observeSpeech(data.history);
  const history=$('history'), signature=JSON.stringify(data.history);
  const follow=history.scrollHeight-history.scrollTop-history.clientHeight<45 || !history.children.length;
  if(history.dataset.signature!==signature) {
  history.dataset.signature=signature;
  history.replaceChildren(...data.history.map(t => {
    const li = document.createElement('li'), who = document.createElement('strong'), text = document.createElement('div'), status = document.createElement('small');
    who.textContent = t.route === 'action' ? 'You → worker' : 'You → Loki'; text.textContent = t.text;
    status.textContent = t.state; li.append(who,text,status);
    if (t.result) {const result=document.createElement('p'); result.textContent=t.result; li.append(result);} return li;
  }));
  if(follow) history.scrollTop=history.scrollHeight;
  }
  $('model').textContent=data.worker ? data.worker.model || '' : data.model || '';
  if(data.messages) $('worker-history').replaceChildren(...data.messages.map(m=>{const p=document.createElement('p');p.textContent=m.role+': '+m.text;return p;}));
  pending = data.pending;
  const pendingSignature=JSON.stringify(pending.map(p=>[p.id,p.fingerprint]));
  if($('pending').dataset.signature!==pendingSignature) {
  const hadPendingState=$('pending').dataset.signature !== undefined;
  $('pending').dataset.signature=pendingSignature;
  if(hadPendingState && pending.length===1 && stream && !muted && !samples) speak(pending[0].spoken);
  $('pending').replaceChildren(...pending.map(p => {
    const article = document.createElement('article'), title=document.createElement('p'); title.textContent=p.spoken; article.append(title);
    const info=document.createElement('small'); info.textContent='Reply to this exact request. Permissions are never approved implicitly.'; article.append(info);
    const input=document.createElement('input'); input.setAttribute('aria-label','Answer to '+p.spoken); article.append(input);
    const send=document.createElement('button'); send.textContent='Answer this request'; send.onclick=()=>submit(input.value,'answer',p); article.append(send); return article;
  }));
  }
}
async function submit(text, route, prompt) {
  if (sending || !generation || !text.trim()) return;
  sending = true; clearError('operation');
  const payload = {browser,session:selected,generation,turn_id:crypto.randomUUID(),text,route,voice:$('voice').value};
  if (prompt) {payload.prompt_id=prompt.id;payload.fingerprint=prompt.fingerprint;}
  // Retain uncertain receipt for inspection, never automatically replay POST.
  sessionStorage.lokiLastSubmission=JSON.stringify(payload);
  try {
    await api('/api/turn',payload);
    if(payload.session!==selected || payload.generation!==generation)return;
    if(!prompt && $('utterance').value===text)$('utterance').value='';
    await state();
  }
  catch(e) { showError(e); } finally {sending=false;}
}
$('sessions').onchange=()=>select().catch(showError);
$('refresh').onclick=()=>sessions().catch(showError);
$('compose').onsubmit=e=>{e.preventDefault();submit($('utterance').value,$('route').value);};
$('stop').onclick=stopAudio;
let stream, audioContext, processor, source, muted=false, speaking, audioEpoch=0, hexBusy=true, hexEpoch=0;
function applyMicGate(){
  if(stream) stream.getAudioTracks().forEach(t=>t.enabled=!muted && !hexBusy);
  $('mute').textContent=muted?'Unmute mic':'Mute mic';
  $('audio').textContent=hexBusy?'Mic paused · Hex':!stream?'Mic off':muted?'Mic muted':'Listening locally';
}
async function checkHex(){
  try {const status=await api('/api/hex');
    if(hexBusy!==status.busy){hexBusy=status.busy;hexEpoch++;frames=[];samples=0;inputBinding=null;stopAudio();applyMicGate();}
  }catch(e){if(!hexBusy){hexBusy=true;hexEpoch++;frames=[];samples=0;inputBinding=null;stopAudio();applyMicGate();}}
}
setInterval(checkHex,250);checkHex();
let frames=[], samples=0, silence=0, checking=false, inputBinding=null, speechRevision=0;
const spoken=new Set(); let speechBaseline=true;
window.addEventListener('loki-stop-audio',()=>{audioEpoch++; if(speaking){speaking.pause();speaking.src='';speaking=null;}});
let speechQueue=Promise.resolve();
function speak(text, preview=false) {
  const epoch=audioEpoch, session=selected;
  const valid=()=>epoch===audioEpoch && session===selected && (preview || (stream && !muted && !hexBusy));
  speechQueue=speechQueue.then(async()=>{
    if(!valid())return;
    try {
      $('activity').dataset.audio='playback';
      $('activity').textContent='Preparing audio…';
      const data=await api('/api/speech',{text,speed:Number($('speed').value),voice:$('voice').value});
      if(!valid())return;
      const clip=new Audio('data:audio/wav;base64,'+data.wav);speaking=clip;
      clip.onplaying=()=>{if(valid())$('activity').textContent='Speaking…';};
      clip.onwaiting=()=>{if(valid())$('activity').textContent='Buffering audio…';};
      await new Promise((resolve,reject)=>{
        const finish=()=>{window.removeEventListener('loki-stop-audio',finish);if(speaking===clip)speaking=null;resolve();};
        const fail=error=>{reject(error);finish();};
        clip.onended=finish;clip.onerror=()=>fail(new Error('Audio playback failed.'));
        window.addEventListener('loki-stop-audio',finish,{once:true});
        clip.play().catch(fail);
      });
    } catch(e){if(valid())showError(e);}
    finally {
      if($('activity').dataset.audio==='playback'){
        delete $('activity').dataset.audio;
        $('activity').textContent='';
      }
    }
  });
  return speechQueue;
}
function observeSpeech(rows) {
  const fresh=[];
  for(const row of rows){const key=row.id+':'+row.state;
    const refused=row.state==='error' && row.route==='action' && !row.worker_model &&
      row.result?.startsWith('Worker unavailable.');
    if(!spoken.has(key) && (['done','answered'].includes(row.state) || refused) && row.result) fresh.push(row);
    if(speechBaseline)spoken.add(key);
  }
  if(speechBaseline){speechBaseline=false;return;}
  if(stream && !muted && !hexBusy && !samples && fresh.length) {
    for(const row of fresh) {
    if(row.route==='action') {
      if(speaking || sending || checking || $('activity').dataset.audio ||
         rows.some(r=>r.state==='conversing') || fresh.some(r=>r.route==='chat'))continue;
      const key=row.id+':'+row.state;
      spoken.add(key);
      if(row.state==='error'){speak(row.result);continue;}
      const epoch=audioEpoch, session=selected;
      api('/api/gist',{session,turn_id:row.id}).then(result=>{
        if(session!==selected)return;
        if(samples || checking || sending || muted || hexBusy || speaking){spoken.delete(key);return;}
        if(epoch===audioEpoch) speak(result.text);
      }).catch(showError);
    } else {spoken.add(row.id+':'+row.state);speak(row.result);}
    }
  }
}
async function finishUtterance(force=false) {
  if(checking || !samples || !inputBinding) return;
  checking=true; const revision=speechRevision, binding=inputBinding, pcm=new Float32Array(samples);
  $('activity').dataset.audio='capture';
  $('activity').textContent='Transcribing…';
  let offset=0; for(const frame of frames){pcm.set(frame,offset);offset+=frame.length;}
  const bytes=new Uint8Array(pcm.buffer);let binary='';for(let i=0;i<bytes.length;i+=8192) binary+=String.fromCharCode(...bytes.subarray(i,i+8192));
  try {const result=await api('/api/transcribe',{pcm:btoa(binary),final:force});
    await checkHex();
    if(stream && !muted && inputBinding===binding && !hexBusy && binding.hexEpoch===hexEpoch && result.complete && binding.session===selected && binding.generation===generation && revision===speechRevision){
      frames=[];samples=0;silence=0;inputBinding=null;
      if(result.text.trim()) {
        $('utterance').value=result.text;
        if(/^(stop talking|be quiet|stop speaking)[.!?]*$/i.test(result.text.trim())) stopAudio();
        else if(binding.prompt) await submit(result.text,'answer',binding.prompt);
        else await submit(result.text,'chat');
      }
    }
  }catch(e){showError(e);}finally{
    checking=false;
    if($('activity').dataset.audio==='capture'){
      delete $('activity').dataset.audio;
      $('activity').textContent=samples?'Listening…':'';
    }
  }
}
function endVoice(){stopAudio();if(processor)processor.disconnect();if(source)source.disconnect();if(stream)stream.getTracks().forEach(t=>t.stop());if(audioContext)audioContext.close();stream=null;tellBackend(false);frames=[];samples=0;inputBinding=null;$('mute').disabled=true;$('unload').disabled=true;$('connect').disabled=false;$('audio').textContent='Voice ended. Microphone released; accepted work continues.';}
let readyTimer, startingAt=Date.now();
async function checkReadiness(){
  clearTimeout(readyTimer);
  $('recheck').disabled=true;
  try {
    const data=await api('/api/readiness');
    $('readiness').dataset.shared=String(data.shared);
    if(data.ready){$('readiness').textContent='Voice ready';return true;}
    const starting=Date.now()-startingAt<12000;
    $('readiness').textContent=(starting?'Starting: ':'Unavailable: ')+data.missing.join(', ');
    if(starting)readyTimer=setTimeout(checkReadiness,2000);
  }catch(e){$('readiness').textContent='Voice backend unavailable';}
  finally{$('recheck').disabled=false;}
  return false;
}
$('recheck').onclick=checkReadiness;
checkReadiness();
$('connect').onclick=async()=>{
  if(stream || $('connect').disabled)return;
  $('connect').disabled=true;
  try {if(!await checkReadiness()){$('connect').disabled=false;return;}
    await checkHex();
    if(hexBusy) throw new Error('Hex has the microphone or its status is unavailable. Try when Hex is idle.');
    stream=await navigator.mediaDevices.getUserMedia({audio:{echoCancellation:true,noiseSuppression:true,channelCount:1}});
    tellBackend(true);
    audioContext=new AudioContext({sampleRate:16000});source=audioContext.createMediaStreamSource(stream);
    await audioContext.audioWorklet.addModule('/capture.js');
    processor=new AudioWorkletNode(audioContext,'loki-capture');
    let onset=[], onsetSamples=0, vadChecking=false;
    const captureStream=stream;
    processor.port.onmessage=async e=>{
      if(stream!==captureStream || muted || hexBusy || !generation)return;
      const frame=e.data;let energy=0;for(const value of frame)energy+=value*value;
      const voiced=Math.sqrt(energy/frame.length)>.012;
      if(!inputBinding){
        onset.push(frame);onsetSamples+=frame.length;
        while(onsetSamples>8000 && onset.length>1)onsetSamples-=onset.shift().length;
        if(!voiced || onsetSamples<4096 || vadChecking)return;
        vadChecking=true;
        const candidate=new Float32Array(onsetSamples);let at=0;
        for(const chunk of onset){candidate.set(chunk,at);at+=chunk.length;}
        const epoch=hexEpoch, bindingGeneration=generation;
        const bytes=new Uint8Array(candidate.buffer);let binary='';
        for(let i=0;i<bytes.length;i+=8192)binary+=String.fromCharCode(...bytes.subarray(i,i+8192));
        try {
          const result=await api('/api/vad',{pcm:btoa(binary)});
          if(result.speech && stream===captureStream && !muted && !hexBusy && epoch===hexEpoch && bindingGeneration===generation){
            stopAudio();speechRevision++;
            inputBinding={session:selected,generation,hexEpoch,prompt:pending.length===1 ? {...pending[0]} : null};
            frames=onset.slice();samples=onsetSamples;silence=0;onset=[];onsetSamples=0;
          }
        }catch(e){showError(e);}finally{vadChecking=false;}
        return;
      }
      if(voiced){speechRevision++;silence=0;}
      if(inputBinding.session!==selected || inputBinding.generation!==generation){frames=[];samples=0;inputBinding=null;return;}
      frames.push(frame);samples+=frame.length;if(!voiced)silence+=frame.length;
      if(silence>=11200 && samples>=8000 && !checking)finishUtterance();
      if(samples>16000*55)finishUtterance(true);
    };
    source.connect(processor);processor.connect(audioContext.destination);
    $('connect').disabled=true;$('mute').disabled=false;$('unload').disabled=false;$('audio').textContent='Listening locally · '+stream.getAudioTracks()[0].label;applyMicGate();
  }catch(e){endVoice();showError(e);}
};
$('mute').onclick=()=>{muted=!muted;frames=[];samples=0;inputBinding=null;stopAudio();applyMicGate();};
$('unload').onclick=endVoice;
$('latest').onclick=()=>{$('history').scrollTop=$('history').scrollHeight;};
$('filter').oninput=()=>{const q=$('filter').value.toLowerCase();for(const option of $('sessions').options)option.hidden=!option.textContent.toLowerCase().includes(q);};
$('theme').onclick=()=>{document.body.classList.toggle('dark');localStorage.lokiDark=document.body.classList.contains('dark');};
if(localStorage.lokiDark==='true')document.body.classList.add('dark');
$('new-session').onclick=async()=>{try{const result=await api('/api/new-session',{});sessionStorage.lokiSession=result.id;selected='';generation='';await sessions();}catch(e){showError(e);}};
$('preview').onclick=()=>{stopAudio();speak($('voice').value==='ff_siwis'
  ? 'Hello. I am Luna, your warm companion. What shall we explore together?'
  : 'Well, hello. Loki here. A little mischief, a little brilliance. Shall we make something interesting?',true);};
$('voice').onchange=()=>{stopAudio();localStorage.lokiVoice=$('voice').value;};
api('/api/voices').then(data=>{
  const characters=[['bm_fable','Loki'],['ff_siwis','Luna']];
  const options=characters.map(([id,label])=>{
    const option=document.createElement('option');option.value=id;option.textContent=label;
    option.disabled=!data.voices.some(voice=>voice.id===id);return option;
  });
  $('voice').replaceChildren(...options);
  $('voice').value=characters.some(([id])=>id===localStorage.lokiVoice)?localStorage.lokiVoice:'bm_fable';
  localStorage.lokiVoice=$('voice').value;
}).catch(showError);
window.addEventListener('pagehide',endVoice);
setInterval(()=>state().catch(e=>{ $('connection').textContent='Disconnected — work retained';showError(e,'poll');}),1500);
sessions().catch(showError);
