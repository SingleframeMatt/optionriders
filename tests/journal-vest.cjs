const fs = require('fs'), vm = require('vm'), assert = require('assert');
const els = new Map();
const el = id => {
  if (!els.has(id)) els.set(id, {value:'',disabled:false,hidden:true,textContent:'',classList:{toggle(){}}});
  return els.get(id);
};
const ctx = vm.createContext({console, Headers, document:{getElementById:el}, window:{}, localStorage:{getItem:()=>null,setItem(){}}});
const run = code => vm.runInContext(code,ctx);
run(fs.readFileSync(require('path').join(__dirname,'../journal.js'),'utf8').split('document.addEventListener("DOMContentLoaded", async () => {')[0]);
run("_session={user:{id:'alice'},access_token:'test'}; loadGoalSettings=()=>{}; refresh=async()=>{document.getElementById('statusLine').textContent='refreshed'};");
(async()=>{
 ctx.file={name:'orders.csv',size:100,text:async()=>'sample'};
 let calls=0;
 ctx.fetch=async(path,opts)=>{calls++;assert.equal(path,'/api/journal/import-vest');assert.equal(opts.body,'sample');return {ok:true,json:async()=>({ok:true,inserted:2,skipped:1,ignored:3,accounts:1})}};
 await run('importVestCsv(file)');
 assert.equal(calls,1);
 assert.match(el('syncNotice').textContent,/2 new executions.*1 already imported/);
 assert.equal(run('state.broker'),'vest');
 assert.equal(run('state.currency'),'USD');
 assert.equal(el('vestCsvFile').disabled,false);
 assert.equal(el('vestCsvFile').value,'');
 assert.equal(run('buildQuery()'),'broker=vest');
 ctx.fetch=async()=>({ok:false,status:400,json:async()=>({error:'Choose Vest Order History CSV'})});
 await run('importVestCsv(file)');
 assert.match(el('syncNotice').textContent,/Choose Vest/);
 assert.equal(el('vestCsvFile').disabled,false);
 console.log('Vest upload success, errors, repeat selection and separate currency view passed');
})().catch(e=>{console.error(e);process.exitCode=1});
