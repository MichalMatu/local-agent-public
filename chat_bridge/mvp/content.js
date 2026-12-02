/* Chrome content boundary: route, slot ownership and attachment checks.
 * Actual DOM insertion and click are owned only by the frozen Send V1 bundle. */
(() => {
  "use strict";
  if (globalThis.__bridgeMvpContentV1) return;
  globalThis.__bridgeMvpContentV1 = true;
  const KEY = "localAgentAutoWakeRegistryV2";
  const attempts = new Set();
  let running = false;
  function route() {
    try {
      const u = new URL(location.href);
      if (u.protocol !== "https:" || !["chatgpt.com","chat.openai.com"].includes(u.hostname)) return "";
      return /^\/c\/[A-Za-z0-9_-]{1,200}\/?$/.test(u.pathname) ? "https://chatgpt.com" + u.pathname.replace(/\/$/,"") : "";
    } catch (_) { return ""; }
  }
  function owns(registry, req) {
    if (req.kind === "scheduled") {
      const s = registry?.schedules?.[req.conversationUrl];
      return registry?.masterEnabled === true && s?.enabled === true &&
        s.revision === req.revision && s.attemptId === req.attemptId && s.lastStatus === "sending";
    }
    return registry?.manual?.attemptId === req.attemptId && registry.manual.status === "sending" &&
      registry.manual.conversationUrl === req.conversationUrl;
  }
  function attachment() {
    const editor = document.querySelector('.ProseMirror[contenteditable="true"]');
    const form = editor?.closest("form");
    return !!form?.querySelector('[data-testid*="attachment"],[data-testid*="file-preview"],[aria-label^="Remove file"],[aria-label^="Remove attachment"],[aria-label^="Remove image"]');
  }
  async function deliver(req) {
    const trace = [];
    let clicked = false, allowed = false;
    const log = (phase, detail) => { trace.push({ phase, detail, at: Date.now() }); if (phase === "CLICK") clicked = true; };
    const check = async () => {
      const stored = await chrome.storage.local.get(KEY);
      allowed = owns(stored[KEY], req);
      return allowed && route() === req.conversationUrl && !attachment();
    };
    const onChange = (changes, area) => {
      if (area === "local" && changes[KEY]) allowed = owns(changes[KEY].newValue, req);
    };
    chrome.storage.onChanged.addListener(onChange);
    const result = (status) => ({ status, clicked, trace: trace.slice(-24) });
    try {
      if (!(await check())) return result(attachment() ? "attachment" : "route_changed");
      if (req.kind === "scheduled" && document.querySelector('form button[aria-label="Stop"]')) {
        log("BUSY"); return result("busy");
      }
      const sleep = async ms => {
        // Long automatic waits belong to the scheduler. No shared worker is held for a minute.
        if (ms === 60000 && req.kind === "scheduled" && !clicked) throw Error("defer");
        await new Promise(resolve => setTimeout(resolve, ms));
        if (!clicked && !(await check())) throw Error("target_changed");
      };
      const outcome = await globalThis.LocalAgentFrozenSendV1.runFlow({ text: req.text, sleep, log,
        stillTarget: () => allowed && route() === req.conversationUrl && !attachment() });
      return { ...outcome, clicked, trace: trace.slice(-24) };
    } catch (e) {
      return result(clicked ? "delivery_unknown" : e.message === "defer" ? "busy" :
        e.message === "target_changed" ? "route_changed" : "delivery_unknown");
    } finally { chrome.storage.onChanged.removeListener(onChange); }
  }
  chrome.runtime.onMessage.addListener((req, sender, reply) => {
    if (req?.type !== "bridge:mvp-deliver" || sender.id !== chrome.runtime.id) return false;
    if (typeof req.text !== "string" || !req.text.trim() || req.text.length > 1200 ||
      !/^[a-f0-9-]{36}$/.test(req.attemptId) || !["scheduled","test","run"].includes(req.kind) ||
      req.conversationUrl !== route() || running || attempts.has(req.attemptId)) {
      reply({ status: "not_ready", clicked: false }); return false;
    }
    running = true; attempts.add(req.attemptId);
    deliver(req).then(reply, () => reply({ status: "delivery_unknown" })).finally(() => { running = false; });
    return true;
  });
})();
