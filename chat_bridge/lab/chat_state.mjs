// Read-only DOM observations. No mutation or scheduling.
export function createChatState(doc, editor) {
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
