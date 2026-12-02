"use strict";
const assert=require("node:assert/strict"),fs=require("node:fs"),path=require("node:path");
const {chromium}=require(process.env.LOCAL_AGENT_PLAYWRIGHT_MODULE||"playwright");
const source=fs.readFileSync(path.join(__dirname,"dom_reader.js"),"utf8");
(async()=>{
 const browser=await chromium.launch({headless:true});
 try{
 const page=await browser.newPage();
 await page.route("**/*",r=>r.fulfill({contentType:"text/html",body:"<!doctype html><title>Diagnostic fixture</title>"}));
 await page.goto("https://chatgpt.com/c/fixture");
 await page.setContent('<article data-turn-key="u1"><div data-message-author-role="user" data-message-id="user-1"><div data-user-message-bubble>private user text</div></div></article><article data-turn-key="a1"><div data-message-author-role="assistant">private assistant text</div></article><form><div class="ProseMirror" contenteditable="true">draft</div><button type="submit" aria-label="Send">Send</button></form><div role="alert" hidden>hidden alert</div><div role="alert">visible alert</div>');
 await page.addScriptTag({content:source});
 const observe=options=>page.evaluate(options=>LocalAgentDiagnosticDom.inspectChatDom(document,options),options);
 const before=await page.locator("body").innerHTML();
 let s=await observe({});
 assert.equal(s.ok,true);assert.equal(s.url,"https://chatgpt.com/c/fixture");
 assert.equal(s.turnCount,2);assert.equal(s.latest.identity,"a1");assert.equal(s.latest.role,"assistant");
 assert.equal(s.latestUser.identity,"user-1");assert.equal(s.generating,false);
 assert.deepEqual(s.composer,{present:true,length:5});assert.deepEqual(s.send,{present:true,disabled:false});
 assert.equal(s.visibleAlerts,1);
 assert.doesNotMatch(JSON.stringify(s),/private user text|private assistant text|visible alert|draft/);
 assert.equal(await page.locator("body").innerHTML(),before);
 s=await observe({readLatest:true});assert.equal(s.latest.text,"private assistant text");assert.equal(Object.hasOwn(s.latestUser,"text"),false);
 assert.equal((await observe({expectedUrl:"https://chatgpt.com/c/other"})).reason,"wrong_conversation");
 await page.evaluate(()=>{const b=document.querySelector("form button");b.setAttribute("aria-label","Stop");b.type="button";});
 s=await observe({});assert.equal(s.generating,true);assert.equal(s.latest.streaming,true);assert.equal(s.send.present,false);
 await page.setContent('<div data-turn-key="a2"><div data-conversation-role="assistant">old selector</div></div><div data-turn-key="u2"><div data-user-message-bubble>legacy user</div></div><form><div class="ProseMirror" contenteditable="true"></div><button type="submit" aria-label="Send" disabled>Send</button></form>');
 s=await observe({});assert.equal(s.latest.role,"user");assert.equal(s.latestAssistant.identity,"a2");assert.equal(s.latestUser.identity,"u2");assert.equal(s.composer.length,0);assert.equal(s.send.disabled,true);
 // Native observed structure: role headers and adjacent response body,
 // with user and assistant inside the same outer turn.
 await page.setContent('<article data-turn-key="shared"><div data-chatgpt-search-unit-key="pair:1:user"><h4 data-conversation-role="user">You said:</h4><div data-user-message-bubble>request</div></div><div data-chatgpt-search-unit-key="pair:2:assistant"><h4 data-conversation-role="assistant">ChatGPT said:</h4><div data-response-body="actual-assistant-id"><div data-markdown-text-style="assistant-message"><div data-dil-response><p>[LAB:STATUS]</p></div></div></div></div></article><form><div class="ProseMirror" contenteditable="true"></div></form>');
 const modernBefore=await page.locator("body").innerHTML();
 s=await observe({readLatest:true});
 assert.equal(s.turnCount,2);assert.equal(s.latest.role,"assistant");assert.equal(s.latest.identity,"actual-assistant-id");assert.equal(s.latest.text,"[LAB:STATUS]");assert.equal(s.latest.quoted,false);
 assert.equal(s.latestUser.identity,"pair:1:user");assert.equal((await observe({})).latest.text,undefined);
 assert.equal(await page.locator("body").innerHTML(),modernBefore);
 for(const command of ["STATUS","DEBUG","HELP","CHATS","SETTINGS","CAPABILITIES","DOM"]){
  await page.locator("[data-markdown-text-style]").evaluate((n,command)=>{n.innerHTML='<p>Test <code>example</code></p><table><tr><td>info</td></tr></table><p>[LAB:'+command+']</p>';},command);
  s=await observe({readLatest:true});assert.equal(s.latest.commandText,"[LAB:"+command+"]");assert.equal(s.latest.quoted,false);
 }
 await page.locator("[data-markdown-text-style]").evaluate(n=>{n.innerHTML='<p>Example</p><blockquote><p>[LAB:HELP]</p></blockquote>';});
 s=await observe({readLatest:true});assert.equal(s.latest.quoted,true);
 await page.locator("[data-markdown-text-style]").evaluate(n=>{n.innerHTML='<p>Example [LAB:HELP]</p>';});
 s=await observe({readLatest:true});assert.equal(s.latest.commandText,"Example [LAB:HELP]");
 await page.locator("[data-markdown-text-style]").evaluate(n=>{n.innerHTML='<div data-client-defined-widget="code_block">[LAB:STATUS]</div>';});
 s=await observe({readLatest:true});assert.equal(s.latest.quoted,true);
 await page.locator("[data-response-body]").evaluate(n=>n.remove());
 s=await observe({readLatest:true});assert.equal(s.latest.role,"assistant");assert.equal(s.latest.identity,null);assert.equal(s.latest.text,"");
 await page.setContent("<p>Loading</p>");s=await observe({});assert.equal(s.latest,null);assert.equal(s.composer.present,false);
 await page.goto("https://chatgpt.com/");await page.addScriptTag({content:source});assert.equal((await observe({})).ok,false);
 console.log("DOM_READER_PASS: exact route, historical and native header/body roles, deduplication, busy, disabled/missing editor, alert visibility, opt-in text, no DOM mutation");
 }finally{await browser.close();}
})().catch(e=>{console.error(e);process.exitCode=1;});
