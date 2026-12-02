/* Automatic active-chat diagnostics; feedback uses the existing scheduler manual Send lane. */
(function(root){
"use strict";
const {parseCommand}=typeof module!=="undefined"&&module.exports?require("./feedback.js"):root.LocalAgentDiagnosticFeedback;
function findCommand(d){
 const last=d?.latest;
 if(!d?.ok||d.generating||last?.role!=="assistant"||last.quoted||!last.identity)return null;
 return parseCommand(last.commandText,true);
}
function createListener({active,read,write,inspect,feedback}){
 let running=null,again=false,lastScan=null;
 function record(status,url=null,details={}){
  lastScan={status,url,at:Date.now(),...details};
  return null;
 }
 async function scan(){
  const target=await active();
  if(!target?.conversationUrl)return record("no_active_chat");
  const url=target.conversationUrl,d=await inspect(url);
  if(!d?.ok||d.url!==url)return record(d?.reason||"inspection_unavailable",url);
  const current=await active();
  if(current?.conversationUrl!==url||current.tabId!==target.tabId)return record("route_changed",url);
  const id=d.latest?.identity,state=await read(url);
  // Baseline only the existing completed response, even in an empty chat.
  if(!state){
   await write(url,{seen:id&&!d.generating&&d.latest?.role==="assistant"&&d.latest.text?.trim()?[id]:[]});
   return record("baseline",url,{identity:id||null});
  }
  if(d.generating)return record("generating",url);
  const command=findCommand(d);
  if(!command)return record("no_command",url,{role:d.latest?.role||null,identity:id||null});
  if(state.seen.includes(id))return record("already_seen",url,{identity:id,command});
  if(!d.composer?.present||!(d.composer.empty??d.composer.length===0))return record("draft_or_editor_unavailable",url,{identity:id,command});
  const next={seen:[...state.seen,id]};
  await write(url,next); // Persist consumption before delivery.
  record("requested",url,{identity:id,command});
  try{
   const result=await feedback(command,url);
   record(result?.ok?"submitted":result?.reason||"unavailable",url,{identity:id,command,attemptId:result?.attemptId||null});
   return result;
  }catch(error){
   // The scheduler rejected admission before starting delivery. Leave this
   // marker eligible for the next existing observer/alarm scan.
   if(error?.message==="attempt_in_progress")await write(url,state);
   record(error?.message||"unavailable",url,{identity:id,command});
   return {ok:false,reason:"feedback_unavailable"};
  }
 }
 function tick(){
  if(running){again=true;return running;}
  running=(async()=>{
   let result;
   do{again=false;try{result=await scan()||result;}catch(e){record("inspection_error",null,{reason:e?.message||"unknown"});}}while(again);
   return result;
  })().finally(()=>{running=null;});
  return running;
 }
 return {tick,status:()=>lastScan};
}
const api={findCommand,createListener};
if(typeof module!=="undefined"&&module.exports)module.exports=api;else root.LocalAgentDiagnosticListener=api;
})(globalThis);
