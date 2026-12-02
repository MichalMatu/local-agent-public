/* Thin MV3 entrypoint: transport and Auto Wake alarms, popup RPC, and active LAB observation. */
const GITHUB_FIRST_BRIDGE_ALARM = "local-agent-github-first-transport";

async function initializeGithubFirstLocalBridge() {
  if(!await chrome.alarms.get(GITHUB_FIRST_BRIDGE_ALARM))await chrome.alarms.create(GITHUB_FIRST_BRIDGE_ALARM, { periodInMinutes: 1 });
  await githubFirstLocalPairReconcile().catch(() => undefined);
  await autoWakeInitialize();
  return pollGithubFirstLocalBridge();
}

function scanActiveLab(){mvpDiagnosticListener.tick().catch(() => undefined);}
chrome.runtime.onInstalled.addListener(() => {
  initializeGithubFirstLocalBridge().catch(() => undefined);
  scanActiveLab();
});
chrome.runtime.onStartup.addListener(() => {
  initializeGithubFirstLocalBridge().catch(() => undefined);
  scanActiveLab();
});
chrome.tabs.onActivated.addListener(scanActiveLab);
chrome.tabs.onUpdated.addListener((_id,change,tab)=>{
  if(tab.active&&(change.url||change.status==="complete"))scanActiveLab();
});
chrome.alarms.onAlarm.addListener((alarm) => {
  if (alarm.name === AUTO_WAKE_ALARM) {
    autoWakeOnAlarm().catch(() => undefined);
    return;
  }
  if (alarm.name !== GITHUB_FIRST_BRIDGE_ALARM) return;
  scanActiveLab();
  githubFirstLocalPairReconcile().catch(() => undefined);
  pollGithubFirstLocalBridge().catch(() => undefined);
});

chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
  // The injected observer is only a wake signal; it supplies no command or text.
  if(message?.type==="bridge:lab-dom-changed"&&sender?.id===chrome.runtime.id&&sender.frameId===0&&sender.tab?.id!=null){
    mvpActiveChat().then(async target=>{
      if(target?.tabId!==sender.tab.id||target.conversationUrl!==normalizeConversationUrl(sender.url))return {ok:false};
      await mvpDiagnosticListener.tick();return {ok:true};
    }).then(sendResponse).catch(()=>sendResponse({ok:false}));
    return true;
  }
  if (sender?.id !== chrome.runtime.id ||
      sender?.url !== chrome.runtime.getURL(chrome.runtime.getManifest().action.default_popup) ||
      !message || typeof message !== "object") {
    sendResponse({ ok: false, reason: "operator_ui_required" });
    return false;
  }
  if (typeof message.type === "string" && message.type.startsWith("bridge:ui-v1-")) {
    mvpCommand(message).then(sendResponse).catch(error => sendResponse({ ok: false, reason: error.message || "controller_unavailable" }));
    return true;
  }
  if (message.type === "bridge:github-first-local-status") {
    mvpAgentStatus().then(sendResponse).catch(() => sendResponse({ ok: false }));
    return true;
  }
  if (message.type === "bridge:github-first-local-select-parent") {
    githubFirstLocalSelectParent().then(sendResponse)
      .catch(() => sendResponse({ ok: false, reason: "local_parent_unavailable" }));
    return true;
  }
  if (message.type === "bridge:github-first-local-pair-start") {
    githubFirstLocalPairStart().then(sendResponse)
      .catch(() => sendResponse({ ok: false, reason: "local_agent_pairing_offline" }));
    return true;
  }
  if (message.type === "bridge:github-first-local-pair-finish") {
    githubFirstLocalPairFinish(message.ticket).then(sendResponse)
      .catch(() => sendResponse({ ok: false, reason: "pairing_failed" }));
    return true;
  }
  if (message.type === "bridge:github-first-local-pair") {
    githubFirstLocalSaveKey(message.key).then(sendResponse)
      .catch(() => sendResponse({ ok: false, reason: "local_pairing_failed" }));
    return true;
  }
  return false;
});

initializeGithubFirstLocalBridge().catch(() => undefined);
scanActiveLab();
