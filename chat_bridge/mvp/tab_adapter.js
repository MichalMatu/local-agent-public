/* Exact tab routing, no editor manipulation. */
async function mvpMatchingTabs(url) {
  return (await chrome.tabs.query({})).filter(t => normalizeConversationUrl(t.url) === url || normalizeConversationUrl(t.pendingUrl) === url);
}
async function mvpDeliver(req) {
  const { conversationUrl: url, text, kind, attemptId, revision, reopen, stillCurrent } = req;
  if (!(await stillCurrent())) return { status: "route_changed", clicked: false };
  const tabs = await mvpMatchingTabs(url);
  if (tabs.length > 1) return { status: "chat_ambiguous", clicked: false };
  if (!tabs.length) {
    if (kind === "scheduled" && reopen && await stillCurrent()) {
      await chrome.tabs.create({ url, active: false });
      return { status: "chat_loading", clicked: false };
    }
    return { status: "chat_not_open", clicked: false };
  }
  const tab = tabs[0];
  if (tab.pendingUrl || tab.status === "loading") return { status: "chat_loading", clicked: false };
  if (!Number.isInteger(tab.id)) return { status: "chat_not_open", clicked: false };
  const [target] = await chrome.scripting.executeScript({ target: { tabId: tab.id, frameIds: [0] },
    files: ["mvp/send_bundle.js", "mvp/content.js"] });
  if (!target?.documentId || !(await stillCurrent())) return { status: "route_changed", clicked: false };
  return chrome.tabs.sendMessage(tab.id, { type: "bridge:mvp-deliver", conversationUrl: url,
    text, kind, attemptId, revision }, { documentId: target.documentId });
}
