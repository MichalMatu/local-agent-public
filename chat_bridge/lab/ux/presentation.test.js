"use strict";
const {test}=require("node:test"),assert=require("node:assert/strict");
const {countdown}=require("./presentation.js");
const {createClient}=require("./client.js");
test("countdown derives from deadline and never mutates schedules",()=>{
 assert.equal(countdown(61000,0),"1m 01s");assert.equal(countdown(0,1000),"0m 00s");assert.equal(countdown(null),"—");
});
test("master, defaults and run-now use independent commands",async()=>{
 const calls=[];const api=createClient(async x=>{calls.push(x);return {ok:true};});
 await api.master(false);await api.defaults({intervalMinutes:5,prompt:"Default"});await api.run("https://chatgpt.com/c/a");
 assert.deepEqual(calls,[{type:"bridge:ui-v1-master",enabled:false},{type:"bridge:ui-v1-defaults",settings:{intervalMinutes:5,prompt:"Default"}},{type:"bridge:ui-v1-run",conversationUrl:"https://chatgpt.com/c/a"}]);
});

test("LAB query uses explicit command and target",async()=>{const calls=[];const api=createClient(async m=>{calls.push(m);return {ok:true};});await api.diagnostic("DOM","https://chatgpt.com/c/a");assert.deepEqual(calls,[{type:"bridge:ui-v1-diagnostic",command:"DOM",conversationUrl:"https://chatgpt.com/c/a"}]);});
