// DOM editing only. No scheduling, readiness policy, or Send.
export function createEditor(doc, selection = () => doc.defaultView.getSelection()) {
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
