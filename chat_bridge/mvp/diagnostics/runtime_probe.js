/* Technical probes requested by explicit LAB queries or automatic markers. No independent transport, timer or sender. */
(function(root){
"use strict";

// Self-contained function for Chrome scripting. No arbitrary expressions,
// page content, URLs, request headers, storage values or raw console arguments.
function pageProbe(command,expectedUrl){
 const current=()=>location.protocol==="https:"&&["chatgpt.com","chat.openai.com"].includes(location.hostname)
   ?"https://chatgpt.com"+location.pathname.replace(/\/$/,""):"";
 if(current()!==expectedUrl)return {ok:false,reason:"route_changed"};
 if(command==="INSPECT"){
  return {ok:true,readyState:document.readyState,visibility:document.visibilityState,
   viewport:{width:innerWidth,height:innerHeight},documentFocused:document.hasFocus()};
 }
 if(command==="NETWORK"){
  const entries=performance.getEntriesByType("resource");
  const groups={};for(const e of entries){
   const key=["fetch","xmlhttprequest","script","link","img","css","other"].includes(e.initiatorType)?e.initiatorType:"other";
   groups[key]=(groups[key]||0)+1;
  }
  return {ok:true,source:"resource_timing",total:entries.length,groups,
   recent:entries.slice(-5).map(e=>({type:["fetch","xmlhttprequest","script","link","img","css"].includes(e.initiatorType)?e.initiatorType:"other",
    ms:Math.round(e.duration),status:Number(e.responseStatus)||null,bytes:Number(e.transferSize)||0}))};
 }
 if(command!=="CONSOLE")return {ok:false,reason:"unknown_probe"};
 // Console methods keep their native behavior. Retain technical metadata
 // only, for this conversation, in this document. No historical DevTools log.
 const key="__localAgentLabConsoleV1";
 let state=globalThis[key];
 if(!state){
  state={url:expectedUrl,since:Date.now(),entries:[],counts:{},originals:{}};
  globalThis[key]=state;
  const record=(level,argc=0)=>{
   if(current()!==state.url)return;
   state.counts[level]=(state.counts[level]||0)+1;
   state.entries.push({level,at:Date.now(),argc});
   if(state.entries.length>12)state.entries.shift();
  };
  for(const level of ["log","info","debug","warn","error"]){
   const original=console[level];
   if(typeof original!=="function")continue;
   state.originals[level]=original;
   console[level]=function(...args){record(level,args.length);return Reflect.apply(original,this,args);};
  }
  addEventListener("error",()=>record("window_error"));
  addEventListener("unhandledrejection",()=>record("unhandled_rejection"));
 }
 if(state.url!==expectedUrl){state.url=expectedUrl;state.since=Date.now();state.entries=[];state.counts={};}
 return {ok:true,source:"page_console_since_first_query",since:state.since,counts:{...state.counts},recent:state.entries.slice(-8)};
}

const phases=trace=>Array.isArray(trace)?trace.slice(-8).map(t=>({phase:t.phase,at:t.at??null})):[];

function createRuntimeProbe({matchingTabs,execute,alarms,inspect,now=Date.now}){
 const started=now();
 async function page(command,url){
  if(!url)return {ok:false,reason:"target_required"};
  const tabs=await matchingTabs(url);
  if(tabs.length!==1)return {ok:false,reason:tabs.length?"chat_ambiguous":"chat_not_open"};
  const t=tabs[0];
  if(!Number.isInteger(t.id)||t.pendingUrl||t.status==="loading")return {ok:false,reason:"chat_loading"};
  try{
   const [result]=await execute({target:{tabId:t.id,frameIds:[0]},world:command==="CONSOLE"?"MAIN":"ISOLATED",func:pageProbe,args:[command,url]});
   return result?.result||{ok:false,reason:"probe_unavailable"};
  }catch(_){return {ok:false,reason:"probe_unavailable"};}
 }
 return async function probe(command,url,state={}){
  const list=state.schedules||[],s=list.find(x=>x.conversationUrl===url);
  const m=state.lastTest?.conversationUrl===url?state.lastTest:null;
  if(command==="WORKER"){
   const clock=await alarms();
   const listener=state.labListener?.url===url?state.labListener:null;
   return {ok:true,uptimeMs:now()-started,masterEnabled:!!state.masterEnabled,
    alarms:clock.map(a=>({name:a.name,at:a.scheduledTime})).slice(0,8),
    listener:listener?{status:listener.status,at:listener.at,command:listener.command}:null,
    manualInFlight:!!state.testInFlight};
  }
  if(command==="TRACE")return {ok:true,manual:m?{kind:m.kind,status:m.status,at:m.at,trace:phases(m.trace)}:null,
   scheduled:s?{status:s.lastStatus,trace:phases(s.lastTrace)}:null};
  if(command==="STORAGE")return {ok:true,source:"bridge_registry_snapshot",masterEnabled:!!state.masterEnabled,
   schedules:list.length,enabled:list.filter(x=>x.enabled).length,defaultIntervalMinutes:state.defaults?.intervalMinutes??null,
   selected:s?{enabled:s.enabled,intervalMinutes:s.intervalMinutes,reopen:s.reopen,nextWakeAt:s.nextWakeAt??null}:null};
  if(command==="INSPECT"){
   const layout=await page(command,url);
   if(!layout.ok)return layout;
   const dom=await inspect(url);
   return {...layout,dom:dom?.ok&&dom.url===url?{generating:dom.generating,composer:dom.composer,send:dom.send,turnCount:dom.turnCount}:null};
  }
  if(command==="CONSOLE"||command==="NETWORK")return page(command,url);
  return {ok:false,reason:"unknown_probe"};
 };
}
const api={createRuntimeProbe,pageProbe};
if(typeof module!=="undefined"&&module.exports)module.exports=api;else root.LocalAgentRuntimeProbe=api;
})(globalThis);
