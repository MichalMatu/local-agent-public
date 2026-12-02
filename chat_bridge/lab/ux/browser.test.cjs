"use strict";
const assert=require("node:assert/strict"),fs=require("node:fs"),path=require("node:path");
const {chromium}=require(process.env.LOCAL_AGENT_PLAYWRIGHT_MODULE||"playwright");
(async()=>{
const browser=await chromium.launch({headless:true});
try{
 const page=await browser.newPage({viewport:{width:520,height:600}});
 const errors=[];page.on("pageerror",e=>errors.push(e.message));
 await page.route("**/*",async r=>{const u=new URL(r.request().url());const file=u.pathname.slice(1);if(u.origin!=="https://ux-lab.invalid"||!["popup.html","popup.css","client.js","presentation.js","view.js"].includes(file))return r.abort();return r.fulfill({contentType:file.endsWith(".js")?"text/javascript":file.endsWith(".css")?"text/css":"text/html",body:fs.readFileSync(path.join(__dirname,file))});});
 await page.addInitScript(()=>{
 const url="https://chatgpt.com/c/a",b="https://chatgpt.com/c/b";
 window.lab={requests:[],snapshot:{ok:true,activeChat:{conversationUrl:b,tabId:2,title:"Project B"},schedules:[{conversationUrl:url,conversationTitle:"Project A",intervalMinutes:10,prompt:"Saved prompt",enabled:false,nextWakeAt:null,lastStatus:"stopped"}],masterEnabled:true,defaults:{intervalMinutes:10,prompt:"Default"},agent:{paired:true,reachable:true},version:"Fixture"}};
 window.chrome={runtime:{sendMessage:async m=>{lab.requests.push(m);const s=lab.snapshot;switch(m.type){case "bridge:ui-v1-snapshot":return structuredClone(s);case "bridge:ui-v1-diagnostic":return {ok:true,command:m.command,chats:s.schedules.map(x=>({conversationUrl:x.conversationUrl})),dom:m.command==="DOM"?{url:m.conversationUrl,generating:false}:null};case "bridge:ui-v1-diagnostic-feedback":s.lastTest={conversationUrl:m.conversationUrl,kind:"test",status:"clicked",attemptId:"feedback-one"};return {ok:true,attemptId:"feedback-one",status:"sending"};case "bridge:ui-v1-master":s.masterEnabled=m.enabled;return {ok:true};case "bridge:ui-v1-test":s.lastTest={conversationUrl:m.conversationUrl,kind:"test",status:"clicked"};return {ok:true,status:"clicked"};case "bridge:ui-v1-change":{const item=s.schedules.find(x=>x.conversationUrl===m.conversationUrl);if(m.action==="start")item.enabled=true;else if(m.action==="update")Object.assign(item,m.settings);else if(m.action==="remove")s.schedules=s.schedules.filter(x=>x.conversationUrl!==m.conversationUrl);return {ok:true};}case "bridge:ui-v1-add":s.schedules.push({conversationUrl:b,conversationTitle:"Project B",intervalMinutes:5,prompt:"B",enabled:false,lastStatus:"stopped"});return {ok:true};default:return {ok:true};}}}};
 });
 await page.goto("https://ux-lab.invalid/popup.html");
 await page.getByRole("heading",{name:"Project A",exact:true}).waitFor();
 assert.equal(await page.locator("nav button").count(),3);assert.equal(await page.locator("#test,#masterNotice,#currentChat").count(),0);
 await page.getByRole("button",{name:"Start",exact:true}).click();
 await page.getByRole("button",{name:"Stop",exact:true}).waitFor();
 await page.getByRole("button",{name:"Add current"}).click();
 await page.getByRole("heading",{name:"Project B",exact:true}).waitFor();
 const a=page.locator(".card").filter({has:page.getByRole("heading",{name:"Project A",exact:true})});
 await a.getByRole("button",{name:"Test",exact:true}).click();
 await a.getByText("Test: Send clicked",{exact:true}).waitFor();
 assert.equal(await page.locator("#chats").isVisible(),true);
 assert.equal(await page.locator(".manual-result:not([hidden])").count(),1);
 const report=await page.evaluate(()=>({tests:lab.requests.filter(m=>m.type==="bridge:ui-v1-test"),s:lab.snapshot.schedules}));
 assert.deepEqual(report.tests,[{type:"bridge:ui-v1-test",conversationUrl:"https://chatgpt.com/c/a",text:"LAB TEST - odpowiedz OK"}]);
 assert.equal(report.s[0].prompt,"Saved prompt");assert.equal(report.s[0].enabled,true);
 await page.getByRole("button",{name:"Agent",exact:true}).click();await page.getByRole("heading",{name:"Local Agent",exact:true}).waitFor();
 assert.equal(await page.locator("#chats").isVisible(),false);
 assert.equal(await page.locator("#useParent").isEnabled(),true);
 await page.getByRole("button",{name:"LAB",exact:true}).click();await page.getByRole("button",{name:"CHATS",exact:true}).click();await page.waitForFunction(()=>document.querySelector("#labOutput").textContent.includes("https://chatgpt.com/c/a"));
 assert.equal(await page.locator("#labTarget").count(),0);
 await page.getByRole("button",{name:"DOM",exact:true}).click();
 await page.waitForFunction(()=>document.querySelector("#labOutput").textContent.includes('"generating": false'));
 assert.deepEqual(await page.evaluate(()=>lab.requests.filter(x=>x.type==="bridge:ui-v1-diagnostic"&&x.command==="DOM").map(x=>x.conversationUrl)),["https://chatgpt.com/c/b"]);
 // LAB has a different intrinsic width from Chats. Test its actual edges,
 // not only the outer document (overflow:hidden can conceal clipping).
 for(const mode of ["light","dark"]){
   await page.emulateMedia({colorScheme:mode});
   const geometry=await page.evaluate(()=>{
     const main=document.querySelector("main"),area=main.getBoundingClientRect();
     const style=getComputedStyle(main);
     const left=area.left+main.clientLeft+parseFloat(style.paddingLeft);
     const right=area.left+main.clientLeft+main.clientWidth-parseFloat(style.paddingRight);
     const pre=document.querySelector("#labOutput"),previous=pre.textContent;
     pre.textContent=JSON.stringify({url:"https://chatgpt.com/c/"+"x".repeat(500),trace:["y".repeat(2000)]},null,2);
     const nodes=[...document.querySelectorAll("#lab .section-head button,.lab-actions button,#labOutput")];
     const edges=nodes.map(node=>{const r=node.getBoundingClientRect();return {name:node.id||node.textContent,x:r.left,right:r.right,nowrap:node.tagName!=="BUTTON"||getComputedStyle(node).whiteSpace==="nowrap"};});
     const result={left,right,edges,mainOverflow:main.scrollWidth>main.clientWidth+1,reportOverflow:pre.scrollWidth>pre.clientWidth+1};
     pre.textContent=previous;
     return result;
   });
   assert.equal(geometry.mainOverflow,false,mode+" main horizontal overflow");
   assert.equal(geometry.reportOverflow,false,mode+" JSON horizontal overflow");
   for(const edge of geometry.edges){assert.ok(edge.x>=geometry.left-1&&edge.right<=geometry.right+1,mode+" clipped: "+edge.name);assert.equal(edge.nowrap,true);}
 }
 assert.equal(await page.locator("#labListen").count(),0);
 await page.getByRole("button",{name:"Send report",exact:true}).click();
 await page.getByText("Report: Send clicked",{exact:true}).waitFor();
 assert.deepEqual(await page.evaluate(()=>lab.requests.filter(x=>x.type==="bridge:ui-v1-diagnostic-feedback")),[{type:"bridge:ui-v1-diagnostic-feedback",command:"DOM",conversationUrl:"https://chatgpt.com/c/b"}]);
 await page.locator("#labRefresh").click();
 assert.equal(await page.evaluate(()=>lab.requests.filter(x=>x.type==="bridge:ui-v1-diagnostic-feedback").length),1);
 await page.locator("#master").uncheck();await page.waitForFunction(()=>lab.snapshot.masterEnabled===false);
 await page.locator('nav button[data-view="chats"]').click();
 await a.getByText("Paused by Master",{exact:true}).waitFor();
 assert.equal(await a.getByRole("button",{name:"Test",exact:true}).isEnabled(),true);
 const bcard=page.locator(".card").filter({has:page.getByRole("heading",{name:"Project B",exact:true})});
 await bcard.getByRole("button",{name:"Test",exact:true}).click();
 await bcard.getByText("Test: Send clicked",{exact:true}).waitFor();
 assert.equal(await a.locator(".manual-result").isVisible(),false);
 assert.deepEqual(await page.evaluate(()=>lab.requests.filter(m=>m.type==="bridge:ui-v1-test").map(m=>m.conversationUrl)),["https://chatgpt.com/c/a","https://chatgpt.com/c/b"]);
 assert.match(await a.locator('[data-field="state"]').textContent(),/Paused by Master/);
 const geometry=await page.evaluate(()=>({width:document.documentElement.clientWidth,height:document.documentElement.clientHeight,overflow:document.documentElement.scrollWidth>document.documentElement.clientWidth,
   rows:[...document.querySelectorAll(".card-actions")].map(row=>({fits:row.scrollWidth<=row.clientWidth+1,top:[...row.children].map(b=>Math.round(b.getBoundingClientRect().top)),labels:[...row.children].map(b=>getComputedStyle(b).whiteSpace)})),
   add:getComputedStyle(document.querySelector("#add")).whiteSpace}));
 assert.equal(geometry.width,520);assert.equal(geometry.height,600);assert.equal(geometry.overflow,false);
 for(const row of geometry.rows){assert.equal(row.fits,true);assert.equal(new Set(row.top).size,1);assert.ok(row.labels.every(x=>x==="nowrap"));}assert.equal(geometry.add,"nowrap");
 assert.equal(await page.locator('[data-field="remove-confirm"]').count(),0);
 await a.getByRole("button",{name:"Remove",exact:true}).click();
 await a.waitFor({state:"detached"});
 assert.deepEqual(await page.evaluate(()=>lab.snapshot.schedules.map(s=>s.conversationUrl)),["https://chatgpt.com/c/b"]);
 assert.deepEqual(await page.evaluate(()=>lab.requests.filter(m=>m.type==="bridge:ui-v1-change"&&m.action==="remove").map(m=>m.conversationUrl)),["https://chatgpt.com/c/a"]);
 assert.deepEqual(errors,[]);console.log("UX_BROWSER_PASS: 520x600, single-line buttons, three tabs, direct per-card Test, master off, LAB, one-click removal");
}finally{await browser.close();}
})().catch(e=>{console.error(e);process.exitCode=1;});
