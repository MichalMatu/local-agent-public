/* Auto Wake schedule storage and one-way migration. The worker owns mutations. */
(function expose(root, factory) {
  "use strict";
  const api = factory();
  if (typeof module !== "undefined" && module.exports) module.exports = api;
  else root.LocalAgentAutoWakeRegistryV2 = api;
})(globalThis, function () {
  "use strict";
  const KEY = "localAgentAutoWakeRegistryV2";
  const LEGACY_KEY = "localAgentOptionalAutoWakeV1";
  const record = value => Boolean(value && typeof value === "object" && !Array.isArray(value));

  function create(storage, canonical) {
    const validUrl = url => Boolean(url && canonical(url) === url);
    const get = (registry, url = registry.selectedUrl) => {
      if (!validUrl(url)) return null;
      const entry = Object.hasOwn(registry.schedules, url) && registry.schedules[url];
      return record(entry) && entry.conversationUrl === url ? entry : null;
    };
    const list = registry => Object.keys(registry.schedules).map(url => get(registry, url)).filter(Boolean);

    function migrate(legacy) {
      const valid = record(legacy) && validUrl(legacy.conversationUrl) &&
        Number.isInteger(legacy.intervalMinutes) && legacy.intervalMinutes >= 2 && legacy.intervalMinutes <= 1440 &&
        typeof legacy.prompt === "string" && legacy.prompt.trim() && legacy.prompt.length <= 1200 &&
        typeof legacy.enabled === "boolean" && (!legacy.enabled || Number.isFinite(legacy.nextWakeAt));
      return { version: 2, selectedUrl: valid ? legacy.conversationUrl : "",
        schedules: valid ? { [legacy.conversationUrl]: legacy } : {}, invalidLegacy: legacy !== undefined && !valid };
    }

    async function read({ initialize = false } = {}) {
      const stored = await storage.get([KEY, LEGACY_KEY]);
      if (Object.hasOwn(stored, KEY)) {
        const registry = stored[KEY];
        if (!record(registry) || registry.version !== 2 || !record(registry.schedules) ||
            !(registry.selectedUrl === "" || validUrl(registry.selectedUrl))) throw Error("invalid_auto_wake_registry");
        return registry;
      }
      const legacy = stored[LEGACY_KEY];
      const registry = migrate(legacy);
      if (initialize) {
        const patch = { [KEY]: registry };
        if (record(legacy)) {
          // An older extension may read this key after rollback. Park its scheduler in the same write.
          patch[LEGACY_KEY] = { ...legacy, enabled: false, nextWakeAt: null,
            lastStatus: legacy.attemptId ? "stopped_reconciling" : "stopped" };
        }
        await storage.set(patch);
      }
      return registry;
    }

    function put(registry, state, { select = false } = {}) {
      const url = state.conversationUrl;
      if (!validUrl(url)) throw Error("invalid_auto_wake_schedule_url");
      registry.schedules[url] = state;
      if (select || !registry.selectedUrl) registry.selectedUrl = url;
    }

    async function write(registry) {
      await storage.set({ [KEY]: registry });
      return registry;
    }

    async function save(state, selection) {
      const registry = await read({ initialize: true });
      put(registry, state, selection);
      return write(registry);
    }

    async function remove(registry, url) {
      if (!get(registry, url)) return registry;
      delete registry.schedules[url];
      if (registry.selectedUrl === url) registry.selectedUrl = list(registry)[0]?.conversationUrl || "";
      return write(registry);
    }

    return Object.freeze({ read, get, list, put, write, save, remove });
  }

  return Object.freeze({ KEY, LEGACY_KEY, create });
});
