'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync('src/opencode_voice_console/web_static/app.js', 'utf8');
const elements = new Map();
const $ = id => {
  if (!elements.has(id)) elements.set(id, {textContent:'', dataset:{}, children:[], scrollHeight:0, scrollTop:0, clientHeight:0, replaceChildren(){}});
  return elements.get(id);
};
let response = {title:'Test', pending:[], busy:false, history:[]};
const context = vm.createContext({$, Error, document:{createElement:()=>({append(){}})}, api:async()=>response, observeSpeech(){}, stream:null,
  selected:'session', generation:'binding', refreshEpoch:0, pending:[]});
vm.runInContext(source.slice(source.indexOf('const errors ='), source.indexOf('function stopAudio')), context);
vm.runInContext(source.slice(source.indexOf('const WORKER_STATE_LABELS'), source.indexOf('async function submit(')), context);
(async()=>{
  vm.runInContext("showError(new Error('Failed to fetch'),'poll')", context);
  assert.equal($('error').textContent, 'Failed to fetch');
  await vm.runInContext('state()', context);
  assert.equal($('error').textContent, '');
  assert.equal($('connection').textContent, 'Local connection');
  $('activity').textContent = 'conversing';
  response.history = [{state:'done', result:'Answer'}];
  await vm.runInContext('state()', context);
  assert.equal($('activity').textContent, 'done');
  vm.runInContext("showError(new Error('Submission uncertain'));showError(new Error('Failed to fetch'),'poll')", context);
  await vm.runInContext('state()', context);
  assert.equal($('error').textContent, 'Submission uncertain');
  response.history = [{state:'uncertain',result:'Receipt unresolved'}];
  await vm.runInContext('state()', context);
  assert.match($('error').textContent, /Receipt unresolved/);
  response.history = [{state:'error',result:'Old HTTP 502'}];
  await vm.runInContext('state()', context);
  assert.equal($('error').textContent, 'Submission uncertain');
  vm.runInContext("clearError('operation')", context);
  await vm.runInContext('state()', context);
  assert.equal($('error').textContent, '');
  console.log('PASS: polling recovery clears only polling errors; submission and unresolved-turn errors survive.');
})().catch(error=>{console.error(error);process.exitCode=1;});
