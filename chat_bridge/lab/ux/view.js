/* Presentation only. No alarm, storage, editor or delivery implementation. */
(() => {
  "use strict";
  const $=s=>document.querySelector(s), api=ChatBridgeClient(msg=>chrome.runtime.sendMessage(msg));
  const cards=new Map(), nav=[...document.querySelectorAll("nav button")];
  let snapshot=null,pending=false,sequence=0,activeView="chats",labMode="status",defaultsDirty=false;
  const title=s=>s.conversationTitle||s.title||"Chat "+s.conversationUrl.split("/").pop().slice(-8);
  const date=t=>Number.isFinite(t)?new Date(t).toLocaleString():"—";
  const {labels:stateLabels,countdown}=ChatBridgePresentation;
  let labSequence=0,labAttempt=null;
  const TEST_PROMPT="LAB TEST - odpowiedz OK";
  function show(view){
    activeView=view;
    for(const b of nav){const yes=b.dataset.view===view; b.toggleAttribute("aria-current",yes);if(yes)b.setAttribute("aria-current","page");$("#"+b.dataset.view).hidden=!yes;}
  }
  nav.forEach(b=>b.addEventListener("click",()=>{show(b.dataset.view);if(b.dataset.view==="lab")queryLab();}));
  function message(t){$("#feedback").textContent=t||"";}
  async function action(fn,success){
    if(pending)return;
    pending=true;sequence++;message("");
    try{const reply=await fn();if(!reply?.ok)throw Error(reply?.reason||"Action unavailable");if(success)success(reply);return reply;}
    catch(e){message(e.message||"Action unavailable");}
    finally{pending=false;await refresh();}
  }
  function createCard(url){
    const node=$("#cardTemplate").content.firstElementChild.cloneNode(true);
    const field=name=>node.querySelector('[data-field="'+name+'"]');
    const btn=name=>node.querySelector('[data-action="'+name+'"]');
    const form=node.querySelector("form");
    const c={node,field,btn,form,dirty:false,schedule:null};
    form.addEventListener("input",()=>{c.dirty=true;});
    form.addEventListener("submit",e=>{e.preventDefault();if(!form.reportValidity())return;
      const settings={intervalMinutes:Number(form.elements.intervalMinutes.value),prompt:form.elements.prompt.value,reopen:form.elements.reopen.checked};
      action(()=>api.change(url,"update",settings),()=>{c.dirty=false;message("Settings saved");});
    });
    btn("toggle").addEventListener("click",()=>action(()=>api.change(url,c.schedule.enabled?"stop":"start")));
    btn("open").addEventListener("click",()=>action(()=>api.open(url)));
    btn("run").addEventListener("click",()=>action(()=>api.run(url),()=>message("Run now requested")));
    btn("remove").addEventListener("click",()=>action(()=>api.change(url,"remove")));
    btn("test").addEventListener("click",()=>{if(btn("test").disabled||pending)return;btn("test").disabled=true;field("manual-result").hidden=false;field("manual-result").textContent="Test: requesting…";action(()=>api.test(url,TEST_PROMPT));});
    return c;
  }
  function render(){
    const schedules=snapshot.schedules||[],current=snapshot.activeChat;
    $("#chatCount").textContent=schedules.length;
    $("#master").checked=snapshot.masterEnabled===true;$("#master").disabled=pending;
    $("#masterLabel").textContent=snapshot.masterEnabled===true?"Master ON":"Master OFF";
    if(!defaultsDirty&&snapshot.defaults){$("#defaultInterval").value=snapshot.defaults.intervalMinutes;$("#defaultPrompt").value=snapshot.defaults.prompt;}
    $("#add").disabled=pending||!current?.conversationUrl||schedules.some(s=>s.conversationUrl===current.conversationUrl);
    $("#empty").hidden=schedules.length>0;
    const urls=new Set(schedules.map(s=>s.conversationUrl));
    for(const [url,c] of cards)if(!urls.has(url)){c.node.remove();cards.delete(url);}
    for(const s of schedules){
      let c=cards.get(s.conversationUrl);if(!c){c=createCard(s.conversationUrl);cards.set(s.conversationUrl,c);$("#chatList").append(c.node);}
      c.schedule=s;c.field("title").textContent=title(s);c.field("detail").textContent="Every "+s.intervalMinutes+" min";
      c.field("state").textContent=s.inFlight?"Sending":s.enabled?(snapshot.masterEnabled===false?"Paused by Master":"Active"):"Stopped";
      c.field("state").classList.toggle("running",!!s.enabled&&snapshot.masterEnabled!==false);
      c.field("next").textContent=nextText(s);c.field("next").hidden=!c.field("next").textContent;
      c.btn("toggle").textContent=s.enabled?"Stop":"Start";
      c.btn("toggle").disabled=pending||!!s.inFlight&&!s.enabled;
      c.btn("run").disabled=!!s.inFlight||!!snapshot.testInFlight;
      c.btn("test").disabled=pending||!!s.inFlight||!!snapshot.testInFlight;
      const manual=snapshot.lastTest?.conversationUrl===s.conversationUrl?snapshot.lastTest:null;
      c.field("manual-result").hidden=!manual;
      c.field("manual-result").textContent=manual?(manual.kind==="run"?"Run now: ":"Test: ")+(stateLabels[manual.status]||manual.status):"";
      c.btn("remove").disabled=!!s.inFlight;
      if(!c.dirty){c.form.elements.intervalMinutes.value=s.intervalMinutes;c.form.elements.prompt.value=s.prompt;c.form.elements.reopen.checked=!!s.reopen;}
    }
    const agent=snapshot.agent||{};
    $("#connection").textContent=agent.reachable&&agent.paired?"Connected":"Not connected";
    $("#connection").classList.toggle("online",!!agent.reachable&&!!agent.paired);
    $("#agentStatus").textContent=agent.status||$("#connection").textContent;
    $("#connect").hidden=!!agent.paired;
    $("#useParent").disabled=!agent.paired||!agent.reachable||!!agent.pairingOnly;
    $("#diagnostics").textContent=agent.diagnostics||"No diagnostics available.";
    $("#version").textContent=snapshot.version||"UX candidate";
    if(agent.pairing?.status==="pending")$("#pairingCode").textContent="Confirm code "+agent.pairing.code+" on the Mac.";
    else if(agent.paired)$("#pairingCode").textContent="";
    updateLabSend();
    if(labAttempt&&snapshot.lastTest?.attemptId===labAttempt){message("Report: "+(stateLabels[snapshot.lastTest.status]||snapshot.lastTest.status));if(snapshot.lastTest.status!=="sending")labAttempt=null;}
  }
  function nextText(s){if(s.enabled&&snapshot?.masterEnabled===false&&!s.inFlight&&s.lastStatus==="master_paused")return "";return (s.enabled&&Number.isFinite(s.nextWakeAt)?"Next in "+countdown(s.nextWakeAt)+" · ":"")+(stateLabels[s.lastStatus]||s.lastStatus||"");}
  const labTarget=()=>snapshot?.activeChat?.conversationUrl||null;
  function updateLabSend(){ $("#labSend").disabled=!labTarget()||pending||!!snapshot?.testInFlight; }
  async function queryLab(){
    const version=++labSequence, target=labTarget();
    $("#labOutput").textContent="Loading…";
    try{
      const report=await api.diagnostic(labMode.toUpperCase(),target);
      if(version!==labSequence)return;
      $("#labOutput").textContent=JSON.stringify(report,null,2);
    }catch(e){if(version===labSequence)$("#labOutput").textContent="Diagnostic unavailable";}
  }
  async function refresh(){
    if(pending)return;
    const version=++sequence;
    try{const s=await api.snapshot();if(version!==sequence)return;if(!s?.ok)throw Error("Controller unavailable");const oldTarget=labTarget();snapshot=s;render();if(activeView==="lab"&&oldTarget!==labTarget())queryLab();}
    catch(e){if(version===sequence){$("#connection").textContent="Unavailable";message("Controller not connected");}}
  }
  $("#add").addEventListener("click",()=>{const c=snapshot?.activeChat;if(c?.conversationUrl)action(()=>api.add({conversationUrl:c.conversationUrl,tabId:c.tabId}));});
  $("#connect").addEventListener("click",()=>action(()=>api.agent("connect"),r=>{$("#pairingCode").textContent=r.code?"Confirm code "+r.code+" on the Mac.":"Pairing requested";}));
  $("#useParent").addEventListener("click",()=>action(()=>api.agent("select-parent"),()=>message("Parent selected")));
  $("#pair").addEventListener("click",()=>{const field=$("#pairingKey"),key=field.value;field.value="";action(()=>api.agent("pair",{key}),()=>message("Pairing key saved"));});
  $("#master").addEventListener("change",()=>action(()=>api.master($("#master").checked)));
  $("#defaultsForm").addEventListener("input",()=>{defaultsDirty=true;});
  $("#defaultsForm").addEventListener("submit",e=>{e.preventDefault();if(!e.currentTarget.reportValidity())return;action(()=>api.defaults({intervalMinutes:Number($("#defaultInterval").value),prompt:$("#defaultPrompt").value}),()=>{defaultsDirty=false;message("Defaults saved");});});
  $("#labRefresh").addEventListener("click",queryLab);
  $("#labSend").addEventListener("click",()=>{const target=labTarget();if(!target||pending)return;$("#labSend").disabled=true;action(()=>api.feedback(labMode.toUpperCase(),target),r=>{labAttempt=r.attemptId;message("Report requested");});});
  document.querySelectorAll("[data-lab]").forEach(b=>b.addEventListener("click",()=>{labMode=b.dataset.lab;document.querySelectorAll("[data-lab]").forEach(x=>x.setAttribute("aria-pressed",String(x===b)));queryLab();}));
  refresh();setInterval(refresh,5000);
  setInterval(()=>{for(const c of cards.values()){c.field("next").textContent=nextText(c.schedule);c.field("next").hidden=!c.field("next").textContent;}},1000);
})();
