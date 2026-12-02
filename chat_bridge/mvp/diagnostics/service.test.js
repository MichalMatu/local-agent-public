"use strict";
const {test}=require("node:test"),assert=require("node:assert/strict");
const {createDiagnosticService}=require("./service.js");
const a="https://chatgpt.com/c/a",b="https://chatgpt.com/c/b";
function fixture(inspect){
 const calls=[];
 const query=createDiagnosticService({snapshot:async()=>{calls.push("snapshot");return {schedules:[{conversationUrl:a},{conversationUrl:b}]};},
  alarms:async()=>{calls.push("alarms");return [{name:"wake",scheduledTime:10}];},
  inspect:async url=>{calls.push(url);return inspect?inspect(url):{ok:true,url,generating:false};},
  canonical:url=>[a,b].includes(url)?url:"",version:()=>"fixture"});
 return {query,calls};
}
test("unknown command or invalid target never calls dependencies",async()=>{
 const h=fixture();
 assert.equal((await h.query("REMOVE",a)).reason,"unknown_command");
 assert.equal((await h.query("DOM")).reason,"target_required");
 assert.equal((await h.query("DEBUG","https://example.com")).reason,"invalid_target");
 assert.deepEqual(h.calls,[]);
});
test("global STATUS and DEBUG do not inspect conversation DOM",async()=>{
 const h=fixture();await h.query("STATUS");const r=await h.query("DEBUG");
 assert.deepEqual(h.calls,["snapshot","snapshot","alarms"]);assert.equal(r.schedules.length,2);
});
test("selected DOM and DEBUG inspect just the requested chat",async()=>{
 const h=fixture();const r=await h.query("DOM",b);
 assert.equal(r.dom.url,b);assert.deepEqual(h.calls,["snapshot",b]);
 const debug=await h.query("DEBUG",a);assert.equal(debug.schedules.length,1);assert.equal(debug.dom.url,a);
 assert.deepEqual(h.calls,["snapshot",b,"snapshot","alarms",a]);
});
test("failed inspection remains diagnostic data; no retry",async()=>{
 const h=fixture(()=>{throw Error("gone");});const r=await h.query("DOM",a);
 assert.deepEqual(r.dom,{ok:false,reason:"inspection_unavailable"});assert.deepEqual(h.calls,["snapshot",a]);
});
