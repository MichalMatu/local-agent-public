/* Read-only, on-demand LAB service. Dependencies are injected for tests. */
(function(root){
"use strict";
const report=typeof module!=="undefined"&&module.exports?require("./report.js"):root.LocalAgentDiagnosticReport;
function createDiagnosticService({snapshot,alarms,inspect,canonical,version,runtimeProbe}){
 return async function query(command,conversationUrl=null){
  const name=String(command||"").trim().toUpperCase();
  if(!report.commands.includes(name))return {ok:false,reason:"unknown_command"};
  if(conversationUrl!==null&&(typeof conversationUrl!=="string"||!conversationUrl||canonical(conversationUrl)!==conversationUrl))return {ok:false,reason:"invalid_target"};
  if(name==="DOM"&&!conversationUrl)return {ok:false,reason:"target_required"};
  const state={...await snapshot(),version:version()};
  if(report.runtimeCommands.includes(name)){
   let runtime;
   try{runtime=await runtimeProbe(name,conversationUrl,state);}catch(_){runtime={ok:false,reason:"probe_unavailable"};}
   return report.buildReport(name,{snapshot:state,conversationUrl,runtime});
  }
  const clock=name==="DEBUG"?await alarms():[];
  let dom=null;
  if(conversationUrl&&["DOM","DEBUG"].includes(name)){
   try{dom=await inspect(conversationUrl);}
   catch(_){dom={ok:false,url:conversationUrl,reason:"inspection_unavailable"};}
  }
  return report.buildReport(name,{snapshot:state,alarms:clock,conversationUrl,dom});
 };
}
const api={createDiagnosticService};
if(typeof module!=="undefined"&&module.exports)module.exports=api;else root.LocalAgentDiagnosticService=api;
})(globalThis);
