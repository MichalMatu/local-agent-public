"use strict";
// Actual unpacked MV3 extension and Chrome messaging, against intercepted local HTML only.
const assert = require("node:assert/strict"), fs = require("node:fs"), path = require("node:path"), os = require("node:os");
const { chromium } = require(process.env.LOCAL_AGENT_PLAYWRIGHT_MODULE || "playwright");
const root = path.resolve(__dirname,"..");
const url = "https://chatgpt.com/c/bridge-mvp-fixture";
const fixture = '<!doctype html><meta charset="utf-8"><title>Bridge fixture</title><form><div class="ProseMirror" contenteditable="true"></div><button type="button" aria-label="Start Voice">Voice</button></form><script>const form=document.querySelector("form"),editor=form.querySelector(".ProseMirror");window.sent=[];window.busy=false;window.events=[];window.update=()=>{const b=document.createElement("button");b.type=busy||!editor.innerText.trim()?"button":"submit";b.setAttribute("aria-label",busy?"Stop":b.type==="submit"?"Send":"Start Voice");form.querySelector("button").replaceWith(b);};editor.addEventListener("input",()=>{events.push(editor.innerText);update()});form.addEventListener("submit",e=>{e.preventDefault();sent.push(editor.innerText);editor.textContent="";update()});</script>';
(async()=>{
 const dir=fs.mkdtempSync(path.join(os.tmpdir(),"bridge-mvp-profile-"));
 const context=await chromium.launchPersistentContext(dir,{channel:"chromium",headless:true,
  args:["--disable-extensions-except="+root,"--load-extension="+root]});
 try {
  await context.route("https://chatgpt.com/**",r=>r.request().url()===url?r.fulfill({contentType:"text/html",body:fixture}):r.abort());
  await context.route("http://127.0.0.1:8768/**",r=>r.abort());
  // Resolve the loaded extension from Chrome's own extension manager, not a
  // transient serviceworker event (an idle MV3 worker can already be suspended).
  const manager=await context.newPage();
  await manager.goto("chrome://extensions/");
  const item=manager.locator("extensions-item").filter({hasText:"Local Agent Chat Bridge"});
  try { await item.waitFor({state:"attached",timeout:15000}); }
  catch (error) {
    console.error("EXTENSIONS",await manager.locator("extensions-item").allTextContents());
    console.error("WORKERS",context.serviceWorkers().map(w=>w.url()));
    throw error;
  }
  const id=await item.getAttribute("id");
  assert.match(id||"",/^[a-p]{32}$/);
  console.log("EXTENSION REGISTERED",id);
  await manager.close();
  const popup=await context.newPage();
  popup.on("pageerror", e => console.error("POPUP ERROR", e.message));
  popup.on("requestfailed", r => console.error("POPUP REQUEST FAILED", r.url(), r.failure()));
  await popup.goto("chrome-extension://"+id+"/lab/ux/popup.html");
  const chat=await context.newPage();await chat.goto(url);await chat.bringToFront();
  const command=async (action,payload={})=>popup.evaluate(({action,payload})=>chrome.runtime.sendMessage({type:"bridge:ui-v1-"+action,...payload}),{action,payload});
  const state=async()=>command("snapshot");
  const wait=async predicate=>{let last;for(let i=0;i<100;i++){try{last=await state();if(predicate(last))return last;}catch(error){last=String(error);}await new Promise(r=>setTimeout(r,100));}throw Error("state timeout: "+JSON.stringify(last));};
  let s=await wait(s=>s.ok&&s.activeChat?.conversationUrl===url);
  assert.equal(s.masterEnabled,false);assert.equal(s.schedules.length,0);
  assert.equal((await command("add",{target:s.activeChat})).ok,true);
  assert.equal((await command("change",{conversationUrl:url,action:"update",settings:{intervalMinutes:2,prompt:"Saved wake",reopen:false}})).ok,true);
  assert.equal((await command("change",{conversationUrl:url,action:"start"})).ok,true);
  s=await state();assert.equal(s.schedules[0].enabled,true);assert.equal(s.schedules[0].nextWakeAt,null);
  // Popup must be the true extension origin. Test its actual UI, not a mocked RPC.
  await popup.bringToFront();
  await popup.locator("#chatList .card").waitFor();
  console.log("POPUP READY");
  assert.equal(await popup.locator("nav button").count(),3);
  await chat.evaluate(()=>{document.querySelector(".ProseMirror").textContent="old draft";update();});
  await popup.locator("#chatList .card").getByRole("button",{name:"Test",exact:true}).click();
  s=await wait(s=>s.lastTest?.status==="clicked");
  assert.deepEqual(await chat.evaluate(()=>sent),["LAB TEST - odpowiedz OK"]);
  assert.ok((await chat.evaluate(()=>events)).some(x=>x.trim()===""));
  assert.equal(s.schedules[0].prompt,"Saved wake");assert.equal(s.schedules[0].nextWakeAt,null);
  assert.ok(s.lastTest.trace.some(x=>x.phase==="CLICK"));
  await popup.locator("#chatList .card").getByText("Test: Send clicked",{exact:true}).waitFor();
  assert.equal((await command("run",{conversationUrl:url})).ok,true);
  s=await wait(s=>s.lastTest?.kind==="run"&&s.lastTest?.status==="clicked");
  assert.deepEqual(await chat.evaluate(()=>sent),["LAB TEST - odpowiedz OK","Saved wake"]);
  await chat.evaluate(()=>{const b=document.createElement("span");b.dataset.testid="attachment-preview";document.querySelector("form").append(b);});
  assert.equal((await command("test",{conversationUrl:url,text:"Never send attachment"})).ok,true);
  s=await wait(s=>s.lastTest?.status==="attachment");
  assert.deepEqual(await chat.evaluate(()=>sent),["LAB TEST - odpowiedz OK","Saved wake"]);
  await chat.evaluate(()=>document.querySelector('[data-testid="attachment-preview"]').remove());
  assert.equal((await command("master",{enabled:true})).ok,true);
  s=await state();assert.ok(s.schedules[0].nextWakeAt>Date.now());
  assert.equal((await command("master",{enabled:false})).ok,true);
  s=await state();assert.equal(s.schedules[0].enabled,true);assert.equal(s.schedules[0].nextWakeAt,null);
  // The real action popup leaves its underlying chat active. In this fixture
  // the popup is a normal tab; activate the chat and dispatch UI clicks in the background.
  await chat.bringToFront();
  await popup.waitForFunction(()=>!document.querySelector("#labSend").disabled);
  await popup.locator('nav [data-view="lab"]').evaluate(b=>b.click());
  await popup.getByRole("button",{name:"DEBUG",exact:true}).evaluate(b=>b.click());
  await popup.locator("#labOutput").waitFor();
  await popup.waitForFunction(()=>document.querySelector("#labOutput").textContent.includes('"lastManual"'));
  const before=await chat.locator("body").innerHTML();
  assert.equal(await popup.locator("#labTarget").count(),0);
  await popup.getByRole("button",{name:"DOM",exact:true}).evaluate(b=>b.click());
  await popup.waitForFunction(()=>document.querySelector("#labOutput").textContent.includes('"composer"'));
  const report=JSON.parse(await popup.locator("#labOutput").textContent());
  assert.equal(report.dom.url,url);assert.equal(report.dom.composer.present,true);
  assert.equal(await chat.locator("body").innerHTML(),before);
  assert.deepEqual(await chat.evaluate(()=>sent),["LAB TEST - odpowiedz OK","Saved wake"]);
  assert.equal((await state()).schedules[0].nextWakeAt,null);
  // Explicit round trip, no timer change and no replay on a query.
  const previousAttempt=(await state()).lastTest?.attemptId;
  await popup.getByRole("button",{name:"Send report",exact:true}).evaluate(b=>b.click());
  s=await wait(s=>s.lastTest?.attemptId!==previousAttempt&&s.lastTest?.status==="clicked"&&s.lastTest?.trace?.some(x=>x.phase==="CLICK"));
  const feedbackAttempt=s.lastTest.attemptId;
  const delivered=await chat.evaluate(()=>sent);
  assert.equal(delivered.length,3);
  assert.match(delivered[2],/^\[LA_BRIDGE_FEEDBACK\] command=DOM /);
  const feedback=JSON.parse(delivered[2].slice(delivered[2].indexOf("{")));
  assert.equal(feedback.dom.url,url);assert.equal(feedback.dom.composer.present,true);
  assert.equal(s.schedules[0].prompt,"Saved wake");assert.equal(s.schedules[0].nextWakeAt,null);
  await popup.locator("#labRefresh").evaluate(b=>b.click());
  await popup.waitForFunction(()=>document.querySelector("#labOutput").textContent.includes('"composer"'));
  assert.equal((await chat.evaluate(()=>sent)).length,3);
  // Exercise the real content observer -> worker message -> diagnostic
  // listener -> frozen Send path, without explicitly invoking tick().
  await chat.bringToFront();
  await chat.evaluate(()=>{
    const old=document.createElement("article");old.dataset.turnKey="pair";
    old.innerHTML='<h4 data-conversation-role="user">You said:</h4><div data-user-message-bubble>request</div><h4 data-conversation-role="assistant">ChatGPT said:</h4><div data-response-body="old"><div data-markdown-text-style="assistant-message">ordinary answer</div></div>';
    document.body.prepend(old);
  });
  const waitLab=async predicate=>{
    let last;
    for(let i=0;i<80;i++){
      last=await command("diagnostic",{command:"DEBUG",conversationUrl:url});
      if(predicate(last.listener))return last.listener;
      await new Promise(r=>setTimeout(r,100));
    }
    throw Error("automatic LAB observer timeout: "+JSON.stringify(last));
  };
  await waitLab(x=>x?.identity==="old");
  assert.equal((await chat.evaluate(()=>sent)).length,3);
  await chat.evaluate(()=>{
    const body=document.querySelector("[data-response-body]");body.setAttribute("data-response-body","quoted");
    body.firstElementChild.innerHTML='<blockquote>[LAB:STATUS]</blockquote>';
  });
  await waitLab(x=>x?.identity==="quoted"&&x.status==="no_command");
  assert.equal((await chat.evaluate(()=>sent)).length,3);
  await chat.evaluate(()=>{
    const body=document.querySelector("[data-response-body]");body.setAttribute("data-response-body","fresh");
    body.firstElementChild.textContent="";
  });
  await waitLab(x=>x?.identity==="fresh"&&x.status==="no_command");
  await chat.evaluate(()=>{document.querySelector("[data-response-body] > div").textContent="[LAB:STATUS]";});
  s=await wait(s=>s.lastTest?.attemptId!==feedbackAttempt&&s.lastTest?.status==="clicked");
  const roundtrip=await chat.evaluate(()=>sent);
  assert.equal(roundtrip.length,4);assert.match(roundtrip[3],/^\[LA_BRIDGE_FEEDBACK\] command=STATUS /);
  assert.equal(s.schedules[0].nextWakeAt,null);
  await chat.evaluate(()=>{
    const body=document.querySelector("[data-response-body] > div");
    body.textContent="ordinary answer";
  });
  await waitLab(x=>x?.identity==="fresh"&&x.status==="no_command");
  await chat.evaluate(()=>{document.querySelector("[data-response-body] > div").textContent="[LAB:STATUS]";});
  await waitLab(x=>x?.identity==="fresh"&&x.status==="already_seen");
  assert.equal((await chat.evaluate(()=>sent)).length,4);
  for(const [i,name] of ["DEBUG","HELP","CHATS","SETTINGS","CAPABILITIES","DOM","WORKER","CONSOLE","INSPECT","NETWORK","STORAGE","TRACE"].entries()){
    const previous=(await state()).lastTest.attemptId;
    await chat.evaluate(name=>{
      const body=document.querySelector("[data-response-body]");
      body.setAttribute("data-response-body","command-"+name);
      body.firstElementChild.innerHTML='<p>Test <code>example</code></p><table><tr><td>info</td></tr></table><p>[ LAB : '+name+' ] .</p>';
    },name);
    await wait(s=>s.lastTest?.attemptId!==previous&&s.lastTest?.status==="clicked");
    const messages=await chat.evaluate(()=>sent);
    assert.equal(messages.length,5+i);
    assert.ok(messages.at(-1).startsWith("[LA_BRIDGE_FEEDBACK] command="+name+" "));
    assert.equal(JSON.parse(messages.at(-1).slice(messages.at(-1).indexOf("{"))).command,name);
  }
  console.log("LAB_LISTENER_PASS: all thirteen commands, real observer, final command paragraph after prose/code, delayed text, no manual tick, no replay");
  console.log("MVP_EXTENSION_PASS: loaded MV3, isolated popup, manual Test, overwrite, Run now, attachment block, master, LAB; no real site.");
 } finally {await context.close();fs.rmSync(dir,{recursive:true,force:true});}
})().catch(e=>{console.error(e);process.exitCode=1;});
