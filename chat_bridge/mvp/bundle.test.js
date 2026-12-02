"use strict";
const fs=require("node:fs"),path=require("node:path"),assert=require("node:assert/strict"),{test}=require("node:test");
test("classic Chrome bundle is generated exactly from frozen V1 source",()=>{
 const parts=["editor.mjs","chat_state.mjs","send.mjs","flow.mjs"].map(p=>fs.readFileSync(path.join(__dirname,"../lab",p),"utf8"));
 const expected="/* Generated classic-script adapter of the frozen Send V1 modules. Do not hand-edit. */\n(() => {\n  \"use strict\";\n"+parts.map(s=>s.replace(/^import .*;\n/gm,"").replace(/^export /gm,"")).join("\n")+"\n  globalThis.LocalAgentFrozenSendV1 = Object.freeze({ runFlow });\n})();\n";
 assert.equal(fs.readFileSync(path.join(__dirname,"send_bundle.js"),"utf8"),expected);
});
