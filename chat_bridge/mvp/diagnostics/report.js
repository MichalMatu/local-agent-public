/* Pure report composition. The caller supplies a snapshot; no browser effects. */
(function(root){
"use strict";
const runtimeCommands=Object.freeze(["WORKER","CONSOLE","INSPECT","NETWORK","STORAGE","TRACE"]);
const commands=Object.freeze(["STATUS","DEBUG","CHATS","SETTINGS","CAPABILITIES","HELP","DOM",...runtimeCommands]);
const phases=trace=>Array.isArray(trace)?trace.map(x=>({phase:x.phase,at:x.at??null})):[];
function schedule(s){
 return {conversationUrl:s.conversationUrl,enabled:!!s.enabled,intervalMinutes:s.intervalMinutes,
  nextWakeAt:s.nextWakeAt??null,lastStatus:s.lastStatus,inFlight:!!s.inFlight,reopen:!!s.reopen};
}
function observation(d){
 if(!d)return null;
 if(!d.ok)return {ok:false,reason:d.reason||"unavailable"};
 const turn=t=>t?{role:t.role,identity:t.identity,streaming:!!t.streaming}:null;
 return {ok:true,url:d.url,generating:!!d.generating,composer:d.composer,send:d.send,
  visibleAlerts:d.visibleAlerts,turnCount:d.turnCount,latest:turn(d.latest),
  latestAssistant:turn(d.latestAssistant),latestUser:turn(d.latestUser)};
}
function buildReport(command,{snapshot={},alarms=[],conversationUrl=null,dom=null,runtime=null}={}){
 const name=String(command||"").trim().toUpperCase();
 if(!commands.includes(name))return {ok:false,reason:"unknown_command"};
 const all=snapshot.schedules||[];
 const selected=all.find(s=>s.conversationUrl===conversationUrl);
 const scoped=conversationUrl?all.filter(s=>s.conversationUrl===conversationUrl):all;
 const base={ok:true,command:name,version:snapshot.version??null};
 if(runtimeCommands.includes(name))return {...base,diagnostic:runtime??{ok:false,reason:"probe_unavailable"}};
 const manual=snapshot.lastTest;
 const latest=manual&&(!conversationUrl||manual.conversationUrl===conversationUrl)?
  {conversationUrl:manual.conversationUrl,kind:manual.kind,status:manual.status,at:manual.at??null,trace:phases(manual.trace)}:null;
 if(name==="HELP"||name==="CAPABILITIES")return {...base,commands,readOnly:true,automaticFeedback:true};
 if(name==="CHATS")return {...base,chats:scoped.map(schedule)};
 if(name==="SETTINGS")return {...base,masterEnabled:!!snapshot.masterEnabled,
  defaultIntervalMinutes:snapshot.defaults?.intervalMinutes??null,schedule:selected?schedule(selected):null};
 if(name==="DOM")return {...base,dom:conversationUrl&&dom?.url===conversationUrl?observation(dom):{ok:false,reason:"target_unavailable"}};
 if(name==="DEBUG")return {...base,masterEnabled:!!snapshot.masterEnabled,
  listener:snapshot.labListener&&(!conversationUrl||snapshot.labListener.url===conversationUrl)?snapshot.labListener:null,
  alarms:alarms.map(a=>({name:a.name,scheduledTime:a.scheduledTime})),
  schedules:scoped.map(s=>({...schedule(s),trace:phases(s.lastTrace)})),lastManual:latest,
  dom:conversationUrl&&dom?.url===conversationUrl?observation(dom):null};
 return {...base,masterEnabled:!!snapshot.masterEnabled,total:scoped.length,
  enabled:scoped.filter(s=>s.enabled).length,inFlight:scoped.filter(s=>s.inFlight).length,
  schedule:selected?schedule(selected):null,lastManual:latest,agent:snapshot.agent?.status??null};
}
const api=Object.freeze({commands,runtimeCommands,buildReport});
if(typeof module!=="undefined"&&module.exports)module.exports=api;else root.LocalAgentDiagnosticReport=api;
})(globalThis);
