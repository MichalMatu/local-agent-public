"use strict";
// Independent scheduling core. Only the injected port can perform a delivery.
// Owns attempt status and receipts; no DOM, UI, Chrome globals or prompt injection.
function createScheduler({ registry, canonical, now = Date.now, id, alarm, deliver, defaultMaster = true }) {
  let queue = Promise.resolve();
  const flights = new Map();
  const master = r => typeof r.masterEnabled === "boolean" ? r.masterEnabled : defaultMaster;
  const serial = work => {
    const result = queue.then(work);
    queue = result.catch(() => {});
    return result;
  };
  const valid = s => s && canonical(s.conversationUrl) === s.conversationUrl &&
    !!s.conversationUrl && Number.isInteger(s.intervalMinutes) &&
    s.intervalMinutes >= 2 && s.intervalMinutes <= 1440 &&
    typeof s.prompt === "string" && !!s.prompt.trim() && s.prompt.length <= 1200;
  const interval = s => s.intervalMinutes * 60000;
  const current = (r, url) => registry.get(r, url);
  const arm = async r => {
    const due = registry.list(r).filter(s => master(r) && valid(s) && s.enabled === true &&
      Number.isFinite(s.nextWakeAt) && !flights.has(s.conversationUrl));
    const when = due.reduce((first, s) => Math.min(first, s.nextWakeAt), Infinity);
    if (Number.isFinite(when)) await alarm.arm(Math.max(now(), when));
    else await alarm.clear();
  };
  const save = async r => { await registry.write(r); await arm(r); };
  const read = () => registry.read({ initialize: true });
  const view = s => s && ({ conversationUrl: s.conversationUrl,
    conversationTitle: s.conversationTitle || "", prompt: s.prompt,
    intervalMinutes: s.intervalMinutes, enabled: s.enabled === true,
    nextWakeAt: s.nextWakeAt ?? null, lastStatus: s.lastStatus || "stopped",
    reopen: s.reopen === true, lastTrace: s.lastTrace || [],
    inFlight: flights.has(s.conversationUrl) });
  const list = () => serial(async () => registry.list(await read()).map(view));
  const snapshot = () => serial(async () => {
    const r = await read();
    return { masterEnabled: master(r), defaults: defaults(r), schedules: registry.list(r).map(view),
      lastTest: r.manual || null, testInFlight: r.manual?.status === "sending" && flights.has(r.manual.conversationUrl) };
  });
  const defaults = r => r.defaults || { intervalMinutes: 10, prompt: "Check the current task and GitHub results. Continue if safe; otherwise explain what needs my decision." };
  const setDefaults = settings => serial(async () => {
    const r = await read();
    if (!valid({ conversationUrl: "https://chatgpt.com/c/defaults", ...settings })) throw Error("invalid_settings");
    r.defaults = { intervalMinutes: settings.intervalMinutes, prompt: settings.prompt };
    await save(r);
    return r.defaults;
  });
  const setMaster = enabled => serial(async () => {
    const r = await read();
    if (master(r) === (enabled === true)) return master(r);
    r.masterEnabled = enabled === true;
    for (const s of registry.list(r)) if (s.enabled) {
      registry.put(r, { ...s, revision: id(), attemptId: "", nextWakeAt: r.masterEnabled ? now() + interval(s) : null,
        lastStatus: r.masterEnabled ? "scheduled" : "master_paused" });
    }
    await save(r);
    return r.masterEnabled;
  });

  async function initialize() {
    return serial(async () => {
      const r = await read();
      if (typeof r.masterEnabled !== "boolean") r.masterEnabled = defaultMaster;
      if (r.manual?.status === "sending" && !flights.has(r.manual.conversationUrl)) r.manual = { ...r.manual, status: "delivery_unknown" };
      for (const s of registry.list(r)) {
        if (flights.has(s.conversationUrl)) continue;
        // A previous worker may have died after reserving the slot. Never replay it.
        if (s.lastStatus === "sending" || (s.enabled && !valid(s))) {
          registry.put(r, { ...s, enabled: false, nextWakeAt: null,
            lastStatus: s.lastStatus === "sending" ? "delivery_unknown" : "invalid_configuration" });
        } else if (s.enabled === true && !master(r)) {
          registry.put(r, { ...s, nextWakeAt: null, lastStatus: "master_paused" });
        } else if (s.enabled === true && valid(s) &&
          (!Number.isFinite(s.nextWakeAt) || now() - s.nextWakeAt > interval(s))) {
          registry.put(r, { ...s, nextWakeAt: now() + interval(s) });
        }
      }
      await save(r);
      return registry.list(r).map(view);
    });
  }

  function add({ conversationUrl, conversationTitle = "", prompt, intervalMinutes }) {
    return serial(async () => {
      const r = await read();
      const existing = current(r, conversationUrl);
      if (existing) return view(existing);
      const s = { conversationUrl, conversationTitle, prompt, intervalMinutes,
        enabled: false, nextWakeAt: null, lastStatus: "stopped", revision: id(), attemptId: "", reopen: false };
      if (!valid(s)) throw Error("invalid_settings");
      registry.put(r, s, { select: true });
      await save(r);
      return view(s);
    });
  }

  function change(url, operation, settings) {
    return serial(async () => {
      const r = await read();
      const s = current(r, url);
      if (!s) throw Error("schedule_not_found");
      let next;
      if (operation === "remove") {
        await registry.remove(r, url);
        await arm(r);
        return null;
      }
      if (operation === "start") {
        if (flights.has(url)) throw Error("attempt_in_progress");
        if (!valid(s)) throw Error("invalid_settings");
        if (s.enabled && Number.isFinite(s.nextWakeAt)) return view(s);
        next = { ...s, enabled: true, nextWakeAt: master(r) ? now() + interval(s) : null,
          revision: id(), attemptId: "", lastStatus: master(r) ? "scheduled" : "master_paused" };
      } else if (operation === "stop") {
        next = { ...s, enabled: false, nextWakeAt: null,
          revision: id(), lastStatus: "stopped" };
      } else if (operation === "update") {
        next = { ...s, prompt: settings?.prompt, intervalMinutes: settings?.intervalMinutes, reopen: settings?.reopen === true };
        if (!valid(next)) throw Error("invalid_settings");
        next = { ...next, revision: id(), attemptId: "",
          nextWakeAt: next.enabled && master(r) ? now() + interval(next) : null,
          lastStatus: next.enabled ? master(r) ? "scheduled" : "master_paused" : "stopped" };
      } else throw Error("invalid_operation");
      registry.put(r, next);
      await save(r);
      return view(next);
    });
  }

  async function takeDue() {
    return serial(async () => {
      const r = await read(), work = [], time = now();
      if (!master(r)) { await arm(r); return work; }
      for (const s of registry.list(r)) {
        if (s.enabled !== true || !valid(s) || flights.has(s.conversationUrl) ||
          !Number.isFinite(s.nextWakeAt) || s.nextWakeAt > time) continue;
        if (time - s.nextWakeAt > interval(s)) {
          registry.put(r, { ...s, nextWakeAt: time + interval(s) });
          continue;
        }
        const attempt = { ...s, attemptId: id(), revision: s.revision || id(),
          lastStatus: "sending", nextWakeAt: null };
        registry.put(r, attempt);
        work.push({ original: s, attempt });
      }
      // Persist before delivery. No second reservation while the slot is in flight.
      try {
        await registry.write(r);
        for (const { attempt: s } of work) flights.set(s.conversationUrl, s.attemptId);
        await arm(r);
      } catch (error) {
        // This batch has not called deliver. Reconcile only its own reservations.
        for (const { attempt: s } of work) flights.delete(s.conversationUrl);
        const stored = await read();
        let changed = false;
        for (const { original, attempt } of work) {
          const latest = current(stored, attempt.conversationUrl);
          if (!master(stored) || !latest?.enabled || !valid(latest)) continue;
          const reserved = latest.revision === attempt.revision && latest.attemptId === attempt.attemptId &&
            latest.lastStatus === "sending" && latest.nextWakeAt === null;
          const unchanged = latest.revision === original.revision && latest.attemptId === original.attemptId &&
            latest.lastStatus === original.lastStatus && latest.nextWakeAt === original.nextWakeAt;
          if (!reserved && !unchanged) continue;
          registry.put(stored, { ...latest, attemptId: "", lastStatus: "scheduled",
            nextWakeAt: now() + interval(latest), lastTrace: [{ phase: "RESERVATION_FAILED", at: now() }] });
          changed = true;
        }
        if (changed) await registry.write(stored);
        await arm(stored);
        throw error;
      }
      return work.map(({ attempt }) => attempt);
    });
  }

  async function run(s) {
    const url = s.conversationUrl;
    const stillCurrent = async () => serial(async () => {
      const r = await read(), latest = current(r, url);
      return master(r) && !!latest && latest.enabled === true && latest.revision === s.revision &&
        latest.attemptId === s.attemptId && flights.get(url) === s.attemptId;
    });
    let outcome;
    try {
      outcome = await deliver({ conversationUrl: url, text: s.prompt.trim(), attemptId: s.attemptId, revision: s.revision, kind: "scheduled", reopen: s.reopen === true,
        stillCurrent });
    } catch (_) { outcome = { status: "delivery_unknown" }; }
    return serial(async () => {
      const r = await read(), latest = current(r, url);
      if (flights.get(url) === s.attemptId) flights.delete(url);
      if (latest?.revision === s.revision && latest.attemptId === s.attemptId) {
        // Busy is a deferral of this slot, not a replay after a click.
        const deferred = ["busy","chat_loading"].includes(outcome?.status) && outcome.clicked === false;
        const status = ["clicked", "busy", "not_ready", "route_changed",
          "text_mismatch", "delivery_unknown", "chat_loading", "chat_not_open", "chat_ambiguous", "attachment", "editor_not_found", "send_not_ready"].includes(outcome?.status) ?
          outcome.status : "delivery_unknown";
        registry.put(r, { ...latest, attemptId: "", lastStatus: status,
          lastTrace: Array.isArray(outcome?.trace) ? outcome.trace.slice(-24) : [],
          nextWakeAt: latest.enabled && master(r) ? now() + (deferred ? 60000 : interval(latest)) : null });
      }
      await save(r);
      return outcome;
    });
  }
  const onAlarm = async () => Promise.allSettled((await takeDue()).map(run));

  // Manual test and Run now share the same per-chat delivery lane as alarms.
  async function manual(url, text, kind = "test") {
    const request = await serial(async () => {
      const r = await read(), s = current(r, url);
      const prompt = kind === "run" ? s?.prompt : text;
      if (!valid({ conversationUrl: url, prompt, intervalMinutes: 2 })) throw Error("invalid_settings");
      if (flights.has(url) || (r.manual?.status === "sending" && flights.has(r.manual.conversationUrl))) throw Error("attempt_in_progress");
      const req = { conversationUrl: url, attemptId: id(), kind, status: "sending", at: now() };
      r.manual = req;
      await registry.write(r);
      flights.set(url, req.attemptId);
      return { ...req, text: prompt.trim() };
    });
    // Keep the operation detached from the short-lived popup.
    const completion = (async () => {
      let outcome;
      const stillCurrent = () => serial(async () => {
        const r = await read();
        return r.manual?.attemptId === request.attemptId && flights.get(url) === request.attemptId;
      });
      try { outcome = await deliver({ ...request, stillCurrent }); }
      catch (_) { outcome = { status: "delivery_unknown" }; }
      return serial(async () => {
        const r = await read();
        if (flights.get(url) === request.attemptId) flights.delete(url);
        if (r.manual?.attemptId === request.attemptId) r.manual = { conversationUrl: url, attemptId: request.attemptId,
          kind, status: outcome?.status || "delivery_unknown", at: now(), trace: Array.isArray(outcome?.trace) ? outcome.trace.slice(-24) : [] };
        await save(r);
        return outcome;
      });
    })();
    return { request, completion };
  }
  return Object.freeze({ initialize, list, snapshot, setMaster, setDefaults, add, change, onAlarm, manual });
}
if (typeof module !== "undefined" && module.exports) module.exports = { createScheduler };
else globalThis.LocalAgentMultiChatScheduler = { createScheduler };
