"use strict";
// Regression contract for the three confirmed minimal fixes.
const {test}=require("node:test"),assert=require("node:assert/strict");
const {create,KEY}=require("../../lab/multichat/registry.js");
const {createScheduler}=require("../../lab/multichat/scheduler.js");
const url="https://chatgpt.com/c/a", b="https://chatgpt.com/c/b";
function fixture({deliver,seed={},defaultMaster=true}={}){
 const data=structuredClone(seed), calls=[];
 let time=1000000,seq=0,deadline=null,failArm=false,failWrite=false;
 const storage={get:async keys=>structuredClone(Object.fromEntries(keys.filter(k=>Object.hasOwn(data,k)).map(k=>[k,data[k]]))),set:async patch=>{
   Object.assign(data,structuredClone(patch));if(failWrite){failWrite=false;throw Error("lost_write_ack");}
 }};
 const canonical=x=>typeof x==="string"&&/^https:\/\/chatgpt\.com\/c\/[a-z]+$/.test(x)?x:"";
 const make=()=>createScheduler({registry:create(storage,canonical),canonical,now:()=>time,id:()=>String(++seq),defaultMaster,
  alarm:{arm:async t=>{if(failArm){failArm=false;throw Error("alarm_failed");}deadline=t;},clear:async()=>{if(failArm){failArm=false;throw Error("alarm_failed");}deadline=null;}},
  deliver:async req=>{calls.push(req);return deliver?deliver(req):{status:"clicked"};}});
 const s=make();
 return {s,make,data,calls,now:()=>time,advance:ms=>{time+=ms;},deadline:()=>deadline,
  consumeAlarm:()=>{deadline=null;},failArm:()=>{failArm=true;},failWrite:()=>{failWrite=true;},
  add:async(u=url,p="test")=>{await s.add({conversationUrl:u,prompt:p,intervalMinutes:2});await s.change(u,"start");}};
}
test("ordinary due alarm survives worker wake, old missed intervals still skip",async()=>{
 const h=fixture();await h.add();h.advance(120000);const restarted=h.make();await restarted.initialize();await restarted.onAlarm();
 assert.equal(h.calls.length,1);assert.equal((await restarted.list())[0].nextWakeAt,h.now()+120000);
 h.advance(600000);const next=h.make();await next.initialize();await next.onAlarm();assert.equal(h.calls.length,1);assert.equal((await next.list())[0].nextWakeAt,h.now()+120000);
});
test("repeating Master ON preserves the deadline and live attempt",async()=>{
 let release,entered,still;const gate=new Promise(r=>release=r),start=new Promise(r=>entered=r);
 const h=fixture({deliver:async req=>{still=req.stillCurrent;entered();await gate;return {status:"clicked"};}});
 await h.add();await h.s.setMaster(true);const deadline=h.deadline();h.advance(10000);await h.s.setMaster(true);assert.equal(h.deadline(),deadline);
 h.advance(110000);const sending=h.s.onAlarm();await start;
 try{await h.s.setMaster(true);assert.equal(await still(),true);}finally{release();await sending;}
 assert.equal((await h.s.list())[0].lastStatus,"clicked");
});
test("outer whitespace is normalized before dispatch, internal formatting is unchanged",async()=>{
 const {sendOnce}=await import("../../lab/send.mjs");
 const h=fixture();const raw=" \n test  two \n lines \n ";await h.add(url,raw);h.advance(120000);await h.s.onAlarm();
 const expected=raw.trim();assert.equal(h.calls[0].text,expected);assert.equal((await h.s.list())[0].prompt,raw);
 let clicks=0;assert.equal(sendOnce({state:{busy:()=>false,sendButton:()=>({disabled:false,click:()=>clicks++})}}).status,"clicked");assert.equal(clicks,1);
 const manual=await h.s.manual(url,raw);await manual.completion;assert.equal(h.calls[1].text,expected);
 const run=await h.s.manual(url,"ignored","run");await run.completion;assert.equal(h.calls[2].text,expected);
});
test("Master OFF and Stop keep their existing meanings; manual tests still independent",async()=>{
 const h=fixture();await h.add();await h.s.setMaster(false);h.advance(300000);
 const restarted=h.make();await restarted.initialize();await restarted.onAlarm();assert.equal(h.calls.length,0);
 const op=await restarted.manual(url,"test");await op.completion;assert.equal(h.calls.length,1);
 assert.equal((await restarted.list())[0].enabled,true);assert.equal(h.deadline(),null);
});
