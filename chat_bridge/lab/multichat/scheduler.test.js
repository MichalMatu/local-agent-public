"use strict";
const { test } = require("node:test");
const assert = require("node:assert/strict");
const { create } = require("./registry.js");
const { createScheduler } = require("./scheduler.js");
const a = "https://chatgpt.com/c/a", b = "https://chatgpt.com/c/b";
function fixture(deliver = async () => ({ status: "clicked" }), seed = {}) {
  const data = structuredClone(seed);
  let time = 1000000, serial = 0, deadline = null;
  const writeFaults = [], alarmFaults = [];
  const storage = { get: async keys => structuredClone(Object.fromEntries(keys.filter(k => Object.hasOwn(data,k)).map(k => [k,data[k]]))),
    set: async patch => {
      const fault = writeFaults.shift();
      if (fault === "before") throw Error("write_before_commit");
      Object.assign(data, structuredClone(patch));
      if (fault === "after") throw Error("write_ack_lost");
    } };
  const canonical = url => /^https:\/\/chatgpt\.com\/c\/[\w-]+$/.test(url) ? url : "";
  const registry = create(storage, canonical);
  const checkAlarm = () => { if (alarmFaults.shift()) throw Error("alarm_failed"); };
  const make = () => createScheduler({ registry, canonical, now: () => time, id: () => "id-" + ++serial,
    alarm: { arm: async at => { checkAlarm(); deadline = at; }, clear: async () => { checkAlarm(); deadline = null; } }, deliver });
  const scheduler = make();
  return { scheduler, make, data, consumeAlarm: () => { deadline = null; },
    failWrites: (...faults) => writeFaults.push(...faults), failAlarms: (...faults) => alarmFaults.push(...faults), now: () => time, advance: ms => { time += ms; }, deadline: () => deadline,
    add: (url, minutes=2) => scheduler.add({ conversationUrl:url, prompt: url, intervalMinutes:minutes }),
    start: url => scheduler.change(url,"start"), list: () => scheduler.list() };
}
test("two independent deadlines, no early dispatch, per-chat prompt", async () => {
  const calls = [], h = fixture(async req => { calls.push(req); return { status:"clicked" }; });
  await h.add(a); await h.add(b,5); await h.start(a); await h.start(b);
  assert.equal(h.deadline(),h.now()+120000);
  await h.scheduler.onAlarm(); assert.equal(calls.length,0);
  h.advance(120000); await h.scheduler.onAlarm();
  assert.deepEqual(calls.map(x=>[x.conversationUrl,x.text]),[[a,a]]);
  assert.equal(h.deadline(),h.now()+120000);
  h.advance(120000); await h.scheduler.onAlarm();
  h.advance(60000); await h.scheduler.onAlarm();
  assert.deepEqual(calls.map(x=>x.conversationUrl),[a,a,b]);
});
test("due chats run independently; overlapping alarm cannot double dispatch",async()=>{
  let release, entered; const gate=new Promise(r=>release=r), started=new Promise(r=>entered=r);
  const calls=[]; const h=fixture(async req=>{calls.push(req.conversationUrl);if(req.conversationUrl===a){entered();await gate;}return {status:"clicked"};});
  await h.add(a);await h.add(b);await h.start(a);await h.start(b);h.advance(120000);
  const pending=h.scheduler.onAlarm();await started;
  await h.scheduler.onAlarm();assert.deepEqual(calls,[a,b]);
  release();await pending;assert.equal((await h.list()).every(s=>s.lastStatus==="clicked"),true);
});
test("busy defers one chat by sixty seconds, other chat retains own interval",async()=>{
  const h=fixture(async req=>req.conversationUrl===a?{status:"busy",clicked:false}:{status:"clicked"});
  await h.add(a);await h.add(b);await h.start(a);await h.start(b);h.advance(120000);await h.scheduler.onAlarm();
  const [x,y]=await h.list();assert.equal(x.nextWakeAt,h.now()+60000);assert.equal(y.nextWakeAt,h.now()+120000);
});
test("unknown result never retries immediately or claims delivery",async()=>{
  let calls=0;const h=fixture(async()=>{calls++;throw Error("lost");});
  await h.add(a);await h.start(a);h.advance(120000);await h.scheduler.onAlarm();await h.scheduler.onAlarm();
  const [s]=await h.list();assert.equal(calls,1);assert.equal(s.lastStatus,"delivery_unknown");assert.equal(s.nextWakeAt,h.now()+120000);
});
test("stop in-flight invalidates token and cannot be undone by late result",async()=>{
  let release,enter;const gate=new Promise(r=>release=r),started=new Promise(r=>enter=r);
  const h=fixture(async req=>{enter();await gate;assert.equal(await req.stillCurrent(),false);return {status:"route_changed"};});
  await h.add(a);await h.start(a);h.advance(120000);const p=h.scheduler.onAlarm();await started;
  await h.scheduler.change(a,"stop");release();await p;
  const [s]=await h.list();assert.equal(s.enabled,false);assert.equal(s.lastStatus,"stopped");assert.equal(h.deadline(),null);
});
test("editing one schedule leaves another unchanged",async()=>{
  const h=fixture();await h.add(a);await h.add(b);await h.start(a);await h.start(b);
  const before=(await h.list())[1];await h.scheduler.change(a,"update",{prompt:"new",intervalMinutes:5});
  const [x,y]=await h.list();assert.equal(x.prompt,"new");assert.equal(x.nextWakeAt,h.now()+300000);assert.deepEqual(y,before);
  await h.scheduler.change(a,"remove");assert.deepEqual(await h.list(),[before]);
});
test("restart skips missed slots and never replays reserved sending slot",async()=>{
  const h=fixture(undefined,{localAgentAutoWakeRegistryV2:{version:2,selectedUrl:a,schedules:{
    [a]:{conversationUrl:a,prompt:"A",intervalMinutes:2,enabled:true,nextWakeAt:1,lastStatus:"scheduled"},
    [b]:{conversationUrl:b,prompt:"B",intervalMinutes:2,enabled:true,nextWakeAt:null,lastStatus:"sending",attemptId:"old"}
  }}});
  await h.scheduler.initialize();const [x,y]=await h.list();assert.equal(x.nextWakeAt,h.now()+120000);assert.equal(y.enabled,false);assert.equal(y.lastStatus,"delivery_unknown");
});
test("invalid settings are rejected; duplicate add does not replace",async()=>{
  const h=fixture();await assert.rejects(h.add(a,1),/invalid_settings/);await h.add(a);await h.add(a,5);
  assert.equal((await h.list())[0].intervalMinutes,2);
});

test("master pauses all schedules without erasing preferences, manual independent",async()=>{
 const calls=[];const h=fixture(async req=>{calls.push(req);return {status:"clicked"};});
 await h.add(a);await h.add(b,5);await h.start(a);await h.start(b);await h.scheduler.setMaster(false);
 assert.equal(h.deadline(),null);assert.equal((await h.list()).every(s=>s.enabled),true);
 h.advance(999999);await h.scheduler.onAlarm();assert.equal(calls.length,0);
 const manual=await h.scheduler.manual(a,"manual","test");await manual.completion;
 assert.equal(calls[0].text,"manual");assert.equal((await h.list())[0].prompt,a);assert.equal(h.deadline(),null);
 await h.scheduler.setMaster(true);assert.equal(h.deadline(),h.now()+120000);
});
test("Run now uses saved prompt and preserves deadline",async()=>{
 const calls=[];const h=fixture(async req=>{calls.push(req);return {status:"clicked"};});
 await h.add(a);await h.start(a);const deadline=h.deadline();
 const operation=await h.scheduler.manual(a,"ignored","run");await operation.completion;
 assert.equal(calls[0].text,a);assert.equal(h.deadline(),deadline);assert.equal((await h.scheduler.snapshot()).lastTest.status,"clicked");
});
test("manual in-flight blocks automatic dispatch for same chat",async()=>{
 let release,enter;const gate=new Promise(r=>release=r),started=new Promise(r=>enter=r);
 const calls=[];const h=fixture(async req=>{calls.push(req);enter();await gate;return {status:"clicked"};});
 await h.add(a);await h.start(a);const m=await h.scheduler.manual(a,"test","test");await started;
 await assert.rejects(h.scheduler.manual(a,"second"),/attempt_in_progress/);
 h.advance(120000);await h.scheduler.onAlarm();assert.equal(calls.length,1);
 release();await m.completion;
});
test("defaults are separate from existing settings",async()=>{
 const h=fixture();await h.add(a);const before=(await h.list())[0];
 await h.scheduler.setDefaults({intervalMinutes:7,prompt:"New default"});
 assert.deepEqual((await h.list())[0],before);assert.equal((await h.scheduler.snapshot()).defaults.intervalMinutes,7);
});

test("current manual lane excludes another manual target but not its scheduled slot", async () => {
  let release, entered;
  const gate = new Promise(r => release = r), started = new Promise(r => entered = r);
  const calls = [];
  const h = fixture(async req => {
    calls.push([req.kind, req.conversationUrl]);
    if (req.kind === "test") { entered(); await gate; }
    return { status: "clicked" };
  });
  await h.add(a); await h.add(b); await h.start(b);
  const manual = await h.scheduler.manual(a, "explicit test"); await started;
  try {
    await assert.rejects(h.scheduler.manual(b, "other manual"), /attempt_in_progress/);
    h.advance(120000); await h.scheduler.onAlarm();
    assert.deepEqual(calls, [["test", a], ["scheduled", b]]);
  } finally { release(); await manual.completion; }
  assert.equal((await h.scheduler.snapshot()).lastTest.conversationUrl, a);
});
test("current Stop affects only the schedule, not an admitted manual request", async () => {
  let release, entered, owns;
  const gate = new Promise(r => release = r), started = new Promise(r => entered = r);
  const h = fixture(async req => {
    owns = req.stillCurrent; entered(); await gate; return { status: "clicked" };
  });
  await h.add(a); await h.start(a);
  const manual = await h.scheduler.manual(a, "explicit test"); await started;
  try {
    await h.scheduler.change(a, "stop");
    assert.equal(await owns(), true);
    assert.equal(h.deadline(), null);
  } finally { release(); await manual.completion; }
  const [schedule] = await h.list();
  assert.equal(schedule.enabled, false);
  assert.equal(schedule.lastStatus, "stopped");
  assert.equal((await h.scheduler.snapshot()).lastTest.status, "clicked");
});

for (const fault of ["before", "after"]) {
  test("E02: reservation write failure " + fault + " commit skips batch without replay", async () => {
    const calls = [], h = fixture(async req => { calls.push(req.conversationUrl); return { status: "clicked" }; });
    await h.add(a); await h.add(b, 5); await h.start(a); await h.start(b);
    const future = (await h.list())[1];
    h.advance(120000); h.consumeAlarm(); h.failWrites(fault);
    await assert.rejects(h.scheduler.onAlarm(), fault === "before" ? /write_before_commit/ : /write_ack_lost/);
    const [x,y] = await h.list();
    assert.equal(x.enabled, true); assert.equal(x.lastStatus, "scheduled"); assert.equal(x.inFlight, false);
    assert.equal(x.nextWakeAt, h.now()+120000); assert.deepEqual(x.lastTrace, [{phase:"RESERVATION_FAILED",at:h.now()}]);
    assert.deepEqual(y, future); assert.equal(h.deadline(),x.nextWakeAt);
    await h.scheduler.onAlarm(); assert.deepEqual(calls, []);
    h.advance(120000); await h.scheduler.onAlarm(); await h.scheduler.onAlarm();
    assert.deepEqual(calls, [a]); assert.equal(h.deadline(),future.nextWakeAt);
    h.advance(60000); await h.scheduler.onAlarm(); assert.deepEqual(calls, [a,b]);
  });
}
test("E02: failed alarm clear releases all due reservations for next ordinary interval", async () => {
  const calls = [], h = fixture(async req => { calls.push(req.conversationUrl); return { status: "clicked" }; });
  await h.add(a); await h.add(b); await h.start(a); await h.start(b);
  h.advance(120000); h.consumeAlarm(); h.failAlarms(true);
  await assert.rejects(h.scheduler.onAlarm(), /alarm_failed/);
  assert.ok((await h.list()).every(x => x.enabled && !x.inFlight && x.lastStatus==="scheduled" && x.nextWakeAt===h.now()+120000));
  assert.equal(h.deadline(),h.now()+120000);
  await h.scheduler.onAlarm(); assert.deepEqual(calls,[]);
  h.advance(120000); await h.scheduler.onAlarm(); await h.scheduler.onAlarm();
  assert.deepEqual(calls,[a,b]);
});
test("E02: failed arm preserves future chat and unrelated manual flight", async () => {
  const c = "https://chatgpt.com/c/c", calls = [];
  let release, entered;
  const gate = new Promise(r=>release=r), started = new Promise(r=>entered=r);
  const h = fixture(async req => {
    calls.push(req.conversationUrl);
    if (req.kind==="test") { entered(); await gate; assert.equal(await req.stillCurrent(), true); }
    return {status:"clicked"};
  });
  await h.add(a); await h.add(b,5); await h.start(a); await h.start(b);
  const future = (await h.list())[1];
  const manual = await h.scheduler.manual(c,"manual"); await started;
  try {
    h.advance(120000); h.consumeAlarm(); h.failAlarms(true);
    await assert.rejects(h.scheduler.onAlarm(),/alarm_failed/);
    const [x,y] = await h.list(); assert.equal(x.lastStatus,"scheduled");
    assert.equal(x.nextWakeAt,h.now()+120000); assert.deepEqual(y,future);
    assert.equal((await h.scheduler.snapshot()).testInFlight,true);
    assert.equal(h.deadline(),x.nextWakeAt); await h.scheduler.onAlarm();
    assert.deepEqual(calls,[c]);
  } finally { release(); await manual.completion; }
  h.advance(120000); await h.scheduler.onAlarm(); assert.deepEqual(calls,[c,a]);
});
test("E02: failed recovery write leaves uncertainty for conservative restart", async () => {
  const calls=[], h=fixture(async req=>{calls.push(req.conversationUrl);return {status:"clicked"};});
  await h.add(a);await h.add(b,5);await h.start(a);await h.start(b);
  const future=(await h.list())[1];
  h.advance(120000);h.consumeAlarm();h.failWrites("after","before");
  await assert.rejects(h.scheduler.onAlarm(),/write_before_commit/);
  const [x]=await h.list();assert.equal(x.lastStatus,"sending");assert.equal(x.inFlight,false);
  assert.deepEqual(calls,[]);assert.equal(h.deadline(),null);
  const restarted=h.make();await restarted.initialize();
  const [u,v]=await restarted.list();assert.equal(u.enabled,false);assert.equal(u.lastStatus,"delivery_unknown");
  assert.deepEqual(v,future);assert.equal(h.deadline(),future.nextWakeAt);
  await restarted.onAlarm();assert.deepEqual(calls,[]);
  h.advance(180000);await restarted.onAlarm();assert.deepEqual(calls,[b]);
});
test("E02: failed recovery arm leaves next interval durable without replay", async () => {
  const calls=[],h=fixture(async req=>{calls.push(req.conversationUrl);return {status:"clicked"};});
  await h.add(a);await h.start(a);h.advance(120000);h.consumeAlarm();h.failAlarms(true,true);
  await assert.rejects(h.scheduler.onAlarm(),/alarm_failed/);
  const [x]=await h.list();assert.equal(x.lastStatus,"scheduled");assert.equal(x.nextWakeAt,h.now()+120000);
  assert.equal(x.inFlight,false);assert.equal(h.deadline(),null);assert.deepEqual(calls,[]);
  const restarted=h.make();await restarted.initialize();assert.equal(h.deadline(),x.nextWakeAt);
  await restarted.onAlarm();assert.deepEqual(calls,[]);
  h.advance(120000);await restarted.onAlarm();assert.deepEqual(calls,[a]);
});
