"use strict";
const {test}=require("node:test"),assert=require("node:assert/strict");
const {parseCommand,formatFeedback,createFeedbackService}=require("./feedback.js");
const {buildReport,commands}=require("./report.js");
const a="https://chatgpt.com/c/a",b="https://chatgpt.com/c/b";
test("historical read-only LAB markers and plain commands; no mutation or prose parsing",()=>{
 for(const command of commands){assert.equal(parseCommand("[LAB:"+command+"]"),command);assert.equal(parseCommand("[LOCAL_AGENT_BRIDGE:"+command+"]"),command);assert.equal(parseCommand(command),command);}
 for(const value of ["[LAB:REMOVE]","[LAB:RELOAD=BRIDGE]","[LAB:OP:ENABLE]","quote [LAB:STATUS]","[LAB:STATUS] extra","[LAB:STATUS]\n[LAB:DEBUG]",null])assert.equal(parseCommand(value),null);
});
test("feedback is valid compact JSON within the existing Send bound",()=>{
 const trace=Array.from({length:24},(_,i)=>({phase:"CHECK",at:i,detail:"PRIVATE"}));
 const report=buildReport("DEBUG",{conversationUrl:a,snapshot:{version:"0.9.21",masterEnabled:false,schedules:[{conversationUrl:a,prompt:"PRIVATE",lastTrace:trace,lastStatus:"busy"}],lastTest:{conversationUrl:a,trace,status:"clicked"}},dom:{ok:true,url:a,latest:{role:"assistant",identity:"a".repeat(500),text:"PRIVATE"},generating:false}});
 const result=formatFeedback(report);
 assert.ok(result.length<=1200);assert.doesNotMatch(result,/PRIVATE/);
 const json=JSON.parse(result.slice(result.indexOf("{")));assert.equal(json.command,"DEBUG");assert.equal(json.compacted,true);assert.equal(json.schedules[0].lastStatus,"busy");
});
test("one explicit request queries and submits once to the same selected chat",async()=>{
 const calls=[];const send=createFeedbackService({query:async(command,url)=>{calls.push(["query",command,url]);return {ok:true,command,version:"fixture"};},manual:async(url,text,kind)=>{calls.push(["manual",url,text,kind]);return {request:{attemptId:"one"},completion:Promise.resolve({status:"clicked"})};}});
 const reply=await send("[LAB:STATUS]",a);assert.equal(reply.attemptId,"one");
 assert.deepEqual(calls,[["query","STATUS",a],["manual",a,'[LA_BRIDGE_FEEDBACK] command=STATUS {"ok":true,"command":"STATUS","version":"fixture"}',"test"]]);
});
test("unknown commands, absent target and failed query do not send",async()=>{
 let calls=0;const send=createFeedbackService({query:async()=>({ok:false,reason:"invalid_target"}),manual:async()=>{calls++;}});
 assert.equal((await send("[LAB:REMOVE]",a)).reason,"unknown_command");assert.equal((await send("DOM",null)).reason,"target_required");
 assert.equal((await send("DOM",b)).reason,"invalid_target");assert.equal(calls,0);
});

test("shared parser accepts whitespace and optional final period for every command",()=>{
 for(const name of commands){
  for(const marker of ["[LAB:"+name+"]","[ LAB : "+name+" ] .","[LAB "+name+"].","LAB "+name+".","LAB: "+name+".","  [lab:\u00a0"+name.toLowerCase()+"]  . ","[LOCAL_AGENT_BRIDGE : "+name+"]."]){
   assert.equal(parseCommand(marker,true),name,marker);
   assert.equal(parseCommand(marker),name,marker);
  }
  assert.equal(parseCommand(name+"."),name);
  assert.equal(parseCommand(name+".",true),null);
 }
 for(const value of ["[LAB:STATUS","LAB STATUS]","[LAB:STATUS] extra.","[LAB:REMOVE].","[LAB:STATUS] [LAB:HELP].","[LAB:STATUS]..","prefix LAB STATUS."]){
  assert.equal(parseCommand(value,true),null,value);
 }
});
