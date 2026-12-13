'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync('src/opencode_voice_console/web_static/app.js', 'utf8');
const elements = new Map();
const $ = id => {
  if (!elements.has(id)) elements.set(id, {textContent: '', title: ''});
  return elements.get(id);
};
const context = vm.createContext({$, String, Array});
vm.runInContext(source.slice(source.indexOf('const WORKER_STATE_LABELS'), source.indexOf('async function state()')), context);
const render = data => vm.runInContext('renderWorkerStatus', context)(data);
const label = () => $('worker').textContent;

render({pending: [{id: 'p1'}], history: [], busy: true,
        worker: {state: 'blocked', model: 'qwen4-35b', reason: 'Local inference is paused.'}});
assert.equal(label(), 'Worker awaiting your answer', 'pending answer outranks worker state');

render({pending: [], history: [{state: 'uncertain', result: 'Receipt unresolved'}], busy: false,
        worker: {state: 'ready', model: 'qwen4-35b', reason: ''}});
assert.equal(label(), 'Worker receipt uncertain · not retried', 'uncertain outranks a ready worker');

render({pending: [], history: [], busy: false,
        worker: {state: 'ready', model: 'qwen4-35b', reason: 'Ready for work.'}});
assert.equal(label(), 'Worker ready · qwen4-35b');
assert.equal($('worker').title, 'Ready for work.');

render({pending: [], history: [{route: 'action', worker_model: 'bifrost-local/qwen4-35b'}],
        busy: true, worker: {state: 'busy', model: '', reason: ''}});
assert.equal(label(), 'Worker active · qwen4-35b',
             'history worker_model fills in when the slot has no model');

render({pending: [], history: [], busy: false,
        worker: {state: 'unavailable', model: '', reason: 'No healthy local model is loaded.'}});
assert.equal(label(), 'Worker unavailable');
assert.equal($('worker').title, 'No healthy local model is loaded.');

render({pending: [], history: [], busy: true, worker: {state: 'mystery', model: '', reason: ''}});
assert.equal(label(), 'Worker active', 'unknown states keep the busy fallback');

render({pending: [{id: 'p1'}], history: [], busy: false,
        worker: {state: 'ready', model: 'qwen4-35b', reason: ''}});
render({pending: [{id: 'p1'}], history: [], busy: false,
        worker: {state: 'ready', model: 'qwen4-35b', reason: ''}});
assert.equal(label(), 'Worker awaiting your answer', 'an ordinary refresh keeps the pending label');

render({pending: [], history: [], busy: false,
        worker: {state: 'ready', model: 'a'.repeat(40), reason: ''}});
assert.ok(label().endsWith('…') && label().length < 60, 'long model ids are shortened');

const readback = [];
Object.assign(context, {spoken:new Set(), speechBaseline:false, stream:{}, muted:false,
  hexBusy:false, samples:0, speaking:null, sending:false, checking:false, speak:text=>readback.push(text)});
$('activity').dataset = {};
vm.runInContext(source.slice(source.indexOf('function observeSpeech'), source.indexOf('async function finishUtterance')), context);
const observe = vm.runInContext('observeSpeech', context);
const refusal = 'Worker unavailable. No healthy local model is loaded.';
const rows = [{id:'a', route:'action', state:'error', result:refusal},
              {id:'b', route:'action', state:'error', result:'HTTP 500: backend details'}];
observe(rows);
observe(rows);
assert.deepEqual(readback, [refusal], 'read the local refusal once and never narrate raw backend errors');
console.log('PASS: worker status keeps pending/uncertain priority and shows the running model.');
