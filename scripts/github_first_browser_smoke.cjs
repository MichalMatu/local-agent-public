/* Run the extension in a spare profile with a synthetic, network-isolated chat. */
"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const { chromium } = require(process.env.LOCAL_AGENT_PLAYWRIGHT_MODULE || "playwright");

const CHAT = "https://chatgpt.com/c/local-agent-bridge-fixture";
const OTHER_CHAT = "https://chatgpt.com/c/local-agent-bridge-other-fixture";
const FIXTURE = `<!doctype html>
<title>Bridge browser fixture</title>
<button data-testid="send-button" id="unrelated">Outside Send</button>
<button data-testid="stop-button" id="stop" hidden>Stop</button>
<main id="fixture-messages"><div data-message-author-role="user" data-message-id="existing"><div class="whitespace-pre-wrap"></div></div></main>
<form data-chatgpt-composer>
  <div id="prompt-textarea" contenteditable="true" class="ProseMirror" style="min-height:50px"><p><br></p></div>
  <button data-testid="send-button" hidden>Hidden Send</button>
  <button aria-label="Send" id="send" type="submit">Send</button>
</form>`;

(async () => {
  const extensionDir = path.resolve(__dirname, "../chat_bridge");
  const manifest = JSON.parse(fs.readFileSync(path.join(extensionDir, "manifest.json"), "utf8"));
  const profile = fs.mkdtempSync(path.join(os.tmpdir(), "la-github-first-chrome-"));
  let context;
  try {
    context = await chromium.launchPersistentContext(profile, {
      channel: "chromium",
      headless: true,
      viewport: null,
      args: [
        `--disable-extensions-except=${extensionDir}`,
        `--load-extension=${extensionDir}`,
        "--host-resolver-rules=MAP chatgpt.com ~NOTFOUND, MAP chat.openai.com ~NOTFOUND"
      ]
    });
    const worker = context.serviceWorkers()[0] ||
      await context.waitForEvent("serviceworker", { timeout: 15000 });
    const result = await worker.evaluate(() => ({
      version: chrome.runtime.getManifest().version,
      sendReleased: GITHUB_FIRST_LOCAL_SEND_RELEASED
    }));
    assert.deepEqual(result, { version: manifest.version, sendReleased: true });
    assert.equal(await worker.evaluate(() =>
      LocalAgentAutoWakeRetryV1.bounded(() => "watchdog-ready", 1000)), "watchdog-ready");

    await context.route("https://**/*", route => [CHAT, OTHER_CHAT].some(url =>
      [url, url + "?fixture=1"].includes(route.request().url())) ?
      route.fulfill({ contentType: "text/html", body: FIXTURE }) : route.abort());
    const page = context.pages()[0];
    await page.goto(CHAT + "?fixture=1");
    assert.equal(await page.title(), "Bridge browser fixture");
    const instrumentChat = (saved, tab = page) => tab.evaluate(saved => {
      const form = document.querySelector("form");
      const editor = document.querySelector("#prompt-textarea");
      const messages = document.querySelector("#fixture-messages");
      if (saved) messages.innerHTML = saved.history;
      window.fixture = saved?.counters || { submits: 0, strayClicks: 0, lastInput: null };
      document.querySelector("#unrelated").addEventListener("click", () => window.fixture.strayClicks++);
      editor.addEventListener("input", event => { window.fixture.lastInput = event.data; });
      form.addEventListener("submit", event => {
        event.preventDefault();
        window.fixture.submits++;
        const message = document.createElement("div");
        message.setAttribute("data-message-author-role", "user");
        message.setAttribute("data-message-id", "sent-" + window.fixture.submits);
        const body = document.createElement("div"); body.className = "whitespace-pre-wrap";
        body.textContent = window.fixture.lastInput;
        message.append(body);
        if (!window.fixtureDropMessage) messages.append(message);
        document.querySelector("#prompt-textarea").innerHTML = "<p><br></p>";
      });
    }, saved);
    await instrumentChat();

    const probe = () => worker.evaluate(() => autoWakePanelStatus());
    const ready = await probe();
    assert.equal(ready.activeChat.state, "ready");
    assert.equal(ready.activeChat.conversationUrl, CHAT);
    await page.locator("#stop").evaluate(button => { button.hidden = false; });
    assert.equal((await probe()).activeChat.state, "assistant_generating");
    await page.locator("#stop").evaluate(button => {
      button.hidden = false; button.removeAttribute("data-testid");
      button.setAttribute("aria-label", "Zatrzymaj generowanie");
    });
    assert.equal((await probe()).activeChat.state, "assistant_generating");
    await page.locator("#stop").evaluate(button => {
      button.setAttribute("data-testid", "stop-button"); button.removeAttribute("aria-label");
    });
    const prompt = 'Local Agent fixture\n{\n  "indent": true\n}\n';
    await page.locator("#fixture-messages .whitespace-pre-wrap").evaluate((node, text) => { node.textContent = text; }, prompt);
    const wake = () => worker.evaluate(async ({ url, prompt }) => {
      await autoWakeRegistry.save({
        enabled: true, conversationUrl: url, prompt, intervalMinutes: 10,
        revision: crypto.randomUUID(), nextWakeAt: Date.now(), lastStatus: "scheduled"
      }, { select: true });
      await autoWakeOnAlarm();
      const state = await autoWakeRead();
      return { submitted: state.lastStatus === "sent", reason: state.lastStatus, attemptId: state.attemptId };
    }, { url: CHAT, prompt });
    assert.equal((await wake()).reason, "assistant_generating");
    assert.equal(await page.locator("#prompt-textarea").textContent(), "");
    await page.locator("#stop").evaluate(button => { button.hidden = true; });
    const editor = page.locator("#prompt-textarea");
    await editor.evaluate(node => { node.textContent = "Operator draft"; });
    assert.equal((await probe()).activeChat.state, "composer_draft");
    assert.equal(await editor.textContent(), "Operator draft");
    // Stable submit ID with a changed testid and localized accessible label.
    await page.locator("#send").evaluate(button => {
      button.id = "composer-submit-button";
      button.setAttribute("data-testid", "fixture-renamed-send");
      button.setAttribute("aria-label", "Wyślij");
    });
    // A probe never changes the draft; each scheduled Send must replace it exactly.
    for (const draft of [" ", "\u00a0", "Operator draft", "old\n  multiline"]) {
      await editor.evaluate((node, value) => { node.textContent = value; }, draft);
      if (draft.startsWith("old")) {
        await editor.evaluate((node, expected) => {
          function remount(event) {
            if (event.data !== expected) return;
            node.removeEventListener("input", remount);
            const fresh = node.cloneNode(true);
            fresh.addEventListener("input", input => { window.fixture.lastInput = input.data; });
            node.replaceWith(fresh);
            window.fixtureRemounted = true;
          }
          node.addEventListener("input", remount);
        }, prompt);
      }
      const before = await page.evaluate(() => window.fixture.submits);
      const replacement = await wake();
      assert.equal(replacement.submitted, true, JSON.stringify({ draft, reply: replacement }));
      assert.equal(await page.evaluate(() => window.fixture.submits), before + 1);
      assert.equal(await page.evaluate(() => window.fixture.lastInput), prompt);
    }
    assert.equal(await page.evaluate(() => window.fixtureRemounted), true);
    await page.locator("#composer-submit-button").evaluate(button => {
      button.id = "send";
      button.removeAttribute("data-testid");
      button.setAttribute("aria-label", "Send");
    });
    await editor.evaluate(node => { node.innerHTML = "<p><br></p>"; });
    // Probe a detached/disabled editor and then its newly rendered replacement.
    await editor.evaluate(node => { node.setAttribute("aria-disabled", "true"); });
    assert.equal((await probe()).activeChat.state, "composer_unavailable");
    await editor.evaluate(node => {
      const fresh = node.cloneNode(true); fresh.removeAttribute("aria-disabled");
      node.replaceWith(fresh);
      fresh.addEventListener("input", event => { window.fixture.lastInput = event.data; });
      document.querySelector("form").addEventListener("submit", () => {
        fresh.innerHTML = "<p><br></p>";
      });
    });
    assert.equal((await probe()).activeChat.state, "ready");
    await page.evaluate(() => {
      const alert = document.createElement("div"); alert.id = "fixture-alert";
      alert.setAttribute("role", "alert"); alert.setAttribute("aria-label", "Błąd połączenia");
      alert.textContent = "Fixture alert"; document.body.append(alert);
    });
    assert.equal((await probe()).activeChat.state, "connection_error");
    assert.equal((await wake()).reason, "connection_error");
    await page.locator("#fixture-alert").evaluate(node => node.hidden = true);
    assert.equal((await probe()).activeChat.state, "ready");
    await page.locator("#fixture-alert").evaluate(node => {
      node.hidden = false; node.setAttribute("aria-label", "Osiągnięto maksymalną długość rozmowy");
    });
    assert.equal((await probe()).activeChat.state, "conversation_limit");
    assert.equal((await wake()).reason, "paused_conversation_limit");
    await page.locator("#fixture-alert").evaluate(node => node.setAttribute("aria-label", "Zbyt wiele żądań"));
    await editor.evaluate(node => { node.textContent = "Keep this draft during throttling"; });
    assert.equal((await probe()).activeChat.state, "rate_limited");
    assert.equal((await wake()).reason, "rate_limited");
    assert.ok(await worker.evaluate(async () => (await autoWakeRead()).nextWakeAt - Date.now()) > 290000);
    assert.equal(await editor.textContent(), "Keep this draft during throttling");
    assert.equal(await page.evaluate(() => window.fixture.submits), 4);
    await page.locator("#fixture-alert").evaluate(node => node.remove());
    await editor.evaluate(node => { node.innerHTML = "<p><br></p>"; });
    // Generation begins synchronously during insertion, with only a localized Stop label.
    await page.evaluate(() => {
      const stop = document.querySelector("#stop");
      stop.removeAttribute("data-testid");
      stop.setAttribute("aria-label", "Zatrzymaj generowanie");
      document.querySelector("#prompt-textarea").addEventListener("input", () => {
        stop.hidden = false;
      }, { once: true });
    });
    const interrupted = await wake();
    assert.equal(interrupted.submitted, false, JSON.stringify(interrupted));
    assert.equal(await page.evaluate(() => window.fixture.submits), 4);
    await page.locator("#stop").evaluate(node => { node.hidden = true; });
    await editor.evaluate(node => { node.innerHTML = "<p><br></p>"; });
    const response = await wake();
    assert.equal(response.submitted, true, JSON.stringify(response));
    assert.equal(response.reason, "sent");
    assert.deepEqual(await page.evaluate(() => window.fixture), { submits: 5, strayClicks: 0, lastInput: prompt });
    // A real click and a cleared editor without a new user message are not delivery.
    await page.evaluate(() => { window.fixtureDropMessage = true; });
    const noDelivery = await wake();
    const lostWake = noDelivery.attemptId;
    assert.equal(noDelivery.submitted, false, JSON.stringify(noDelivery));
    assert.equal(noDelivery.reason, "reconciling");
    assert.equal(await page.evaluate(() => window.fixture.submits), 6);
    assert.equal((await probe()).activeChat.state, "ready");

    // Reconstruct the durable worker state after losing the reply to the clicked attempt.
    await worker.evaluate(async () => {
      const pending = await autoWakeRead();
      await autoWakeRegistry.save({
        ...pending, enabled: false, nextWakeAt: null, lastStatus: "sending", retryCount: 0
      });
      await autoWakeInitialize();
    });
    const runDueAlarm = () => worker.evaluate(async () => {
      const pending = await autoWakeRead();
      await autoWakeRegistry.save({ ...pending, nextWakeAt: Date.now() });
      await autoWakeOnAlarm();
      return autoWakeRead();
    });
    const ambiguous = await runDueAlarm();
    assert.equal(ambiguous.lastStatus, "reconciling");
    assert.equal(ambiguous.attemptId, lostWake);
    const saved = await page.evaluate(() => ({
      history: document.querySelector("#fixture-messages").innerHTML,
      counters: window.fixture
    }));
    await page.reload();
    await instrumentChat(saved);
    await page.evaluate(() => {
      const messages = document.querySelector("#fixture-messages");
      const delayed = messages.lastElementChild.cloneNode(true);
      delayed.setAttribute("data-message-id", "sent-6");
      messages.append(delayed);
    });
    const delivered = await runDueAlarm();
    assert.equal(delivered.lastStatus, "sent");
    assert.equal(delivered.lastConfirmation.attemptId, lostWake);
    assert.equal(delivered.lastConfirmation.messageId, "sent-6");
    assert.equal(await page.evaluate(() => window.fixture.submits), 6, "recovery never clicks again");
    await worker.evaluate(() => autoWakeOnAlarm());
    assert.equal(await page.evaluate(() => window.fixture.submits), 6, "early alarm never sends");
    const nextWake = await runDueAlarm();
    assert.equal(nextWake.lastStatus, "sent");
    assert.equal(nextWake.lastConfirmation.messageId, "sent-7");
    assert.equal(await page.evaluate(() => window.fixture.submits), 7, "next scheduled wake sends once");

    for (const action of ["stop", "save"]) {
      await page.locator("#send").evaluate(button => { button.disabled = true; window.fixture.lastInput = null; });
      const waiting = wake();
      await page.waitForFunction(() => window.fixture.lastInput !== null, undefined, { timeout: 5000 });
      const changed = await worker.evaluate(async ({ action, url }) => {
        const before = await autoWakeRead();
        const after = action === "stop" ? await autoWakeStop(url) : await autoWakeUpdateSaved(url, {
          intervalMinutes: 20, prompt: "Updated synthetic schedule"
        });
        return { status: after.lastStatus, revisionChanged: before.revision !== (await autoWakeRead()).revision };
      }, { action, url: CHAT });
      await page.locator("#send").evaluate(button => { button.disabled = false; });
      await waiting;
      assert.deepEqual(changed, { status: action === "stop" ? "stopped" : "scheduled", revisionChanged: true });
      assert.equal(await page.evaluate(() => window.fixture.submits), 7, `old Send must not click after ${action}`);
    }

    const otherChat = await context.newPage();
    await otherChat.goto(OTHER_CHAT + "?fixture=1");
    await instrumentChat(undefined, otherChat);
    const concurrent = await worker.evaluate(async urls => {
      for (const [index, conversationUrl] of urls.entries()) {
        await autoWakeRegistry.save({ enabled: true, conversationUrl, prompt: `Scheduled fixture ${index + 1}`,
          nextWakeAt: Date.now(), intervalMinutes: 10 + index, lastStatus: "scheduled", revision: crypto.randomUUID() });
      }
      await autoWakeOnAlarm();
      return autoWakeList();
    }, [CHAT, OTHER_CHAT]);
    assert.equal(concurrent.schedules.length, 2);
    assert.ok(concurrent.schedules.every(schedule => schedule.lastStatus === "sent"));
    assert.deepEqual(await page.evaluate(() => window.fixture),
      { submits: 8, strayClicks: 0, lastInput: "Scheduled fixture 1" });
    assert.deepEqual(await otherChat.evaluate(() => window.fixture),
      { submits: 1, strayClicks: 0, lastInput: "Scheduled fixture 2" });

    await otherChat.close();
    const makeOtherDue = () => worker.evaluate(async url => {
      const saved = await autoWakeRead(url);
      await autoWakeRegistry.save({ ...saved, nextWakeAt: Date.now() });
      await autoWakeOnAlarm();
      return autoWakeStatus(url);
    }, OTHER_CHAT);
    const reopenedEvent = context.waitForEvent("page", { timeout: 8000 });
    const reopening = await makeOtherDue();
    const reopened = await reopenedEvent;
    const created = await worker.evaluate(url => autoWakeMatchingTabs(url), OTHER_CHAT);
    assert.equal(created.length, 1, "Chrome created one tab for the canonical route");
    assert.equal(created[0].active, false);
    // The initial background navigation precedes Playwright attachment. Load the verified URL under the fixture route.
    await reopened.goto(OTHER_CHAT);
    assert.equal(await reopened.title(), "Bridge browser fixture");
    await instrumentChat(undefined, reopened);
    assert.equal(reopening.lastStatus, "chat_loading");
    assert.equal(await reopened.evaluate(() => window.fixture.submits), 0);
    assert.equal((await makeOtherDue()).lastStatus, "sent");
    assert.deepEqual(await reopened.evaluate(() => window.fixture),
      { submits: 1, strayClicks: 0, lastInput: "Scheduled fixture 2" });
    assert.equal(await page.evaluate(() => window.fixture.submits), 8);

    // Read the real toolbar popup from an extension page in a background tab.
    const observer = await context.newPage();
    await observer.goto(new URL("spawn_staging.html", worker.url()).href);
    await page.bringToFront();
    await worker.evaluate(() => chrome.action.openPopup());
    await observer.waitForFunction(() => {
      const [popup] = chrome.extension.getViews({ type: "popup" });
      return popup?.document.readyState === "complete" && popup.innerWidth > 0;
    }, undefined, { timeout: 5000, polling: 100 });
    async function showCards(count) {
      await worker.evaluate(async ({ count, chat }) => {
        await autoWakeRegistry.write({
          version: 2, selectedUrl: chat,
          schedules: Object.fromEntries(Array.from({ length: count }, (_, index) => {
            const url = index === 0 ? chat : "https://chatgpt.com/c/popup-fixture-" + index;
            return [url, { conversationUrl: url, conversationTitle: "Project " + index,
              enabled: false, intervalMinutes: 10, prompt: "Synthetic popup fixture",
              lastStatus: "stopped", nextWakeAt: null }];
          }))
        });
        await chrome.alarms.clear(AUTO_WAKE_ALARM);
      }, { count, chat: CHAT });
      await observer.waitForFunction(count => {
        const [popup] = chrome.extension.getViews({ type: "popup" });
        return popup?.document.querySelectorAll(".wake-card").length === count;
      }, count, { timeout: 10000, polling: 100 });
      const size = await observer.evaluate(() => {
        const [popup] = chrome.extension.getViews({ type: "popup" });
        const { document } = popup;
        const firstAction = document.querySelector(".wake-card > .wake-card-actions button");
        const lastAction = Array.from(document.querySelectorAll(".wake-card > .wake-card-actions button")).at(-1);
        const scroller = document.scrollingElement;
        scroller.scrollTop = 0;
        firstAction.focus({ preventScroll: true });
        const firstVisible = firstAction.getBoundingClientRect().bottom <= popup.innerHeight;
        const firstFocusable = document.activeElement === firstAction && firstAction.tabIndex === 0;
        lastAction.focus();
        return {
          width: popup.innerWidth, height: popup.innerHeight, scrollWidth: scroller.scrollWidth,
          scrollHeight: scroller.scrollHeight, scrollTop: scroller.scrollTop, firstVisible, firstFocusable,
          lastFocusable: document.activeElement === lastAction && lastAction.tabIndex === 0,
          deduplicated: document.querySelector("#currentChat").hidden &&
            document.querySelector(".wake-card").textContent.includes("Current tab")
        };
      });
      assert.equal(size.width, 392, "Chrome toolbar popup should open at 392 CSS px");
      assert.ok(size.scrollWidth <= size.width, "Chrome toolbar popup should fit horizontally");
      assert.ok(size.height <= 600, "Chrome toolbar popup should fit within its height cap");
      assert.ok(size.firstVisible && size.firstFocusable && size.lastFocusable, JSON.stringify(size));
      assert.ok(size.deduplicated, JSON.stringify(size));
      if (count === 10) assert.ok(size.scrollHeight > size.height && size.scrollTop > 0, JSON.stringify(size));
      return size;
    }
    const size = await showCards(1);
    await showCards(3);
    async function updatePopupSettings(reset) {
      await observer.evaluate(reset => {
        const [popup] = chrome.extension.getViews({ type: "popup" });
        const [settings] = [...popup.document.querySelectorAll(".wake-settings")].slice(1);
        settings.open = true;
        const form = settings.querySelector("form");
        if (reset) {
          form.querySelector('button[type="button"]').click();
          return;
        }
        const interval = form.querySelector("input");
        const prompt = form.querySelector("textarea");
        interval.value = "25";
        prompt.value = "Synthetic edited message";
        for (const field of [interval, prompt]) field.dispatchEvent(new popup.Event("input"));
        form.requestSubmit();
      }, reset);
      await observer.waitForFunction(text => {
        const [popup] = chrome.extension.getViews({ type: "popup" });
        return popup.document.querySelectorAll(".wake-settings-form .help-status")[1].textContent === text;
      }, reset ? "Defaults restored." : "Settings saved.", { timeout: 5000, polling: 100 });
    }
    const changedCard = "https://chatgpt.com/c/popup-fixture-1";
    await updatePopupSettings(false);
    assert.deepEqual(await worker.evaluate(async url => {
      const { enabled, intervalMinutes, prompt } = await autoWakeRead(url);
      return { enabled, intervalMinutes, prompt };
    }, changedCard), { enabled: false, intervalMinutes: 25, prompt: "Synthetic edited message" });
    await updatePopupSettings(true);
    assert.deepEqual(await worker.evaluate(async url => {
      const { enabled, intervalMinutes, prompt } = await autoWakeRead(url);
      return { enabled, intervalMinutes, defaultPrompt: prompt === AUTO_WAKE_DEFAULT_PROMPT };
    }, changedCard), { enabled: false, intervalMinutes: 10, defaultPrompt: true });
    assert.equal(await worker.evaluate(async url => (await autoWakeRead(url)).prompt, CHAT), "Synthetic popup fixture");
    await observer.evaluate(() => chrome.extension.getViews({ type: "popup" })[0]
      .document.querySelectorAll(".wake-settings")[1].open = false);
    await showCards(10);
    await observer.evaluate(() => {
      const [popup] = chrome.extension.getViews({ type: "popup" });
      popup.document.querySelector(".wake-card > .wake-card-actions button").click();
    });
    await observer.waitForFunction(() => {
      const [popup] = chrome.extension.getViews({ type: "popup" });
      return popup.document.querySelector(".wake-card > .wake-card-actions button").textContent === "Stop";
    }, undefined, { timeout: 5000, polling: 100 });
    assert.deepEqual(await worker.evaluate(async url => (await autoWakeList()).schedules
      .filter(schedule => schedule.enabled).map(schedule => schedule.conversationUrl), CHAT), [CHAT]);
    await observer.evaluate(() => {
      const [popup] = chrome.extension.getViews({ type: "popup" });
      popup.document.querySelector(".advanced-settings").open = true;
    });
    const expandedSize = await observer.waitForFunction(() => {
      const [popup] = chrome.extension.getViews({ type: "popup" });
      const { document, innerHeight } = popup;
      const scroller = document.scrollingElement;
      if (innerHeight > 600 || scroller.scrollHeight <= innerHeight) return null;
      scroller.scrollTop = scroller.scrollHeight;
      const header = document.querySelector(".app-header").getBoundingClientRect();
      const pairingKey = document.querySelector("#pairingKey").getBoundingClientRect();
      return header.top === 0 && pairingKey.height > 0 &&
        pairingKey.top >= header.bottom && pairingKey.bottom <= innerHeight ? innerHeight : null;
    }, undefined, { timeout: 5000, polling: 100 });
    console.log("GitHub-first MV3 smoke passed with ten synthetic Sends across two chats, background reopening, delayed confirmation after reload, Stop and Save before click, per-chat edit/reset, and keyboard and scroll checks for one, three and ten cards in a " +
      size.width + " × " + await expandedSize.jsonValue() + " toolbar popup.");
  } finally {
    if (context) await context.close();
    fs.rmSync(profile, { recursive: true, force: true });
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
