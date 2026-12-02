// Exact operator-tested DevTools experiment, 2026-11-25.
// Use only in a dedicated chat, with Auto Wake stopped and no attachments.
(async () => {
  const prompt = "LAB TEST - odpowiedz OK";
  const sleep = ms => new Promise(r => setTimeout(r, ms));

  const editor = () => document.querySelector(
    '.ProseMirror[contenteditable="true"]'
  );

  const busy = () => !!document.querySelector(
    'form button[aria-label="Stop"]'
  );

  for (let i = 0; i < 5 && busy(); i++) {
    console.log("BUSY - czekam 60 sekund");
    await sleep(60000);
  }

  if (busy()) return console.warn("BUSY");

  const e = editor();
  if (!e) return console.error("EDITOR_NOT_FOUND");

  e.focus();
  const range = document.createRange();
  range.selectNodeContents(e);
  const selection = window.getSelection();
  selection.removeAllRanges();
  selection.addRange(range);

  document.execCommand("delete");
  console.log("CLEAR", editor()?.innerText);

  document.execCommand("insertText", false, prompt);
  console.log("INJECT", editor()?.innerText);

  await sleep(2000);

  for (let i = 0; i < 5; i++) {
    const live = editor();
    const b = live?.closest("form")?.querySelector(
      'button[type="submit"][aria-label="Send"]'
    );

    console.log("CHECK", {
      busy: busy(),
      send: !!b,
      disabled: b?.disabled
    });

    if (!busy() && b && !b.disabled) {
      if (live.innerText.trim() !== prompt)
        return console.error("TEXT_MISMATCH");

      b.click();
      console.log("CLICK");

      await sleep(3000);
      console.log("RESULT", {
        empty: editor()?.innerText.trim() === "",
        generating: busy()
      });
      return;
    }

    await sleep(60000);
  }

  console.warn("SEND_NOT_READY");
})();
