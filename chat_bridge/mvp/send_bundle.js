/* Generated classic-script adapter of the frozen Send V1 modules. Do not hand-edit. */
(() => {
  "use strict";
// DOM editing only. No scheduling, readiness policy, or Send.
function createEditor(doc, selection = () => doc.defaultView.getSelection()) {
  const find = () => doc.querySelector('.ProseMirror[contenteditable="true"]');
  function replaceText(text) {
    const e = find();
    if (!e) return { found: false };
    e.focus();
    const range = doc.createRange();
    range.selectNodeContents(e);
    const selected = selection();
    selected.removeAllRanges();
    selected.addRange(range);
    const deleted = doc.execCommand("delete");
    const afterClear = find()?.innerText;
    const inserted = doc.execCommand("insertText", false, text);
    return { found: true, deleted, inserted, afterClear, afterInsert: find()?.innerText };
  }
  return { find, replaceText };
}

// Read-only DOM observations. No mutation or scheduling.
function createChatState(doc, editor) {
  const busy = () => !!doc.querySelector('form button[aria-label="Stop"]');
  const sendButton = () => editor.find()?.closest("form")?.querySelector(
    'button[type="submit"][aria-label="Send"]'
  );
  const observe = () => {
    const button = sendButton();
    return { busy: busy(), send: !!button, disabled: button?.disabled,
      empty: editor.find()?.innerText.trim() === "" };
  };
  return { busy, sendButton, observe };
}

// Exactly one click per invocation. No timer, retry, or editor mutation.
function sendOnce({ state }) {
  const button = state.sendButton();
  if (state.busy() || !button || button.disabled) return { status: "not_ready" };
  button.click();
  return { status: "clicked" };
}

// Candidate composition of the verified console experiment.
// Not loaded by the installed extension. No storage or Chrome alarms.

async function runFlow({ doc = document, text,
  sleep = ms => new Promise(resolve => setTimeout(resolve, ms)),
  log = () => {}, stillTarget = () => true }) {
  const editor = createEditor(doc);
  const state = createChatState(doc, editor);
  // Five checks, separated by 60 s, as in the exact console experiment.
  for (let i = 0; i < 5 && state.busy(); i++) {
    if (!stillTarget()) return { status: "route_changed" };
    log("BUSY");
    await sleep(60000);
  }
  if (!stillTarget()) return { status: "route_changed" };
  if (state.busy()) return { status: "busy" };

  const edited = editor.replaceText(text);
  if (!edited.found) return { status: "editor_not_found" };
  log("CLEAR", { length: edited.afterClear?.length, deleted: edited.deleted });
  log("INJECT", { length: edited.afterInsert?.length, inserted: edited.inserted });
  await sleep(2000);

  for (let i = 0; i < 5; i++) {
    if (!stillTarget()) return { status: "route_changed" };
    log("CHECK", state.observe());
    const result = sendOnce({ state });
    if (result.status === "clicked") {
      log("CLICK");
      await sleep(3000);
      const observation = state.observe();
      log("RESULT", observation);
      return { ...result, observation };
    }
    await sleep(60000);
  }
  return { status: "send_not_ready" };
}

  globalThis.LocalAgentFrozenSendV1 = Object.freeze({ runFlow });
})();
