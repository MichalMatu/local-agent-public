/* Explicit diagnostic feedback. No DOM scanner, timers or Send implementation. */
(function(root){
"use strict";
const {commands}=typeof module!=="undefined"&&module.exports?require("./report.js"):root.LocalAgentDiagnosticReport;
function parseCommand(value,markerOnly=false){
 if(typeof value!=="string")return null;
 const text=value.trim().replace(/\.\s*$/,"").trim().toUpperCase();
 const bracketed=text.startsWith("[")&&text.endsWith("]");
 const body=bracketed?text.slice(1,-1).trim():text;
 const marker=body.match(/^(?:LAB|LOCAL_AGENT_BRIDGE)(?:\s*:\s*|\s+)([A-Z]+)$/);
 const name=marker?marker[1]:!markerOnly&&!bracketed?body:null;
 return commands.includes(name)?name:null;
}
function formatFeedback(report){
 const header="[LA_BRIDGE_FEEDBACK] command="+report.command+" ";
 let payload=JSON.stringify(report);
 if(header.length+payload.length<=1200)return header+payload;
 // Existing manual Send accepts 1200 characters. Keep valid JSON and
 // explicitly identify compaction; the complete report stays in LAB.
 const {command,version,masterEnabled,schedules,lastManual,dom,alarms}=report;
 const compact={ok:true,command,version,masterEnabled,compacted:true,
  schedules:schedules?.map(s=>({enabled:s.enabled,intervalMinutes:s.intervalMinutes,nextWakeAt:s.nextWakeAt,lastStatus:s.lastStatus,inFlight:s.inFlight,trace:s.trace?.map(x=>x.phase).slice(-6)})),
  lastManual:lastManual?{kind:lastManual.kind,status:lastManual.status,at:lastManual.at,trace:lastManual.trace?.map(x=>x.phase).slice(-6)}:null,
  dom:dom?.ok?{ok:true,generating:dom.generating,composer:dom.composer,send:dom.send,visibleAlerts:dom.visibleAlerts,turnCount:dom.turnCount,latestRole:dom.latest?.role}:dom,
  nextAlarm:alarms?.reduce((min,a)=>Math.min(min,a.scheduledTime),Infinity)};
 payload=JSON.stringify(compact);
 if(header.length+payload.length<=1200)return header+payload;
 // Very large diagnostic values: preserve the basic status without broken JSON.
 return header+JSON.stringify({ok:true,command,version,compacted:true,reason:"full_report_in_lab",masterEnabled,
  scheduleStatus:schedules?.[0]?.lastStatus,manualStatus:lastManual?.status,domAvailable:dom?.ok});
}
function createFeedbackService({query,manual}){
 return async function sendDiagnostic(command,url){
  const name=parseCommand(command);
  if(!name)return {ok:false,reason:"unknown_command"};
  if(!url)return {ok:false,reason:"target_required"};
  const report=await query(name,url);
  if(!report?.ok)return report;
  const operation=await manual(url,formatFeedback(report),"test");
  operation.completion.catch(()=>undefined);
  return {ok:true,status:"sending",attemptId:operation.request.attemptId,command:name};
 };
}
const api={parseCommand,formatFeedback,createFeedbackService};
if(typeof module!=="undefined"&&module.exports)module.exports=api;else root.LocalAgentDiagnosticFeedback=api;
})(globalThis);
