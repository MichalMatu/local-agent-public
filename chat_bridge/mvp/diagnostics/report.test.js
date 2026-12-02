"use strict";
const {test}=require("node:test"),assert=require("node:assert/strict");
const {buildReport,commands}=require("./report.js");
const a="https://chatgpt.com/c/a",b="https://chatgpt.com/c/b";
function fixture(){return {conversationUrl:a,snapshot:{version:"0.9.20",masterEnabled:false,
 defaults:{intervalMinutes:10,prompt:"PRIVATE_DEFAULT"},schedules:[
 {conversationUrl:a,enabled:true,intervalMinutes:2,nextWakeAt:null,lastStatus:"busy",prompt:"PRIVATE_A",lastTrace:[{phase:"BUSY",at:10,detail:"PRIVATE_TRACE"}]},
 {conversationUrl:b,enabled:false,prompt:"PRIVATE_B"}],lastTest:{conversationUrl:b,status:"clicked",kind:"test",text:"PRIVATE_B"},
 agent:{status:"Connected",key:"PRIVATE_KEY"}},alarms:[{name:"wake",scheduledTime:100}],dom:{ok:true,url:a,generating:true,composer:{present:true,length:2},send:{present:false},latest:{role:"assistant",identity:"a1",text:"PRIVATE_DOM",streaming:true}}};}
test("all read-only report commands have defined outputs without mutation",()=>{
 const input=fixture(),before=structuredClone(input);
 for(const command of commands){const r=buildReport(command,input);assert.equal(r.ok,true);assert.equal(r.command,command);assert.doesNotMatch(JSON.stringify(r),/PRIVATE_/);}
 assert.deepEqual(input,before);
});
test("selected chat diagnostics cannot mix results from another chat",()=>{
 const r=buildReport("DEBUG",fixture());assert.deepEqual(r.schedules.map(s=>s.conversationUrl),[a]);assert.equal(r.lastManual,null);
 assert.deepEqual(r.schedules[0].trace,[{phase:"BUSY",at:10}]);assert.equal(r.dom.generating,true);
 assert.equal(r.dom.latest.identity,"a1");assert.equal(r.alarms[0].scheduledTime,100);
});
test("DOM observation from a different target is not returned",()=>{
 const f=fixture();f.dom.url=b;assert.equal(buildReport("DOM",f).dom.reason,"target_unavailable");assert.equal(buildReport("DEBUG",f).dom,null);
});
test("global local report lists technical schedules, rejects unknown commands",()=>{
 const f=fixture();delete f.conversationUrl;
 assert.equal(buildReport("CHATS",f).chats.length,2);
 assert.deepEqual(buildReport("REMOVE",f),{ok:false,reason:"unknown_command"});
});
