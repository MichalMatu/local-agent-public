/* Worker API. The popup cannot write storage, send to tabs or manage alarms. */
const AUTO_WAKE_ALARM = "local-agent-optional-auto-wake";
const mvpRegistry = globalThis.LocalAgentAutoWakeRegistryV2.create(chrome.storage.local, normalizeConversationUrl);
const mvpScheduler = globalThis.LocalAgentMultiChatScheduler.createScheduler({
  registry: mvpRegistry, canonical: normalizeConversationUrl, id: () => crypto.randomUUID(), defaultMaster: false,
  alarm: { arm: when => chrome.alarms.create(AUTO_WAKE_ALARM, { when }), clear: () => chrome.alarms.clear(AUTO_WAKE_ALARM) },
  deliver: req => bridgeChatDelivery(req.conversationUrl, () => mvpDeliver(req))
});
const mvpRuntimeProbe = globalThis.LocalAgentRuntimeProbe.createRuntimeProbe({
  matchingTabs: mvpMatchingTabs, execute: options => chrome.scripting.executeScript(options),
  alarms: () => chrome.alarms.getAll(), inspect: mvpInspectDom
});
const mvpDiagnosticQuery = globalThis.LocalAgentDiagnosticService.createDiagnosticService({
  snapshot: async () => ({...await mvpScheduler.snapshot(),labListener:mvpDiagnosticListener.status()}), alarms: () => chrome.alarms.getAll(),
  inspect: mvpInspectDom, runtimeProbe: mvpRuntimeProbe, canonical: normalizeConversationUrl,
  version: () => chrome.runtime.getManifest().version
});
const mvpDiagnosticFeedback = globalThis.LocalAgentDiagnosticFeedback.createFeedbackService({
  query: mvpDiagnosticQuery, manual: (url,text,kind) => mvpScheduler.manual(url,text,kind)
});
const mvpDiagnosticListener = globalThis.LocalAgentDiagnosticListener.createListener({
  active: mvpActiveChat,
  read: async url => {const key="bridgeLabSeenV2:"+url;return (await chrome.storage.session.get(key))[key];},
  write: (url,state) => chrome.storage.session.set({["bridgeLabSeenV2:"+url]:state}),
  inspect: url => mvpInspectDom(url,true), feedback: mvpDiagnosticFeedback
});
function autoWakeInitialize() { return mvpScheduler.initialize(); }
function autoWakeOnAlarm() { return mvpScheduler.onAlarm(); }
async function mvpActiveChat() {
  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  const conversationUrl = normalizeConversationUrl(tab?.url);
  return conversationUrl && !tab.pendingUrl && tab.status !== "loading" ? { conversationUrl, tabId: tab.id, title: String(tab.title || "").slice(0,160) } : null;
}
async function mvpAgentStatus() {
  const pairing = await githubFirstLocalPairReconcile();
  const { paired, reachable, pairingOnly } = await githubFirstLocalProbe();
  const stored = await chrome.storage.local.get(null);
  const items = Object.entries(stored).filter(([key]) => key.startsWith(GITHUB_FIRST_LOCAL_RECORD_PREFIX) || key.startsWith("githubFirstLocalParentWakeV1:"));
  const unknown = items.filter(([,v]) => (typeof v === "string" ? v : v?.phase) === "submission_unknown").length;
  return { ok: true, paired, reachable, pairingOnly, pairing, sendReleased: GITHUB_FIRST_LOCAL_SEND_RELEASED,
    extensionVersion: chrome.runtime.getManifest().version, transactions: items.length, unknown,
    status: !paired ? "Not connected" : pairingOnly ? "Pairing only" : reachable ? "Connected" : "Runner offline",
    diagnostics: items.length + " transport events · " + unknown + " unresolved" };
}
async function mvpCommand(message) {
  const action = message.type.slice("bridge:ui-v1-".length);
  const url = message.conversationUrl;
  const validUrl = typeof url === "string" && normalizeConversationUrl(url) === url && !!url;
  if (action === "snapshot") {
    const [state, activeChat, agent] = await Promise.all([mvpScheduler.snapshot(), mvpActiveChat(), mvpAgentStatus().catch(() => ({ status: "Unavailable" }))]);
    return { ok: true, ...state, activeChat, agent, version: chrome.runtime.getManifest().version };
  }
  if (action === "diagnostic") return mvpDiagnosticQuery(message.command, message.conversationUrl ?? null);
  if (action === "diagnostic-feedback") return mvpDiagnosticFeedback(message.command, message.conversationUrl);
  if (action === "master") return { ok: true, masterEnabled: await mvpScheduler.setMaster(message.enabled) };
  if (action === "defaults") return { ok: true, defaults: await mvpScheduler.setDefaults(message.settings) };
  if (action === "add") {
    const target = await mvpActiveChat();
    if (!target || target.tabId !== message.target?.tabId || target.conversationUrl !== message.target?.conversationUrl) throw Error("start_target_changed");
    if ((await mvpMatchingTabs(target.conversationUrl)).length !== 1) throw Error("chat_ambiguous");
    const { defaults } = await mvpScheduler.snapshot();
    return { ok: true, schedule: await mvpScheduler.add({ conversationUrl: target.conversationUrl, conversationTitle: target.title, ...defaults }) };
  }
  if (action === "agent") {
    if (message.action === "connect") return githubFirstLocalPairStart();
    if (message.action === "select-parent") return githubFirstLocalSelectParent();
    if (message.action === "pair") return githubFirstLocalSaveKey(message.key);
    throw Error("invalid_agent_action");
  }
  if (!validUrl) throw Error("invalid_target");
  if (action === "change") return { ok: true, schedule: await mvpScheduler.change(url, message.action, message.settings) };
  if (action === "open") {
    const tabs = await mvpMatchingTabs(url);
    if (tabs.length > 1) throw Error("chat_ambiguous");
    if (tabs.length) { await chrome.tabs.update(tabs[0].id, { active: true }); await chrome.windows.update(tabs[0].windowId, { focused: true }); }
    else await chrome.tabs.create({ url });
    return { ok: true };
  }
  if (action === "test" || action === "run") {
    const operation = await mvpScheduler.manual(url, message.text, action);
    operation.completion.catch(() => undefined);
    return { ok: true, status: "sending", attemptId: operation.request.attemptId };
  }
  throw Error("invalid_action");
}
