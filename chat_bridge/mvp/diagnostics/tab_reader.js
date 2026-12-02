/* Shared selected-tab reader for manual reports and automatic active-chat diagnostics. */
async function mvpInspectDom(url,readLatest=false){
 const fail=reason=>({ok:false,url,reason});
 const tabs=await mvpMatchingTabs(url);
 if(tabs.length!==1)return fail(tabs.length?"chat_ambiguous":"chat_not_open");
 const tab=tabs[0];
 if(!Number.isInteger(tab.id)||tab.pendingUrl||tab.status==="loading")return fail("chat_loading");
 const [loaded]=await chrome.scripting.executeScript({target:{tabId:tab.id,frameIds:[0]},files:readLatest===true?["mvp/diagnostics/dom_reader.js","mvp/diagnostics/dom_watch.js"]:["mvp/diagnostics/dom_reader.js"]});
 if(!loaded?.documentId)return fail("target_unavailable");
 const [observed]=await chrome.scripting.executeScript({target:{tabId:tab.id,documentIds:[loaded.documentId]},args:[url,readLatest===true],
  func:(expectedUrl,readLatest)=>globalThis.LocalAgentDiagnosticDom.inspectChatDom(document,{expectedUrl,readLatest})});
 if(observed?.result?.url!==url)return fail("route_changed");
 return observed.result;
}
