"use strict";
const {test}=require("node:test"),assert=require("node:assert/strict"),vm=require("node:vm");
const {createRuntimeProbe}=require("./runtime_probe.js");
const {createDiagnosticService}=require("./service.js");
const {commands}=require("./report.js");
const {parseCommand,formatFeedback}=require("./feedback.js");
const url="https://chatgpt.com/c/a",other="https://chatgpt.com/c/b";
function fixture(){
 const calls=[],logs=[],events={},ctx=vm.createContext({
  location:{protocol:"https:",hostname:"chatgpt.com",pathname:"/c/a"},
  console:Object.fromEntries(["log","info","debug","warn","error"].map(l=>[l,(...a)=>logs.push([l,...a])])),
  addEventListener:(name,fn)=>{events[name]=fn;},
  document:{readyState:"complete",visibilityState:"visible",hasFocus:()=>true},
  innerWidth:1200,innerHeight:800,
  performance:{getEntriesByType:()=>[{name:"https://example.com/private?token=SECRET",initiatorType:"fetch",duration:12.3,responseStatus:200,transferSize:5}]}
 });
 const execute=async ({target,world,func,args})=>{
  calls.push({target,world,args});ctx.args=args;
  const result=vm.runInContext("("+func.toString()+")(...args)",ctx);
  return [{result:JSON.parse(JSON.stringify(result))}];
 };
 const probe=createRuntimeProbe({matchingTabs:async u=>u===url?[{id:3,status:"complete"}]:[],execute,alarms:async()=>[{name:"wake",scheduledTime:20}],
  inspect:async u=>({ok:true,url:u,generating:false,composer:{length:0},send:{present:true},turnCount:2}),now:()=>100});
 return {probe,calls,ctx,logs,events};
}
test("page probes reuse scoped target; console observation preserves native output and excludes raw data",async()=>{
 const h=fixture();
 const first=await h.probe("CONSOLE",url);
 assert.equal(first.source,"page_console_since_first_query");
 vm.runInContext('console.warn("SECRET");console.error({token:"PRIVATE"});',h.ctx);
 h.events.error();h.events.unhandledrejection();
 const next=await h.probe("CONSOLE",url);
 assert.deepEqual(next.counts,{warn:1,error:1,window_error:1,unhandled_rejection:1});
 assert.equal(next.recent.length,4);assert.equal(h.logs.length,2);
 assert.doesNotMatch(JSON.stringify(next),/SECRET|PRIVATE/);
 h.ctx.location.pathname="/c/b";
 vm.runInContext('console.warn("different chat")',h.ctx);
 h.ctx.location.pathname="/c/a";
 assert.equal((await h.probe("CONSOLE",url)).counts.warn,1);
 assert.equal(h.calls[0].world,"MAIN");
 assert.equal((await h.probe("CONSOLE",other)).reason,"chat_not_open");
});
test("network timing and inspect exclude resource URLs and reuse DOM reader",async()=>{
 const h=fixture(),n=await h.probe("NETWORK",url),i=await h.probe("INSPECT",url);
 assert.equal(n.total,1);assert.equal(n.recent[0].status,200);assert.doesNotMatch(JSON.stringify(n),/SECRET|example\.com/);
 assert.equal(i.viewport.width,1200);assert.equal(i.dom.turnCount,2);
 assert.ok(h.calls.every(c=>c.world==="ISOLATED"));
});
test("all new commands share parser, query and bounded feedback without raw registry values",async()=>{
 const h=fixture(),state={masterEnabled:true,defaults:{intervalMinutes:10,prompt:"PRIVATE"},schedules:[{conversationUrl:url,enabled:true,prompt:"PRIVATE",lastTrace:[{phase:"CLICK",at:5,detail:"SECRET"}]}],lastTest:{conversationUrl:url,kind:"test",status:"clicked",trace:[{phase:"RESULT",at:7,detail:"SECRET"}]},labListener:{url,status:"submitted",at:1}};
 const query=createDiagnosticService({snapshot:async()=>state,alarms:async()=>[],inspect:async()=>null,canonical:u=>u,version:()=>"fixture",runtimeProbe:h.probe});
 for(const name of ["WORKER","CONSOLE","INSPECT","NETWORK","STORAGE","TRACE"]){
  assert.ok(commands.includes(name));assert.equal(parseCommand("[ LAB : "+name+" ] .",true),name);
  const report=await query(name,url);
  assert.equal(report.diagnostic.ok,true,name);
  const wire=formatFeedback(report);assert.ok(wire.length<=1200);assert.doesNotMatch(wire,/SECRET|PRIVATE/);
  assert.equal(JSON.parse(wire.slice(wire.indexOf("{"))).diagnostic.ok,true);
 }
 assert.equal((await query("CONSOLE",null)).diagnostic.reason,"target_required");
 assert.equal((await query("TRACE",other)).diagnostic.manual,null);
});
