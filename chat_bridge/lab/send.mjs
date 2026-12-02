// Exactly one click per invocation. No timer, retry, or editor mutation.
export function sendOnce({ state }) {
  const button = state.sendButton();
  if (state.busy() || !button || button.disabled) return { status: "not_ready" };
  button.click();
  return { status: "clicked" };
}
