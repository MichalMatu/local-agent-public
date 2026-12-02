/* Pure presentation helpers; no Chrome, storage, timers or DOM. */
(function(root){
"use strict";
const labels={clicked:"Send clicked",delivery_unknown:"Delivery unconfirmed",busy:"Waiting for response",not_ready:"Not ready",scheduled:"Scheduled",stopped:"Stopped",sending:"Sending",master_paused:"Master paused",chat_loading:"Loading chat",chat_not_open:"Chat closed",chat_ambiguous:"Multiple matching tabs",attachment:"Attachment present",route_changed:"Target changed",text_mismatch:"Draft changed",editor_not_found:"Editor unavailable",send_not_ready:"Send unavailable",invalid_configuration:"Invalid settings"};
function countdown(deadline,now=Date.now()){
 if(!Number.isFinite(deadline))return "—";
 const seconds=Math.max(0,Math.ceil((deadline-now)/1000));
 return Math.floor(seconds/60)+"m "+String(seconds%60).padStart(2,"0")+"s";
}
const api={labels,countdown};
if(typeof module!=="undefined"&&module.exports)module.exports=api;else root.ChatBridgePresentation=api;
})(globalThis);
