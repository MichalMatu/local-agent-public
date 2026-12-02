"use strict";
const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const source = file => fs.readFileSync(path.join(__dirname, file), "utf8");
const url = "https://chatgpt.com/c/a", other = "https://chatgpt.com/c/b";
const ready = { id: 7, url, status: "complete" };
const outcome = { status: "clicked", clicked: true };
function fixture({ tabs = [], documents = [{ documentId: "doc-7" }], ownership = [true, true] } = {}) {
  const calls = [];
  let checks = 0;
  const record = (name, ...args) => calls.push(structuredClone([name, ...args]));
  const context = vm.createContext({ URL, chrome: {
    tabs: {
      query: async options => { record("query", options); return tabs; },
      create: async options => { record("create", options); },
      sendMessage: async (...args) => { record("send", ...args); return outcome; }
    },
    scripting: { executeScript: async options => { record("inject", options); return documents; } }
  } });
  vm.runInContext(source("../worker_github_first_urls.js"), context);
  vm.runInContext(source("tab_adapter.js"), context);
  const request = { conversationUrl: url, text: "fixture", kind: "scheduled", attemptId: "attempt", revision: "revision", reopen: false };
  return { calls, deliver: async overrides => structuredClone(await context.mvpDeliver({ ...request,
    stillCurrent: async () => ownership[Math.min(checks++, ownership.length - 1)], ...overrides })) };
}
const blocked = status => ({ status, clicked: false });
const queried = [["query", {}]];
const injection = ["inject", { target: { tabId: 7, frameIds: [0] }, files: ["mvp/send_bundle.js", "mvp/content.js"] }];
test("stale ownership before lookup has no browser effects", async () => {
  const h = fixture({ tabs: [ready], ownership: [false] });
  assert.deepEqual(await h.deliver(), blocked("route_changed"));
  assert.deepEqual(h.calls, []);
});
test("canonical matching uses only the exact conversation and document", async () => {
  const h = fixture({ tabs: [{ id: 8, url: other }, { ...ready, url: "https://chat.openai.com/c/a/?x=1" }] });
  assert.deepEqual(await h.deliver(), outcome);
  assert.deepEqual(h.calls, [...queried, injection, ["send", 7, {
    type: "bridge:mvp-deliver", conversationUrl: url, text: "fixture", kind: "scheduled", attemptId: "attempt", revision: "revision"
  }, { documentId: "doc-7" }]]);
});
test("ambiguous current or pending targets do not inject or send", async () => {
  const h = fixture({ tabs: [ready, { id: 8, url: other, pendingUrl: url }] });
  assert.deepEqual(await h.deliver(), blocked("chat_ambiguous"));
  assert.deepEqual(h.calls, queried);
});
test("only an owned scheduled request with reopen creates a background tab", async () => {
  const h = fixture();
  assert.deepEqual(await h.deliver({ reopen: true }), blocked("chat_loading"));
  assert.deepEqual(h.calls, [...queried, ["create", { url, active: false }]]);
  for (const options of [{ kind: "test", reopen: true }, { kind: "run", reopen: true }, { reopen: false }]) {
    const h = fixture();
    assert.deepEqual(await h.deliver(options), blocked("chat_not_open"));
    assert.deepEqual(h.calls, queried);
  }
  const stale = fixture({ ownership: [true, false] });
  assert.deepEqual(await stale.deliver({ reopen: true }), blocked("chat_not_open"));
  assert.deepEqual(stale.calls, queried);
});
test("loading, pending and invalid tab identity never reach injection", async () => {
  for (const tab of [{ ...ready, status: "loading" }, { ...ready, pendingUrl: other }, { url, status: "complete" }]) {
    const h = fixture({ tabs: [tab] });
    assert.deepEqual(await h.deliver(), blocked(tab.id ? "chat_loading" : "chat_not_open"));
    assert.deepEqual(h.calls, queried);
  }
});
test("missing document or ownership lost after injection prevents message", async () => {
  for (const options of [{ documents: [] }, { documents: [{}] }, { ownership: [true, false] }]) {
    const h = fixture({ tabs: [ready], ...options });
    assert.deepEqual(await h.deliver(), blocked("route_changed"));
    assert.deepEqual(h.calls, [...queried, injection]);
  }
});
