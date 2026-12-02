/* Wake the existing diagnostic listener on meaningful changes in a visible chat.
 * No Send, storage or command execution in this observer. */
(()=>{
"use strict";
if(globalThis.LocalAgentLabWatchInstalled)return;
globalThis.LocalAgentLabWatchInstalled=true;
let timer=null,previous=null;
function check(){
 timer=null;
 if(document.visibilityState!=="visible"){previous=null;return;}
 const d=globalThis.LocalAgentDiagnosticDom.inspectChatDom(document,{readLatest:true});
 if(!d.ok)return;
 const last=d.latest;
 const signature=JSON.stringify([d.url,last?.role,last?.identity,d.generating,!!last?.quoted,d.generating?"":last?.commandText,d.composer.empty]);
 if(signature===previous)return;
 previous=signature;
 chrome.runtime.sendMessage({type:"bridge:lab-dom-changed"}).catch(()=>undefined);
}
function changed(){if(timer===null)timer=setTimeout(check,150);}
new MutationObserver(changed).observe(document.documentElement,{subtree:true,childList:true,characterData:true,attributes:true,attributeFilter:["aria-label","data-response-body","data-message-id","data-conversation-role"]});
document.addEventListener("visibilitychange",changed);
document.addEventListener("input",changed,true);
changed();
})();
