/* Standalone passive diagnostic reader. No storage, observers, timers or writes. */
(function(root){
"use strict";
function inspectChatDom(doc=document, options={}){
  const href=doc.location?.href||"";
  let url="";
  try {
    const u=new URL(href);
    if(u.protocol==="https:"&&["chatgpt.com","chat.openai.com"].includes(u.hostname)&&/^\/c\/[A-Za-z0-9_-]{1,200}\/?$/.test(u.pathname))
      url="https://chatgpt.com"+u.pathname.replace(/\/$/,"");
  }catch(_){}
  if(!url || (options.expectedUrl && options.expectedUrl!==url))
    return {ok:false,reason:"wrong_conversation",url};
  const editor=doc.querySelector('.ProseMirror[contenteditable="true"]');
  const send=editor?.closest("form")?.querySelector('button[type="submit"][aria-label="Send"]');
  const generating=!!doc.querySelector('form button[aria-label="Stop"]');
  // Current ChatGPT exposes role labels as H4 headings. The assistant
  // message is the adjacent response body, not the accessible heading.
  // A turn container may contain BOTH roles, so do not deduplicate them.
  const headers=[...doc.querySelectorAll('h4[data-conversation-role="user"],h4[data-conversation-role="assistant"]')];
  const items=[];
  if(headers.length){
    for(const header of headers){
      const role=header.getAttribute("data-conversation-role");
      const sibling=header.nextElementSibling;
      const node=role==="assistant"?(sibling?.matches("[data-response-body]")?sibling:null):
        (sibling?.matches("[data-user-message-bubble]")?sibling:sibling?.querySelector("[data-user-message-bubble]")||null);
      const identity=role==="assistant"?(node?.getAttribute("data-response-body")||null):
        (node?.getAttribute("data-message-id")||header.parentElement?.getAttribute("data-chatgpt-search-unit-key")||null);
      const body=role==="assistant"?(node?.querySelector('[data-markdown-text-style="assistant-message"]')||node):node;
      items.push({node:body,role,identity});
    }
  }else{
    // Historical layouts use role attributes on message bodies.
    const selectors='[data-message-author-role="assistant"],[data-conversation-role="assistant"],[data-message-author-role="user"],[data-user-message-bubble]';
    const turns=new Map();
    for(const node of doc.querySelectorAll(selectors)){
      const role=node.getAttribute("data-message-author-role")||node.getAttribute("data-conversation-role")||(node.hasAttribute("data-user-message-bubble")?"user":"");
      if(!["user","assistant"].includes(role))continue;
      const turn=node.closest("[data-turn-key]")||node;
      if(!turns.has(turn))turns.set(turn,new Set());
      if(turns.get(turn).has(role))continue;
      turns.get(turn).add(role);
      const identity=node.getAttribute("data-message-id")||turn.getAttribute("data-turn-key")||node.id||null;
      items.push({node,role,identity});
    }
  }
  function summary(item,includeText=false){
    if(!item)return null;
    const {node,role,identity}=item;
    const result={role,identity,streaming:role==="assistant"&&generating&&item===items.at(-1)};
    if(includeText){
      result.text=node?.innerText??node?.textContent??"";
      const quoteSelector="blockquote,pre,code,[data-code-block],[data-client-defined-widget=code_block]";
      // A command may be its own final paragraph after explanatory prose.
      // Only the command block, not earlier paragraphs, determines quoting.
      const block=[...(node?.querySelectorAll("p,blockquote,pre,[data-code-block],[data-client-defined-widget=code_block]")||[])].findLast(b=>b.innerText?.trim());
      const blockText=block?.innerText?.trim();
      const candidate=blockText&&result.text.trimEnd().endsWith(blockText)?block:node;
      result.commandText=(candidate?.innerText??candidate?.textContent??"").trim();
      result.quoted=!!(candidate?.closest(quoteSelector)||candidate?.querySelector(quoteSelector));
    }
    return result;
  }
  const last=items.at(-1);
  const lastAssistant=items.findLast(x=>x.role==="assistant");
  const lastUser=items.findLast(x=>x.role==="user");
  const visibleAlerts=[...doc.querySelectorAll('[role="alert"]')].filter(node=>!node.hidden&&!node.closest("[hidden]")&&node.getClientRects().length>0);
  return {ok:true,url,generating,composer:{present:!!editor,length:editor?(editor.innerText??"").length:null,...(options.readLatest===true?{empty:!!editor&&!(editor.innerText??"").trim()}: {})},
    send:{present:!!send,disabled:send?!!send.disabled:null},
    visibleAlerts:visibleAlerts.length,turnCount:items.length,
    latest:summary(last,options.readLatest===true),
    latestAssistant:summary(lastAssistant),latestUser:summary(lastUser)};
}
if(typeof module!=="undefined"&&module.exports)module.exports={inspectChatDom};
else root.LocalAgentDiagnosticDom=Object.freeze({inspectChatDom});
})(globalThis);
