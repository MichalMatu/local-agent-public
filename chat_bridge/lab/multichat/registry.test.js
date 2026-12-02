"use strict";
const assert = require("node:assert/strict");
const { test } = require("node:test");
const { create, KEY, LEGACY_KEY } = require("./registry.js");
const url = "https://chatgpt.com/c/fixture";
const legacy = { conversationUrl: url, prompt: "Continue.", intervalMinutes: 10,
  enabled: true, nextWakeAt: 4000, lastStatus: "scheduled" };

function lab(initial = {}) {
  const values = structuredClone(initial), writes = [];
  const storage = {
    get: async keys => structuredClone(Object.fromEntries(keys.filter(key => Object.hasOwn(values, key))
      .map(key => [key, values[key]]))),
    set: async patch => { writes.push(patch); Object.assign(values, structuredClone(patch)); }
  };
  const canonical = url => typeof url === "string" ? url.match(/^https:\/\/chatgpt\.com\/c\/[\w-]+$/)?.[0] || "" : "";
  return { values, writes, storage, registry: create(storage, canonical) };
}

test("migration preserves the selected schedule and parks the legacy key in one idempotent write", async () => {
  const h = lab({ [LEGACY_KEY]: legacy });
  const preview = await h.registry.read();
  assert.deepEqual(h.registry.get(preview), legacy);
  assert.equal(h.writes.length, 0);
  const migrated = await h.registry.read({ initialize: true });
  assert.equal(migrated.selectedUrl, url);
  assert.deepEqual(h.registry.get(migrated), legacy);
  assert.equal(h.values[LEGACY_KEY].enabled, false);
  assert.equal(h.values[LEGACY_KEY].nextWakeAt, null);
  assert.equal(h.values[LEGACY_KEY].prompt, legacy.prompt);
  assert.deepEqual(await h.registry.read({ initialize: true }), migrated);
  assert.equal(h.writes.length, 1);
});

test("disabled legacy schedule preserves its unresolved attempt and click evidence without activation", async () => {
  const key = "localAgentAutoWakeReceiptV1:wake-fixture";
  const receipt = { phase: "CLICK_INTENT" };
  const pending = { ...legacy, enabled: false, nextWakeAt: null, lastStatus: "stopped_reconciling",
    attemptId: "wake-fixture", clickCommit: "pending", attemptTarget: { documentId: "known" } };
  const h = lab({ [LEGACY_KEY]: pending, [key]: receipt });
  const migrated = await h.registry.read({ initialize: true });
  assert.deepEqual(h.registry.get(migrated), pending);
  assert.deepEqual(h.values[key], receipt);
});

test("migration resumes after either a refused write or a lost write acknowledgment", async () => {
  for (const committed of [false, true]) {
    const h = lab({ [LEGACY_KEY]: legacy });
    const set = h.storage.set;
    h.storage.set = async patch => {
      if (committed) await set(patch);
      throw Error("interrupted");
    };
    await assert.rejects(h.registry.read({ initialize: true }), /interrupted/);
    assert.equal(Boolean(h.values[KEY]), committed);
    assert.equal(h.values[LEGACY_KEY].enabled, !committed);
    h.storage.set = set;
    const restored = await h.registry.read({ initialize: true });
    assert.deepEqual(h.registry.get(restored), legacy);
    assert.equal(h.writes.length, 1);
  }
});

test("malformed legacy and registry data grant no scheduling and preserve stored records", async () => {
  for (const value of ["bad", { ...legacy, enabled: "yes" }, { ...legacy, intervalMinutes: "10" },
    { ...legacy, conversationUrl: "https://other.example/c/fixture" }, { ...legacy, nextWakeAt: null }]) {
    const h = lab({ [LEGACY_KEY]: value });
    const registry = await h.registry.read({ initialize: true });
    assert.deepEqual(h.registry.list(registry), []);
    if (typeof value === "object") assert.equal(h.values[LEGACY_KEY].prompt, value.prompt);
  }
  const corrupted = lab({ [KEY]: { version: 3, schedules: {} }, [LEGACY_KEY]: legacy });
  await assert.rejects(corrupted.registry.read({ initialize: true }), /invalid_auto_wake_registry/);
  assert.deepEqual(corrupted.values[LEGACY_KEY], legacy);
  assert.deepEqual(corrupted.writes, []);
});
