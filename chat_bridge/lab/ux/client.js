/* UI transport only. The worker owns every action and its validation. */
(function(root){
  "use strict";
  function createClient(send){
    const call=(action,payload={})=>send({type:"bridge:ui-v1-"+action,...payload});
    return Object.freeze({snapshot:()=>call("snapshot"),add:target=>call("add",{target}),
      change:(conversationUrl,action,settings)=>call("change",{conversationUrl,action,settings}),
      open:conversationUrl=>call("open",{conversationUrl}),
      test:(conversationUrl,text)=>call("test",{conversationUrl,text}),run:conversationUrl=>call("run",{conversationUrl}),
      master:enabled=>call("master",{enabled}),defaults:settings=>call("defaults",{settings}),
      diagnostic:(command,conversationUrl=null)=>call("diagnostic",{command,conversationUrl}),
      feedback:(command,conversationUrl)=>call("diagnostic-feedback",{command,conversationUrl}),
      agent:(action,payload={})=>call("agent",{action,...payload})});
  }
  if(typeof module!=="undefined"&&module.exports)module.exports={createClient};
  else root.ChatBridgeClient=createClient;
})(globalThis);
