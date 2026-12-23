const fs=require('fs'),vm=require('vm'),assert=require('assert');
const html=fs.readFileSync(require('path').join(__dirname,'../horizon/dashboard.html'),'utf8');
const ids=[...html.matchAll(/\bid="([^"]+)"/g)].map(x=>x[1]);assert.equal(new Set(ids).size,ids.length);
class Element{constructor(){this.textContent='';this.className='';this.hidden=false;this.style={};this.attributes={};this.classes=new Set();this.clientWidth=300;this.clientHeight=128;this.classList={add:(...names)=>names.forEach(n=>this.classes.add(n)),remove:(...names)=>names.forEach(n=>this.classes.delete(n)),toggle:(n,enabled)=>enabled?this.classes.add(n):this.classes.delete(n)}}addEventListener(k,f){this[k]=f}setAttribute(k,v){this.attributes[k]=v}replaceChildren(){}append(){}getContext(){return new Proxy({createLinearGradient:()=>({addColorStop(){}})},{get:(t,k)=>t[k]||(()=>{}),set:(t,k,v)=>(t[k]=v,true)})}}
const els=Object.fromEntries(ids.map(id=>[id,new Element()]));
const context={document:{getElementById:id=>{assert(els[id],id);return els[id]},querySelectorAll:()=>[],createElement:()=>new Element()},window:{devicePixelRatio:1,addEventListener:()=>{}},console,Date,Intl,Math,Number,Array,Object,String,setInterval:()=>{}};
let script=html.split('<script>')[1].split('</script>')[0].replace(/update\(\);\s*$/,'');
vm.createContext(context);vm.runInContext(script,context);
const t=1797736420,base={cash:956.56,equity:965.33,last_tick:t,server_time:t,mark_stale:false,pending:null,contract:{slug:'test',strike:46643.43,end:t+2779},features:{p_up:.221365,market:.095},position:{side:'UP',qty:104,cost:17.72,slug:'test',opened:t-544},spot_history:[[t-3,46340],[t,46345.8775]]};
function render(s,age=0){context.state=s;context.age=age;vm.runInContext('renderTicket(state,age)',context)}
const check=(id,text)=>assert.equal(els[id].textContent,text,id);
render(base);check('ticket-side','ABOVE · UP');check('ticket-pnl','−$8.95');check('ticket-cashout','$8.77');check('ticket-win','+$86.28');check('ticket-loss','−$17.72');check('ticket-win-payout','$104.00');check('ticket-loss-payout','$0.00');check('ticket-status','IN CONTRACT');check('ticket-model','22.1%');check('ticket-market','9.5%');
render({...base,position:{...base.position,side:'DOWN'}});check('ticket-side','BELOW · DOWN');check('ticket-model','77.9%');check('ticket-market','90.5%');
render({...base,position:null});check('ticket-side','FLAT');check('ticket-status','NOT IN CONTRACT');check('ticket-model','22.1% / 77.9%');assert(els['ticket-live-pnl'].hidden);
render(base,60);check('ticket-status','STALE');check('ticket-price','—');check('ticket-pnl','—');
render({...base,position:{...base.position,slug:'prior'}});check('ticket-status','SETTLEMENT PENDING');check('ticket-model','—');check('ticket-cashout','—');check('ticket-strike-label','Current market strike');
render({...base,position:null,pending:{side:'DOWN',qty:8,action:'BUY'}});check('ticket-side','BELOW · DOWN');check('ticket-status','ENTRY PENDING');check('pos','Not filled · 8 contracts');
render({...base,features:{p_up:.095,market:.095,candidate_probability:.221365,forecast_selection:{selection:'market'}}});
check('ticket-model','22.1%');check('ticket-market','9.5%');check('ticket-model-note','Underperformed · research only');check('ticket-market-note','Active forecast · market fallback');
console.log('Ticket JS rendering passed: UP, DOWN, flat, stale, prior settlement, pending; unique DOM IDs.');

function performance(p,age=0){context.state={paper_performance:p};context.age=age;vm.runInContext('renderPerformance(state,age)',context)}
const good={goal:5,hourly_realized:6.25,goal_met:true,win_streak:2,streak_active:false};
performance(good);check('hourly-pnl','+$6.25');assert(els['goal-tile'].classes.has('achieved'));assert.equal(els['goal-fill'].style.width,'100%');
context.rows=[[t-60,1000],[t,1006.25]];
vm.runInContext('chart(rows)',context);assert(els['chart-panel'].classes.has('gold-active'));
context.rows=[[t-60,1000],[t,999]];
vm.runInContext('chart(rows)',context);assert(!els['chart-panel'].classes.has('gold-active'));assert.equal(els['chart-change'].className,'chart-change negative');
performance({...good,hourly_realized:2,goal_met:false,win_streak:3,streak_active:true});assert(els['streak-tile'].classes.has('achieved'));assert.equal(els['goal-fill'].style.width,'40%');
context.rows=[[t-60,1000],[t,1002]];vm.runInContext('chart(rows)',context);assert(els['chart-panel'].classes.has('gold-active'));
performance(good,21);vm.runInContext('chart(rows)',context);assert(!els['chart-panel'].classes.has('gold-active'));check('hourly-pnl','—');
performance(undefined);assert(!els['goal-tile'].classes.has('achieved'));
performance({...good,hourly_realized:-2,goal_met:false});assert.equal(els['goal-fill'].style.width,'0%');assert.equal(els['goal-note'].textContent,'$7.00 to hourly target');
console.log('Gold dashboard behavior passed: goal, streak, negative range, stale, missing data.');

function equity(s,age=0){context.state=s;context.age=age;vm.runInContext('renderEquity(state,age);chart(historyRows)',context)}
const reset=t-120, zero=[[reset,0]], verified=[[t-60,970],[t,973.02]];
equity({...base,equity:973.02,verified_equity_history:verified,realized_pnl_history:zero});
check('equity','$973.02');check('mark','Executable mark / cash');check('chart-total','+$0.00');check('chart-change','+$0.00');
equity({...base,last_tick:t+60,cash:957.52,equity:957.52,mark_stale:true,verified_equity_history:verified,realized_pnl_history:zero});
check('equity','$973.02');assert(els.mark.textContent.includes('mark stale'));check('chart-total','+$0.00');
equity({...base,last_tick:t+120,cash:957.52,equity:957.52,position:null,pending_settlement_count:1,pending_settlement_cost:15,verified_equity_history:verified,realized_pnl_history:zero});
check('equity','$973.02');assert(els.mark.textContent.includes('payout pending'));check('chart-change','+$0.00');
const closed=[[reset,0],[t+180,3.52]];
equity({...base,last_tick:t+180,server_time:t+180,cash:973.52,equity:973.52,position:null,verified_equity_history:[...verified,[t+180,973.52]],realized_pnl_history:closed});
check('equity','$973.52');check('chart-total','+$3.52');check('chart-change','+$3.52');
equity({...base,last_tick:t+240,server_time:t+240,mark_stale:true,verified_equity_history:[],realized_pnl_history:closed});
check('equity','$974.28');check('chart-total','+$3.52');check('chart-change','+$3.52');
equity({last_tick:t+240,verified_equity_history:[]},Infinity);check('chart-total','+$3.52');check('chart-change','+$3.52');
vm.runInContext('(()=>{if(historyRows.length!==2)throw Error("Marks must not enter realized history")})()',context);
console.log('Verified closed-only chart: reset, live marks, settlement delay, actual payout and offline refresh.');

const clock=t+86400;
const marks=[[clock-86401,0],[clock-86400,1],[clock-28800,2],[clock-14400,3],[clock-3600,4],[clock,6]];
equity({...base,last_tick:clock,server_time:clock,equity:1006,realized_pnl_history:marks});
check('chart-total','+$6.00');
assert.deepEqual([...html.matchAll(/<option value="(\d+)"/g)].map(m=>Number(m[1])),[3600,14400,28800,86400,0]);
for(const [seconds,delta] of [[3600,'+$2.00'],[14400,'+$3.00'],[28800,'+$4.00'],[86400,'+$5.00'],[0,'+$6.00']]){
 els['chart-range'].value=String(seconds);els['chart-range'].change();check('chart-change',delta);
}
const flat=[[clock-86400,0],[clock-7200,4]];
equity({...base,last_tick:clock,server_time:clock,equity:9999,realized_pnl_history:flat});
els['chart-range'].value='3600';els['chart-range'].change();check('chart-change','+$0.00');check('chart-total','+$4.00');
assert.equal(vm.runInContext('JSON.stringify(plottedRows)',context),JSON.stringify([[clock-3600,4],[clock,4]]));
equity({...base,last_tick:clock+60,server_time:clock+60,equity:1,realized_pnl_history:flat});check('chart-change','+$0.00');
assert.equal(vm.runInContext('range',context),3600);
console.log('Realized range dropdown passed: 1h, 4h, 8h, 24h, all time; carry-forward and refresh.');

// Horizon Six renders one verified hourly contract, never legacy 15m state.
const c60={slug:'hour',start:t-1200,end:t+2400,strike:46650};
const c15={slug:'short',start:t-300,end:t+600,strike:46500};
const hour={slug:'hour',side:'UP',qty:20,cost:10};
const hourly={...base,worker_version:'6.0.0-paper-hourly',market_seconds:3600,contract:c60,position:hour,position_liquidation:9,
 v5_positions:{hour},v5_marks:{hour:9},v5_pending:{},v5_market_status:{hour:{contract:c60,fresh:true}},
 features:{p_up:.63,market:.6,experts:{diffusion:.64,momentum:.7,reversal:.45,flow:.58,leadlag:.67}},
 v6_fit:{contracts:20,holdout_contracts:6,validated:false,holdout_brier:.21,market_brier:.24},
 feeds:{'Polymarket US 60m':{valid:true,age:0,mid:.6}},pending_settlement_count:0};
function live(s,age=0){context.state=s;context.age=age;vm.runInContext('renderLiveMarkets(state,age)',context)}
live(hourly);check('market-summary','Verified hourly order book');check('expert-momentum','70.0%');check('research-status','Provisional');
check('research-overview','20 scored hourly contracts · 6 validation windows');
assert(vm.runInContext('isHourlyV6(state)',context));assert(vm.runInContext('hourlyFresh(state,age)',context));
render(hourly);check('ticket-side','ABOVE · UP');check('ticket-pnl','−$1.00');check('ticket-model','63.0%');
live({...hourly,feeds:{'Polymarket US 60m':{valid:false}}});check('expert-momentum','—');check('market-summary','Hourly quote unavailable');
live({...hourly,worker_version:'5.0.3-paper-multi'});assert(!vm.runInContext('isHourlyV6(state)',context));
live({...hourly,contract:c15});assert(!vm.runInContext('isHourlyV6(state)',context));
live({...hourly,v5_market_status:{hour:{contract:c60,fresh:true},short:{contract:c15,fresh:true}}});assert(!vm.runInContext('isHourlyV6(state)',context));
assert(!ids.some(id=>id.startsWith('m15-')));
live(hourly,21);check('research-status','Offline');check('expert-diffusion','—');
console.log('Horizon Six hourly terminal passed: one verified contract, model signal display, stale and legacy rejection.');

const marketOnly={...hourly,worker_version:'6.1.0-paper-hourly-market-only',policy_revision:'6.1-market-only',
 features:{p_up:.6,market:.6,forecast_policy:'market-only',forecast_selection:{selection:'market'},
 entry_diagnostics:{UP:{probability:.6,best_net_edge:-.02},DOWN:{probability:.4,best_net_edge:-.03}}},
 v5_research:{patterns:{a:{promoted:false},b:{promoted:true}}}};
render(marketOnly);check('ticket-model','60.0%');check('ticket-market','62.0%');
check('ticket-market-label','Break-even purchase probability');
live(marketOnly);check('research-status','Market probability only');check('research-overview','1 validated price-recovery cohorts / 2 studied');assert(els['expert-list'].hidden);
console.log('Market-only UI: raw market probability, all-in break-even, independently validated research.');

live({...marketOnly,worker_version:'6.1.3-paper-hourly-market-only-settlement',policy_revision:'6.1.3-market-only-settlement-experiment'});check('research-overview','Settlement-only · paper experiment');assert(els['expert-list'].hidden);
console.log('Settlement experiment UI passed: honest historical status, no timed-resale label.');

