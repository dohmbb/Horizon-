const assert=require('node:assert/strict');
const fs=require('node:fs');
const vm=require('node:vm');
const path=require('node:path');
class Elem {
  constructor(){this.children=[];this.dataset={};this.attrs={};this.classList={toggle(){},remove(){}};}
  append(...nodes){this.children.push(...nodes);}
  replaceChildren(...nodes){this.children=nodes;}
  setAttribute(k,v){this.attrs[k]=v;}
  addEventListener(){}
  removeAttribute(k){delete this.attrs[k];}
}
const elements={};
const document={querySelector:()=>elements.ticket??(elements.ticket=new Elem()),getElementById:id=>elements[id]??(elements[id]=new Elem()),createElement:()=>new Elem()};
const source=fs.readFileSync(path.join(__dirname,'../horizon/luxury.html'),'utf8').split('<script>')[1].split('</script>')[0].replace(/poll\(\);\s*$/,'');
const ctx=vm.createContext({document,console,Date,setInterval:()=>0});
vm.runInContext(source,ctx);
vm.runInContext(`data={markets:{},last_tick:Date.now()/1000,status:'test',engines:Object.fromEntries(names.map(n=>[n,{cash:1000,realized:0,history:[],positions:[],trades:[],wins:0,losses:0,fees:0,samples:0,signals:0,misses:0}]))};data.engines['Consensus Scaled'].realized=80;data.engines['Consensus Scaled'].history=[[Date.now()/1000-600,80]];data.engines['Echo Revised'].realized=-20;data.engines['Echo Revised'].history=[[Date.now()/1000-300,-20]];render();`,ctx);
const original=elements.engines.children.find(x=>x.dataset.name==='Consensus Scaled');
const revised=elements.engines.children.find(x=>x.dataset.name==='Echo Revised');
original.onclick();
assert.equal(elements.pnl.textContent,'+$80.00 closed P&L');
assert.equal(elements.line.attrs.stroke,'#91cd9c');
assert.equal(elements.pnlChart.attrs['aria-label'],'Momentum Scaled closed-trade profit and loss');
const line=elements.line.attrs.d;
revised.onclick();
assert.equal(elements.pnl.textContent,'−$20.00 closed P&L');
assert.equal(elements.line.attrs.stroke,'#e48989');
assert.notEqual(elements.line.attrs.d,line);
assert.equal(elements.pnlChart.attrs['aria-label'],'Echo Momentum closed-trade profit and loss');
assert.match(elements.portfolioTotal.textContent,/5 accounts/);
assert.equal(elements.engines.children.some(x=>x.dataset.name==='Clock'),false);
assert.equal(elements.engines.children.some(x=>x.dataset.name==='Paradox'),false);
assert.equal(elements.engines.children.some(x=>x.dataset.name==='Consensus'||x.dataset.name==='Consensus Medium'),false);
assert.equal(elements.engines.children.some(x=>x.dataset.name==='Consensus High'),false);
assert.equal(elements.engines.children.some(x=>x.dataset.name==='Consensus Ultra'),true);
assert.equal(elements.engines.children.some(x=>x.dataset.name==='Ultra Opportunity'),true);
vm.runInContext(`data.engines['Echo Revised'].execution_match={match_pct:75,compared:4,attempts:5,unavailable:1};render();`,ctx);
assert.equal(elements.matchPct.textContent,'—');
assert.match(elements.matchDetail.textContent,/Calibrating network timing/);
vm.runInContext(`data.runner_latency={arrival_p50_ms:40,arrival_p90_ms:65,rtt_p50_ms:80,samples:6,source:'market WebSocket ping/pong'};data.engines['Echo Revised'].execution_match.runner={match_pct:75,attempts:6,stable_compared:4,full:3,partial:1,missed:0,projected_full:3,projected_partial:1,projected_missed:0,uncertain:1,unobservable:1,pending:[]};render();`,ctx);
assert.equal(elements.matchPct.textContent,'75.0% simulated match');
assert.match(elements.matchDetail.textContent,/Est. arrival 40.0 ms/);
assert.match(elements.matchDetail.textContent,/3 full \/ 1 partial \/ 0 missed/);
assert.match(elements.matchDetail.textContent,/4 stable of 6 audited/);
assert.match(elements.matchDetail.textContent,/real fills unverified/);
vm.runInContext(`data.engines['Echo Revised'].mode='shadow research';render();`,ctx);
assert.equal(elements.engines.children.some(x=>x.dataset.name==='Echo Revised'),false);
assert.equal(elements.engineName.textContent,'Momentum Scaled');
assert.match(elements.portfolioTotal.textContent,/4 accounts/);
console.log('Selected-model P&L, chart path, color and accessible label passed');

vm.runInContext(`data.worker_role='standby';data.last_tick=Date.now()/1000;data.markets={};render();`,ctx);
assert.equal(elements.status.textContent,'Ledger active · awaiting market data');
vm.runInContext(`data.feeds={'15m Polymarket US':'Market stream InvalidStatus (HTTP 401); REST recovery: HTTP cache age exceeds 2s'};render();`,ctx);
assert.equal(elements.status.textContent,'Market authentication failed · check US keys');
vm.runInContext(`data.markets={900:{event:Date.now()/1000,source:'rest'}};render();`,ctx);
assert.equal(elements.status.textContent,'REST fallback · stream authentication failed');
vm.runInContext(`data.feeds={};render();`,ctx);
vm.runInContext(`data.markets={900:{event:Date.now()/1000}};render();`,ctx);
assert.equal(elements.status.textContent,'Live paper feed');
vm.runInContext(`data.last_tick=Date.now()/1000-30;render();`,ctx);
assert.equal(elements.status.textContent,'Shared ledger stale · recovering worker');
vm.runInContext(`data.last_tick=Date.now()/1000;data.engines['Consensus Scaled'].entry_readiness={at:Date.now()/1000,pct:68,state:'scanning',label:'Fee-adjusted edge'};render();`,ctx);
let indicator=elements.engines.children.find(b=>b.dataset.name==='Consensus Scaled');
assert.equal(indicator.children[4].value,68);
assert.match(indicator.children[5].textContent,/68% · Fee-adjusted edge/);
vm.runInContext(`data.last_tick=Date.now()/1000-30;render();`,ctx);
assert.equal(indicator.children[4].value,0);
assert.equal(indicator.children[5].textContent,'Feed stale');

assert.ok(elements.liveStrategy.children.some(o=>o.value==='Consensus Scaled'));
assert.ok(!elements.liveStrategy.children.some(o=>o.value==='Consensus'||o.value==='Consensus Medium'));
assert.ok(!elements.liveStrategy.children.some(o=>o.value==='Consensus High'||o.value==='Echo Original'));
elements.liveStrategy.value='Consensus Ultra';elements.liveStrategy.onchange();
vm.runInContext('render()',ctx);
assert.equal(elements.liveStrategy.value,'Consensus Ultra');
assert.match(fs.readFileSync(path.join(__dirname,'../horizon/luxury.html'),'utf8'),/id="liveToggle" role="switch" aria-checked="false" disabled/);
vm.runInContext(`data.live_runner={state:'connected_read_only',enabled:false,execution_available:false};render();`,ctx);
assert.match(elements.liveRunnerNote.textContent,/Account verified · read-only/);
assert.match(elements.liveRunnerNote.textContent,/real orders locked/);


// Astral Edition functional coverage: selector, curve, countdown and diagnostics.
assert.match(fs.readFileSync(path.join(__dirname,'../horizon/luxury.html'),'utf8'),/Astral Edition/);
let html=fs.readFileSync(path.join(__dirname,'../horizon/luxury.html'),'utf8');
assert.ok(html.indexOf('id="pnlChart"')<html.indexOf('id="ledger"'));
vm.runInContext(`data.last_tick=Date.now()/1000;data.engines['Consensus Scaled'].mode='quote-research paper';data.engines['Consensus Scaled'].positions=[{contract:{slug:'fixture',start:Date.now()/1000-300,end:Date.now()/1000+300,strike:100},side:'UP',qty:10,price:.8,cost:8,cashout:9}];selected='Consensus Scaled';render();`,ctx);
assert.equal(elements.ticket.dataset.tone,'green');
assert.match(elements.dialValue.textContent,/^[0-9]+:[0-9]{2}$/);
assert.match(elements.line.attrs.d,/ C/);
vm.runInContext(`data.engines['Consensus Scaled'].positions[0].cashout=7;render();`,ctx);
assert.equal(elements.ticket.dataset.tone,'red');
vm.runInContext(`data.last_tick=Date.now()/1000-30;render();`,ctx);
assert.equal(elements.dialHint.textContent,'Feed stale');
vm.runInContext(`liveControl={enabled:false,execution_available:true,selected:'Consensus Ultra',event_diagnostics:{delivered:4,expired:1,overflow:0,backlog:2}};renderLiveStatus();`,ctx);
assert.equal(elements.liveToggle.textContent,'OFF');
assert.match(elements.eventAudit.textContent,/4 delivered · 1 expired · 0 dropped · 2 queued/);
console.log('Astral Edition layout, curve, ticket tone, countdown and live event diagnostics passed');

// All active models with live-supported entry/exit paths are selectable.
vm.runInContext(`for(let n of ['Dislocation','Echo Revised','Consensus Scaled','Consensus Ultra','Ultra Opportunity','Dip Buyer Plus','Ultra Balanced','Reversal','Adaptive','Ultra Spot Risk'])data.engines[n].mode='active paper';render();`,ctx);
assert.deepEqual(new Set(elements.liveStrategy.children.map(o=>o.value)),new Set(['Dislocation','Echo Revised','Consensus Scaled','Consensus Ultra','Ultra Opportunity','Dip Buyer Plus','Ultra Balanced','Reversal','Adaptive','Ultra Spot Risk']));
console.log('All 10 active model options passed');
vm.runInContext(`applyLiveControl({selected:'Ultra Balanced',enabled:true,execution_available:false,reason:'Account API request failed (HTTP 429) · orders paused; retrying account'});`,ctx);
assert.equal(elements.liveState.textContent,'ON · PAUSED (no orders)');
assert.equal(elements.liveToggle.disabled,false);
vm.runInContext(`applyLiveControl({selected:'Ultra Balanced',enabled:false,execution_available:true,reason:'Ready · live orders OFF',last_disarm:{reason:'Account API authentication or permission denied (HTTP 401)'}});`,ctx);
assert.match(elements.liveRunnerNote.textContent,/Last automatic shutdown:.*401/);
vm.runInContext(`applyLiveControl({selected:'Ultra Balanced',enabled:true,execution_available:true,reason:'Waiting',live_position_state:'none',last_copy:{strategy:'Ultra Balanced',action:'BUY',status:'Venue confirmed no fill'}});`,ctx);
assert.match(elements.liveCopyStatus.textContent,/Live holding: none.*Ultra Balanced BUY.*no fill/);
