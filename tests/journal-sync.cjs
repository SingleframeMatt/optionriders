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
const ctx = vm.createContext({console, Headers, setTimeout: fn=>fn(), document: {getElementById: el}, window: {}, localStorage: {getItem:()=>null}});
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
  const requests = [];
  ctx.fetch = async (url, options) => {
    requests.push(JSON.parse(options.body));
    return {ok:true, json:async()=> requests.length === 1
      ? {ok:false, pending:true, continuation:'opaque-ticket', retry_after:35}
      : {ok:true, inserted:2, skipped:3}};
  };
  await run('syncIbkr()');
  assert.equal(requests.length, 2);
  assert.equal(requests[1].continuation, 'opaque-ticket');
  assert.match(el('syncNotice').textContent, /2 new fills/);
  run("saveTheme=()=>{}; closeSettings=()=>{$('settingsModal').hidden=true};");
  el('settingsToken').value = 'test-token';
  el('settingsQueryId').value = '123';
  el('settingsTheme').value = 'dark';
  el('settingsModal').hidden = false;
  run('saveCreds=async()=>{}; syncIbkr=async()=>{window.synced=true};');
  await run('handleSettingsSubmit({preventDefault(){}})');
  assert.equal(el('settingsModal').hidden, true);
  assert.equal(ctx.window.synced, true);
  el('settingsModal').hidden = false;
  ctx.window.synced = false;
  run('saveCreds=async()=>{throw Error("Storage unavailable")};');
  await run('handleSettingsSubmit({preventDefault(){}})');
  assert.equal(el('settingsModal').hidden, false);
  assert.equal(ctx.window.synced, false);
  assert.match(el('settingsStatus').textContent, /Storage unavailable/);
  console.log('Journal sync checks passed');
})().catch(e=>{console.error(e);process.exitCode=1});
