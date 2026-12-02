"use strict";
// Same controlled DOM scenarios against the frozen console script and modular extraction.
const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const crypto = require("node:crypto");
const baseline = fs.readFileSync(path.join(__dirname, "verified_console_flow.js"), "utf8");
const prompt = "LAB TEST - odpowiedz OK";
const importFlow = import("./flow.mjs");

test("historical console and unchanged editor/state source blobs are preserved", () => {
  const blobs = {
    "verified_console_flow.js": "c8c79c6bd43389933ba7b49c8985c1e352ffd368",
    "editor.mjs": "cc06f810247ae23866d55a2a69ce38e9105e5dea",
    "chat_state.mjs": "4dcdc8260d1339c0cd2c322501707aac51d86a7d"
  };
  for (const [file, sha] of Object.entries(blobs)) {
    const data = fs.readFileSync(path.join(__dirname, file));
    const hash = crypto.createHash("sha1").update("blob " + data.length + "\0").update(data).digest("hex");
    assert.equal(hash, sha, file);
  }
});

function fixture(opts = {}) {
  const state = { text: opts.draft || "", busy: !!opts.busy, disabled: !!opts.disabled,
    missing: !!opts.missing, noSend: !!opts.noSend, target: true };
  const effects = [], logs = [], delays = [];
  let selected = false, clicks = 0, editorLookups = 0;
  function makeEditor() {
    return {
      get innerText() { return state.text; },
      focus() { effects.push("focus"); },
      closest(selector) { assert.equal(selector, "form"); return form; }
    };
  }
  let editor = makeEditor();
  const button = {
    get disabled() { return state.disabled; },
    click() {
      assert.equal(state.busy, false, "never click Stop");
      assert.equal(state.disabled, false, "never click disabled Send");
      assert.equal(state.text, opts.expectedText ?? prompt);
      clicks++;
      effects.push("click");
      if (!opts.keepDraft) state.text = "";
      state.busy = !opts.keepDraft;
    }
  };
  const form = { querySelector(selector) {
    assert.equal(selector, 'button[type="submit"][aria-label="Send"]');
    return state.noSend || state.busy || !state.text ? null : button;
  } };
  const selection = {
    removeAllRanges() { selected = false; },
    addRange(range) { assert.equal(range.node, editor); selected = true; }
  };
  const doc = {
    defaultView: { getSelection: () => selection },
    querySelector(selector) {
      if (selector === 'form button[aria-label="Stop"]') return state.busy ? {} : null;
      assert.equal(selector, '.ProseMirror[contenteditable="true"]');
      editorLookups++;
      return state.missing ? null : editor;
    },
    createRange() { return { selectNodeContents(node) { this.node = node; } }; },
    execCommand(command, flag, text) {
      if (command === "delete") {
        assert.equal(selected, true, "select entire old draft first");
        effects.push("delete");
        state.text = "";
        return true;
      }
      assert.equal(command, "insertText");
      assert.equal(flag, false);
      assert.equal(text, prompt);
      assert.equal(state.text, "", "clear before inserting");
      effects.push("insert");
      state.text = text;
      return true;
    }
  };
  const advance = ms => {
    delays.push(ms);
    effects.push("wait:" + ms);
    if (opts.onWait) opts.onWait({ ms, state, delays, remount: () => { editor = makeEditor(); } });
  };
  return { state, doc, selection, effects, logs, delays, advance,
    clicks: () => clicks, lookups: () => editorLookups };
}

async function run(kind, opts) {
  const h = fixture(opts);
  const log = (...args) => h.logs.push(args);
  if (kind === "console") {
    await vm.runInNewContext(baseline, {
      document: h.doc, window: { getSelection: () => h.selection },
      console: { log, warn: log, error: log },
      setTimeout: (fn, ms) => { h.advance(ms); fn(); }
    }, { filename: "verified_console_flow.js" });
  } else {
    const { runFlow } = await importFlow;
    h.result = await runFlow({ doc: h.doc, text: prompt, sleep: async ms => h.advance(ms),
      log, stillTarget: () => h.state.target });
  }
  return h;
}

const normal = ["focus", "delete", "insert", "wait:2000", "click", "wait:3000"];
const scenarios = [
  { name: "empty editor", effects: normal, clicks: 1, status: "clicked" },
  { name: "existing different draft", opts: { draft: "previous text" }, effects: normal, clicks: 1, status: "clicked" },
  { name: "existing identical prompt", opts: { draft: prompt }, effects: normal, clicks: 1, status: "clicked" },
  { name: "Stop before insertion; wait one minute", opts: { busy: true, onWait: ({ state, ms }) => {
      if (ms === 60000) state.busy = false;
    } }, effects: ["wait:60000", ...normal], clicks: 1, status: "clicked" },
  { name: "Stop persists; no mutation", opts: { busy: true }, effects: Array(5).fill("wait:60000"), clicks: 0, status: "busy" },
  { name: "Stop appears after insertion", opts: { onWait: ({ state, ms }) => {
      if (ms === 2000) state.busy = true;
      if (ms === 60000) state.busy = false;
    } }, effects: [...normal.slice(0, 4), "wait:60000", ...normal.slice(4)], clicks: 1, status: "clicked" },
  { name: "Send hydrates after wait", opts: { noSend: true, onWait: ({ state, ms }) => {
      if (ms === 60000) state.noSend = false;
    } }, effects: [...normal.slice(0, 4), "wait:60000", ...normal.slice(4)], clicks: 1, status: "clicked" },
  { name: "disabled Send becomes enabled", opts: { disabled: true, onWait: ({ state, ms }) => {
      if (ms === 60000) state.disabled = false;
    } }, effects: [...normal.slice(0, 4), "wait:60000", ...normal.slice(4)], clicks: 1, status: "clicked" },
  { name: "Send absent throughout", opts: { noSend: true }, effects: [...normal.slice(0, 4), ...Array(5).fill("wait:60000")], clicks: 0, status: "send_not_ready" },
  { name: "Send disabled throughout", opts: { disabled: true }, effects: [...normal.slice(0, 4), ...Array(5).fill("wait:60000")], clicks: 0, status: "send_not_ready" },
  { name: "editor missing", opts: { missing: true }, effects: [], clicks: 0, status: "editor_not_found" },
  { name: "editor remount after insert", opts: { onWait: ({ ms, remount }) => {
      if (ms === 2000) remount();
    } }, effects: normal, clicks: 1, status: "clicked" },
  { name: "click without clear or generating; never replay", opts: { keepDraft: true },
    effects: normal, clicks: 1, status: "clicked" }
];

for (const s of scenarios) {
  test("parity: " + s.name, async () => {
    const original = await run("console", s.opts);
    const modular = await run("modules", s.opts);
    for (const h of [original, modular]) {
      assert.deepEqual(h.effects, s.effects);
      assert.equal(h.clicks(), s.clicks);
    }
    assert.equal(modular.result.status, s.status);
    if (s.clicks) {
      assert.ok(original.logs.some(row => row[0] === "RESULT"));
      assert.equal(modular.result.observation.empty, !s.opts?.keepDraft);
      assert.equal(modular.result.observation.busy, !s.opts?.keepDraft);
    }
  });
}
test("modular route cancellation during busy wait prevents mutation", async () => {
  const h = await run("modules", { busy: true, onWait: ({ state }) => { state.target = false; } });
  assert.equal(h.result.status, "route_changed");
  assert.deepEqual(h.effects, ["wait:60000"]);
  assert.equal(h.clicks(), 0);
});
test("modular route cancellation after injection prevents click", async () => {
  const h = await run("modules", { onWait: ({ ms, state }) => { if (ms === 2000) state.target = false; } });
  assert.equal(h.result.status, "route_changed");
  assert.deepEqual(h.effects, normal.slice(0, 4));
  assert.equal(h.clicks(), 0);
});

test("formatting changes do not block the ready Send button", async () => {
  const formatted = prompt.replace(" - ", " – ");
  const h = await run("modules", { expectedText: formatted,
    onWait: ({ ms, state }) => { if (ms === 2000) state.text = formatted; } });
  assert.equal(h.result.status, "clicked");
  assert.deepEqual(h.effects, normal);
  assert.equal(h.clicks(), 1);
});
test("changed composer text is no longer a Send veto", async () => {
  const h = await run("modules", { expectedText: "different message",
    onWait: ({ ms, state }) => { if (ms === 2000) state.text = "different message"; } });
  assert.equal(h.result.status, "clicked");
  assert.deepEqual(h.effects, normal);
  assert.equal(h.clicks(), 1);
});
