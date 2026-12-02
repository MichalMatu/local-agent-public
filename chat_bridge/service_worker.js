/* GitHub-first Local Agent Chat Bridge.
 * Local Agent/Conversation Fabric owns GitHub admission and results;
 * this extension only creates children, injects prompts and posts transport ACKs.
 * No legacy DOM campaign manager or reply collector.
 * Optional Auto Wake is an isolated Chrome timer, never a task scheduler.
 */
importScripts(
  "github_fabric_dispatch_model.js",
  "worker_github_first_urls.js",
  "worker_spawn.js",
  "worker_github_first_local_bridge.js",
  "lab/multichat/registry.js",
  "lab/multichat/scheduler.js",
  "mvp/tab_adapter.js",
  "mvp/diagnostics/report.js",
  "mvp/diagnostics/service.js",
  "mvp/diagnostics/feedback.js",
  "mvp/diagnostics/listener.js",
  "mvp/diagnostics/tab_reader.js",
  "mvp/diagnostics/runtime_probe.js",
  "mvp/controller.js",
  "worker_github_first_events.js"
);
