"use strict";
const {test}=require("node:test"),assert=require("node:assert/strict");
const {findCommand,createListener}=require("./listener.js");
const a="https://chatgpt.com/c/a",b="https://chatgpt.com/c/b";
const sample=(id="a2",text="[LAB:STATUS]",extra={})=>({ok:true,url:a,generating:false,turnCount:2,composer:{present:true,length:0},latestAssistant:{identity:id},
 latest:{role:"assistant",identity:id,text,commandText:text.trim(),quoted:false},...extra});
test("only complete standalone read-only assistant markers qualify",()=>{
 assert.equal(findCommand(sample()),"STATUS");
 for(const command of ["STATUS","DEBUG","CHATS","SETTINGS","CAPABILITIES","HELP","DOM"]){
  const marker="[LAB:"+command+"]";
  assert.equal(findCommand(sample("a2","Explanation\n"+marker,{latest:{...sample().latest,text:"Explanation\n"+marker,commandText:marker}})),command);
 }
 for(const text of ["STATUS","[LAB:REMOVE]","[LAB:STATUS] extra","[LA_BRIDGE_FEEDBACK] command=STATUS {}","[LAB:STATUS]\n[LAB:DEBUG]"])
  assert.equal(findCommand(sample("a2",text)),null);
 for(const fields of [{role:"user"},{quoted:true},{identity:null}])
  assert.equal(findCommand(sample("a2","[LAB:STATUS]",{latest:{...sample().latest,...fields}})),null);
 assert.equal(findCommand(sample("a2","[LAB:STATUS]",{generating:true})),null);
});
function fixture(){
 const saved=new Map(),calls=[];let d=sample("a1"),target={conversationUrl:a,tabId:1},failure=null;
 const make=()=>createListener({active:async()=>target,read:async url=>structuredClone(saved.get(url)),write:async(url,x)=>{saved.set(url,structuredClone(x));},
 inspect:async url=>{calls.push(["inspect",url]);return d;},feedback:async(c,url)=>{calls.push(["feedback",c,url]);if(failure)throw Error(failure);return {ok:true,attemptId:"one"};}});
 return {make,calls,saved,set:x=>{d=x;},target:x=>{target=x;},fail:(reason="unknown")=>{failure=reason;},recover:()=>{failure=null;}};
}
test("automatic baseline, shrinking visible count, repeated new commands and no replay",async()=>{
 const h=fixture(),s=h.make();await s.tick();assert.equal(h.calls.some(x=>x[0]==="feedback"),false);
 h.set(sample("a2","[LAB:STATUS]",{turnCount:1}));await Promise.all([s.tick(),s.tick()]);await h.make().tick();
 assert.deepEqual(h.calls.filter(x=>x[0]==="feedback"),[["feedback","STATUS",a]]);
 h.set(sample("a3","[LAB:DOM]"));await s.tick();h.set(sample("a2"));await s.tick();
 assert.deepEqual(h.calls.filter(x=>x[0]==="feedback"),[["feedback","STATUS",a],["feedback","DOM",a]]);
});
test("no active chat or wrong route cannot dispatch",async()=>{
 const h=fixture(),s=h.make();h.target(null);await s.tick();assert.deepEqual(h.calls,[]);
 h.target({conversationUrl:a,tabId:1});await s.tick();h.set(sample("b1","[LAB:STATUS]",{url:b}));await s.tick();
 h.target({conversationUrl:b,tabId:2});await s.tick();assert.equal(h.calls.some(x=>x[0]==="feedback"),false);
});
test("busy and draft defer; uncertain feedback is not replayed",async()=>{
 const h=fixture(),s=h.make();await s.tick();
 h.set(sample("a2","[LAB:STATUS]",{generating:true}));await s.tick();
 h.set(sample("a2","[LAB:STATUS]",{composer:{present:true,length:12}}));await s.tick();
 assert.equal(h.calls.some(x=>x[0]==="feedback"),false);
 h.set(sample());h.fail();await s.tick();await h.make().tick();
 assert.deepEqual(h.calls.filter(x=>x[0]==="feedback"),[["feedback","STATUS",a]]);
});

test("an assistant ID observed before its marker text is rendered remains eligible",async()=>{
 const h=fixture(),s=h.make();await s.tick();
 h.set(sample("a2",""));await s.tick();assert.equal(s.status().status,"no_command");
 h.set(sample("a2","[LAB:STATUS]"));await s.tick();
 assert.deepEqual(h.calls.filter(x=>x[0]==="feedback"),[["feedback","STATUS",a]]);
});
test("empty conversation is initialized before its first answer",async()=>{
 const h=fixture(),s=h.make();
 h.set(sample(null,"",{latest:null,latestAssistant:null}));await s.tick();
 assert.equal(s.status().status,"baseline");
 h.set(sample());await s.tick();
 assert.deepEqual(h.calls.filter(x=>x[0]==="feedback"),[["feedback","STATUS",a]]);
});
test("whitespace-only editor does not block the automatic response",async()=>{
 const h=fixture(),s=h.make();await s.tick();
 h.set(sample("a2","[LAB:STATUS]",{composer:{present:true,length:1,empty:true}}));await s.tick();
 assert.deepEqual(h.calls.filter(x=>x[0]==="feedback"),[["feedback","STATUS",a]]);
});

test("known admission rejection does not consume the new marker",async()=>{
 const h=fixture(),s=h.make();await s.tick();
 h.set(sample());h.fail("attempt_in_progress");await s.tick();
 assert.equal(s.status().status,"attempt_in_progress");
 assert.deepEqual(h.saved.get(a).seen,["a1"]);
 h.recover();await s.tick();await h.make().tick();
 assert.deepEqual(h.saved.get(a).seen,["a1","a2"]);
 assert.deepEqual(h.calls.filter(x=>x[0]==="feedback"),[["feedback","STATUS",a],["feedback","STATUS",a]]);
});

test("automatic listener uses the same whitespace and punctuation grammar",()=>{
 for(const name of ["STATUS","DEBUG","HELP","CHATS","SETTINGS","CAPABILITIES","DOM"]){
  for(const marker of [" [ LAB : "+name+" ] . ","LAB "+name+".","[LAB "+name+"]."]){
   assert.equal(findCommand(sample("a2",marker)),name,marker);
  }
 }
});
