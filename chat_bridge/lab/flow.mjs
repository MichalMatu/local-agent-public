// Candidate composition of the verified console experiment.
// Not loaded by the installed extension. No storage or Chrome alarms.
import { createEditor } from "./editor.mjs";
import { createChatState } from "./chat_state.mjs";
import { sendOnce } from "./send.mjs";

export async function runFlow({ doc = document, text,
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
