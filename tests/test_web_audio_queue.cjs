'use strict';
const assert=require('node:assert/strict');
const fs=require('node:fs');
const vm=require('node:vm');
const source=fs.readFileSync('src/opencode_voice_console/web_static/app.js','utf8');
const target=new EventTarget(), clips=[];
const activity={dataset:{},textContent:''};
const context=vm.createContext({Promise,Event,window:target,selected:'A',audioEpoch:0,stream:{},muted:false,hexBusy:false,speaking:null,
  $:id=>id==='activity'?activity:{value:'1'}, api:async()=>({wav:'test'}),showError:e=>{throw e;},
  Audio:class {constructor(){clips.push(this);} play(){return Promise.resolve();} pause(){} }});
vm.runInContext(source.slice(source.indexOf("window.addEventListener('loki-stop-audio'"),source.indexOf('function observeSpeech')),context);
const flush=()=>new Promise(resolve=>setImmediate(resolve));
(async()=>{
  const first=vm.runInContext("speak('one')",context);
  const second=vm.runInContext("speak('two')",context);
  await flush();assert.equal(clips.length,1);
  assert.equal(activity.textContent,'Preparing audio…');
  clips[0].onplaying();assert.equal(activity.textContent,'Speaking…');
  clips[0].onwaiting();assert.equal(activity.textContent,'Buffering audio…');
  clips[0].onended();await first;await flush();assert.equal(clips.length,2);
  const third=vm.runInContext("speak('obsolete')",context);
  target.dispatchEvent(new Event('loki-stop-audio'));await second;await third;
  assert.equal(clips.length,2,'interruption must discard queued audio');
  assert.equal(activity.textContent,'');
  console.log('PASS: speech serialized; interruption discards queued audio.');
})().catch(error=>{console.error(error);process.exitCode=1;});
