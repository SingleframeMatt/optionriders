const fs = require('fs'), vm = require('vm'), assert = require('assert');
const elements = new Map();
const el = id => {
  if (!elements.has(id)) {
    const classes = new Set();
    elements.set(id, { disabled: false, hidden: true, textContent: '', classList: {
      add: (...cs) => cs.forEach(c => classes.add(c)),
      remove: (...cs) => cs.forEach(c => classes.delete(c)),
      toggle: (c, on) => on ? classes.add(c) : classes.delete(c),
      contains: c => classes.has(c),
    }});
  }
  return elements.get(id);
};
const ctx = vm.createContext({console, Headers, document: {getElementById: el}, window: {}, localStorage: {getItem:()=>null}});
const run = code => vm.runInContext(code, ctx);
run(fs.readFileSync(require('path').join(__dirname, '../journal.js'), 'utf8').split('document.addEventListener("DOMContentLoaded", async () => {')[0]);
(async () => {
  run("_session={user:{id:'alice'},access_token:'test'}; _connection={connected:true};");
  ctx.fetch = async () => ({ok:false, status:503, json:async()=>({error:'Reconnect IBKR in Settings.'})});
  await run('syncIbkr()');
  assert.match(el('syncNotice').textContent, /Reconnect IBKR/);
  assert(el('syncDot').classList.contains('is-error'));
  el('statusLine').textContent = 'Loaded trades';
  assert.match(el('syncNotice').textContent, /Reconnect IBKR/);
  ctx.fetch = async () => ({ok:false, status:504, json:async()=>{throw Error('not JSON')}});
  await run('syncIbkr()');
  assert.match(el('syncNotice').textContent, /too long/);
  assert.equal(el('syncBtn').disabled, false);
  ctx.fetch = async () => ({ok:true, json:async()=>({ok:true, inserted:0, skipped:3})});
  run('refresh=async()=>{}; loadLastSync=async()=>{};');
  await run('syncIbkr()');
  assert.match(el('syncNotice').textContent, /No new fills/);
  assert(!el('syncDot').classList.contains('is-error'));
  console.log('Journal sync checks passed');
})().catch(e=>{console.error(e);process.exitCode=1});
