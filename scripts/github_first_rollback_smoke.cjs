/* Exercise the installed-version rollback on one disposable Chromium profile. */
"use strict";
const assert = require("node:assert/strict");
const { execFileSync } = require("node:child_process");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const { setTimeout: delay } = require("node:timers/promises");
const { chromium } = require(process.env.LOCAL_AGENT_PLAYWRIGHT_MODULE || "playwright");

const root = path.resolve(__dirname, "..");
const oldSource = "53d69f2e4b00d3051d46cafee2af3242e44e0115";
const legacy = "localAgentOptionalAutoWakeV1";
const registry = "localAgentAutoWakeRegistryV2";
const alarm = "local-agent-optional-auto-wake";
const chat = "https://chatgpt.com/c/rollback-legacy";
const unresolvedChat = "https://chatgpt.com/c/rollback-unresolved";
const fixture = '<form data-chatgpt-composer><div id="prompt-textarea" contenteditable="true"></div>' +
  '<button aria-label="Send" type="submit">Send</button></form>';

async function waitUntil(description, probe) {
  const deadline = Date.now() + 10000;
  do {
    if (await probe()) return;
    await delay(100);
  } while (Date.now() < deadline);
  throw Error("Timed out waiting for " + description);
}

async function main() {
  const dir = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "la-github-first-rollback-")));
  const extension = path.join(dir, "chat_bridge");
  const oldTree = path.join(dir, "old");
  const newTree = path.join(dir, "new");
  const profile = path.join(dir, "profile");
  const manifest = JSON.parse(fs.readFileSync(path.join(root, "chat_bridge", "manifest.json"), "utf8"));
  let context;
  let extensionId;
  try {
    fs.mkdirSync(oldTree);
    const archive = execFileSync("git", ["archive", "--format=tar", oldSource, "chat_bridge"], { cwd: root });
    execFileSync("tar", ["-xf", "-", "-C", oldTree], { input: archive });
    fs.cpSync(path.join(root, "chat_bridge"), newTree, { recursive: true });
    fs.renameSync(path.join(oldTree, "chat_bridge"), extension);

    async function open(version) {
      assert.equal(context, undefined);
      context = await chromium.launchPersistentContext(profile, {
        channel: "chromium", headless: true, viewport: null,
        ignoreDefaultArgs: ["--disable-extensions"],
        args: ["--enable-unsafe-extension-debugging",
          "--host-resolver-rules=MAP chatgpt.com ~NOTFOUND, MAP chat.openai.com ~NOTFOUND"]
      });
      await context.route("https://**/*", route => route.request().url() === chat ?
        route.fulfill({ contentType: "text/html", body: fixture }) : route.abort());
      const cdp = await context.browser().newBrowserCDPSession();
      const { id } = await cdp.send("Extensions.loadUnpacked", { path: extension });
      await cdp.detach();
      extensionId ||= id;
      assert.equal(id, extensionId);
      const panel = await context.newPage();
      await panel.goto("chrome-extension://" + extensionId + "/popup.html");
      const actual = await panel.evaluate(() => ({ id: chrome.runtime.id, version: chrome.runtime.getManifest().version }));
      assert.deepEqual(actual, { id: extensionId, version });
      await panel.waitForFunction(
        version => document.querySelector("#version")?.textContent === "· v" + version,
        version, { timeout: 10000 }
      );
      const status = await panel.evaluate(() => chrome.runtime.sendMessage({ type: "bridge:auto-wake-status" }));
      assert.equal(status?.ok, true);
      assert.equal(Array.isArray(status.schedules), version !== "0.9.10", "Loaded worker must match the active source.");
      console.log("Started " + version + " with the same disposable extension ID.");
      return panel;
    }

    async function switchSource(from, to, version) {
      await context.close();
      context = undefined;
      fs.renameSync(extension, from);
      fs.renameSync(to, extension);
      return open(version);
    }

    let panel = await open("0.9.10");
    const initial = await panel.evaluate(async ({ legacy, chat, alarm }) => {
      const state = { enabled: true, conversationUrl: chat, conversationTitle: "Rollback fixture",
        intervalMinutes: 17, prompt: "Synthetic rollback prompt", nextWakeAt: Date.now() + 17 * 60000,
        lastStatus: "scheduled", attemptId: "" };
      await chrome.storage.local.set({ [legacy]: state });
      await chrome.alarms.create(alarm, { when: state.nextWakeAt });
      return { state, alarm: (await chrome.alarms.get(alarm)).scheduledTime };
    }, { legacy, chat, alarm });
    assert.equal(initial.alarm, initial.state.nextWakeAt);

    const parked = path.join(oldTree, "chat_bridge");
    panel = await switchSource(parked, newTree, manifest.version);
    await waitUntil("the old record to migrate", () => panel.evaluate(async ({ legacy, registry }) => {
      const stored = await chrome.storage.local.get([legacy, registry]);
      return stored[registry]?.version === 2 && stored[legacy]?.enabled === false;
    }, { legacy, registry }));
    const migrated = await panel.evaluate(async ({ legacy, registry, alarm, chat, unresolvedChat }) => {
      const saved = await chrome.storage.local.get([legacy, registry]);
      const state = saved[registry];
      const attemptId = crypto.randomUUID();
      const prompt = "Synthetic unresolved prompt";
      const bytes = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(prompt));
      const receipt = { version: 1, attemptId, conversationUrl: unresolvedChat, phase: "RECONCILING",
        promptDigest: Array.from(new Uint8Array(bytes), byte => byte.toString(16).padStart(2, "0")).join("") };
      const receiptKey = "localAgentAutoWakeReceiptV1:" + attemptId;
      state.schedules[unresolvedChat] = { conversationUrl: unresolvedChat, intervalMinutes: 10, prompt,
        enabled: false, nextWakeAt: null, lastStatus: "stopped_reconciling", attemptId };
      await chrome.storage.local.set({ [registry]: state, [receiptKey]: receipt });
      return { parked: saved[legacy], state, receipt, receiptKey, legacySchedule: state.schedules[chat],
        alarm: (await chrome.alarms.get(alarm)).scheduledTime };
    }, { legacy, registry, alarm, chat, unresolvedChat });
    assert.deepEqual(migrated.legacySchedule, initial.state);
    assert.equal(migrated.parked.enabled, false);
    assert.equal(migrated.parked.nextWakeAt, null);
    assert.equal(migrated.alarm, initial.alarm);

    panel = await switchSource(newTree, parked, "0.9.10");
    await waitUntil("the legacy alarm to clear", () => panel.evaluate(
      async alarm => (await chrome.alarms.get(alarm)) === undefined, alarm));
    const page = context.pages()[0];
    await page.goto(chat);
    await page.evaluate(() => {
      window.submissions = 0;
      document.querySelector("form").addEventListener("submit", event => {
        event.preventDefault();
        window.submissions++;
      });
    });
    const rolledBack = await panel.evaluate(async ({ legacy, registry, alarm, receiptKey }) => {
      return { ...(await chrome.storage.local.get([legacy, registry, receiptKey])),
        armed: (await chrome.alarms.get(alarm)) !== undefined };
    }, { legacy, registry, alarm, receiptKey: migrated.receiptKey });
    assert.equal(rolledBack.armed, false);
    assert.deepEqual(rolledBack[legacy], migrated.parked);
    assert.deepEqual(rolledBack[registry], migrated.state);
    assert.deepEqual(rolledBack[migrated.receiptKey], migrated.receipt);
    assert.equal(await page.evaluate(() => window.submissions), 0);

    panel = await switchSource(parked, newTree, manifest.version);
    await waitUntil("the registry alarm to rearm", () => panel.evaluate(
      async ({ alarm, when }) => (await chrome.alarms.get(alarm))?.scheduledTime === when,
      { alarm, when: migrated.alarm }));
    const restored = await panel.evaluate(async ({ registry, alarm, receiptKey }) => {
      return { ...(await chrome.storage.local.get([registry, receiptKey])),
        alarm: (await chrome.alarms.get(alarm)).scheduledTime };
    }, { registry, alarm, receiptKey: migrated.receiptKey });
    assert.equal(restored.alarm, migrated.alarm);
    assert.deepEqual(restored[registry], migrated.state);
    assert.deepEqual(restored[migrated.receiptKey], migrated.receipt);
    console.log("Rollback from 0.9.10 to " + manifest.version + " and back passed on one disposable profile, " +
      "with zero rollback Sends and the unresolved receipt preserved through a second upgrade.");
  } finally {
    if (context) await context.close();
    fs.rmSync(dir, { recursive: true, force: true });
  }
}

main().catch(error => { console.error(error); process.exitCode = 1; });
