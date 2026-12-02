"use strict";
const assert=require("node:assert/strict");
const {createClient}=require("./client.js");
const {test}=require("node:test");
test("test command has exact target and independent prompt; no scheduler settings",async()=>{
  const requests=[];const c=createClient(async m=>{requests.push(m);return {ok:true};});
  await c.test("https://chatgpt.com/c/a","hello");
  assert.deepEqual(requests,[{type:"bridge:ui-v1-test",conversationUrl:"https://chatgpt.com/c/a",text:"hello"}]);
});
test("UI client exposes distinct actions without side effects",async()=>{
  const requests=[];const c=createClient(async m=>{requests.push(m);return {ok:true};});
  await c.snapshot();await c.add({tabId:7,conversationUrl:"a"});await c.change("a","start");await c.open("a");await c.agent("connect");
  assert.deepEqual(requests.map(m=>m.type),["bridge:ui-v1-snapshot","bridge:ui-v1-add","bridge:ui-v1-change","bridge:ui-v1-open","bridge:ui-v1-agent"]);
});
