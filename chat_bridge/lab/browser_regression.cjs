"use strict";
// Offline Chromium: real contenteditable, execCommand and button events.
// This is not ChatGPT acceptance. All navigation is locally fulfilled.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { chromium } = require(process.env.LOCAL_AGENT_PLAYWRIGHT_MODULE || "playwright");
const baseline = fs.readFileSync(path.join(__dirname, "verified_console_flow.js"), "utf8");
const prompt = "LAB TEST - odpowiedz OK";
const modules = new Set(["editor.mjs", "chat_state.mjs", "send.mjs", "flow.mjs"]);
const html = '<!doctype html><meta charset="utf-8"><form><div class="ProseMirror" contenteditable="true"></div><button type="button" aria-label="Start Voice">Voice</button></form>';
(async () => {
  const browser = await chromium.launch({ headless: true });
  try {
    const page = await browser.newPage();
    await page.route("**/*", async route => {
      const url = new URL(route.request().url());
      if (url.origin !== "https://bridge-lab.invalid") return route.abort();
      const file = url.pathname.slice(1);
      if (modules.has(file)) return route.fulfill({ contentType: "text/javascript",
        body: fs.readFileSync(path.join(__dirname, file), "utf8") });
      if (url.pathname === "/") return route.fulfill({ contentType: "text/html", body: html });
      return route.abort();
    });
    for (const kind of ["console", "modules"]) {
      for (const scenario of ["empty", "existing", "busy", "unconfirmed", ...(kind === "modules" ? ["formatted"] : [])]) {
        await page.goto("https://bridge-lab.invalid/");
        await page.evaluate(scenario => {
          const editor = document.querySelector(".ProseMirror");
          const form = document.querySelector("form");
          const state = window.lab = { clicks: 0, waits: [], events: [], sent: [], busy: scenario === "busy" };
          if (scenario === "existing") editor.textContent = "old draft";
          function update() {
            const b = document.createElement("button");
            b.type = state.busy || !editor.innerText.trim() ? "button" : "submit";
            b.setAttribute("aria-label", state.busy ? "Stop" : b.type === "submit" ? "Send" : "Start Voice");
            form.querySelector("button")?.remove();
            form.append(b);
          }
          editor.addEventListener("input", () => { state.events.push(editor.innerText); update(); });
          form.addEventListener("submit", event => {
            event.preventDefault();
            state.clicks++;
            state.sent.push(editor.innerText);
            if (scenario !== "unconfirmed") { editor.textContent = ""; state.busy = true; update(); }
          });
          update();
          // Record original requested delays; virtualize only elapsed time.
          const native = window.setTimeout.bind(window);
          window.setTimeout = (fn, ms, ...args) => {
            state.waits.push(ms);
            return native(() => {
              if (scenario === "busy" && ms === 60000) { state.busy = false; update(); }
              if (scenario === "formatted" && ms === 2000) { editor.textContent = editor.innerText.replace(" - ", " – "); update(); }
              fn(...args);
            }, 25);
          };
        }, scenario);
        let outcome;
        if (kind === "console") await page.evaluate(baseline);
        else outcome = await page.evaluate(async text => {
          const { runFlow } = await import("/flow.mjs");
          return runFlow({ text });
        }, prompt);
        const state = await page.evaluate(() => window.lab);
        assert.equal(state.clicks, 1, kind + " " + scenario);
        assert.deepEqual(state.sent, [scenario === "formatted" ? prompt.replace(" - ", " – ") : prompt]);
        assert.deepEqual(state.waits, scenario === "busy" ? [60000, 2000, 3000] : [2000, 3000]);
        if (scenario === "existing") {
          const clearIndex = state.events.findIndex(value => value.trim() === "");
          const insertIndex = state.events.indexOf(prompt);
          assert.ok(clearIndex >= 0 && clearIndex < insertIndex,
            "native delete before insert; input events: " + JSON.stringify(state.events));
        }
        assert.ok(state.events.includes(prompt), "native editor input");
        if (outcome) {
          assert.equal(outcome.status, "clicked");
          assert.equal(outcome.observation.empty, scenario !== "unconfirmed");
        }
        console.log("PASS Chromium", kind, scenario);
      }
    }
    console.log("CHROMIUM_REGRESSION_PASS 9/9");
  } finally { await browser.close(); }
})().catch(err => { console.error(err); process.exitCode = 1; });
