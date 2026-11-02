// WBX-E3 / seam S8: the first `GET /api/board` of a page answers `projects: null` (the Hub could not read its
// registry). The stored pane widgets of this browser must survive (a later save writes what the page holds), no pane
// widget is drawn without a view, and the next successful list brings them back; an empty list prunes them.
import test from "node:test";
import assert from "node:assert/strict";
import { env, element, storageData, timers, settle } from "./pane_glue_env.mjs";

const UA = "0b1f6c1e-2f4a-4c38-9a54-3f1c2d7e8a90";
const A1 = "a-00000000000a";
const paneView = (pane) => ({
  id: `${UA}:${pane}`, kind: "pane", project_id: UA, project_name: "실험 A", pane, name: `실험 A · ${pane}`, state: "idle", size: [30, 100],
  ui_attached: false, input_owner: "user", automation_hold: null, command: null, actions: [], clients: 0, busy: false,
});
const reply = (projects, more = {}) => ({
  board: { state: "ok" }, options: { agent_limit: 4, shell_limit: 10, agent_range: [1, 8], shell_range: [1, 32] },
  terminals: [{ id: A1, kind: "agent", name: "agent-1", state: "running", detail: null, exit_status: null, clients: 0, busy: false }],
  projects, ...more,
});
env.board = reply(null, { projects_error: "registry_unreadable" });
storageData["wb.board.layout"] = JSON.stringify({ v: 1, widgets: {
  [A1]: { x: 0, y: 0, w: 6, h: 10, visible: true }, [`${UA}:host`]: { x: 6, y: 0, w: 6, h: 10, visible: true },
} });
await import("../../../src/workbench/hub/web/static/board.js");
await settle();

const workspace = element("board-workspace");
const widgetIds = () => workspace.children.filter((child) => child.classes.has("board-widget")).map((el) => el.dataset.terminal);
const stored = () => JSON.parse(storageData["wb.board.layout"]).widgets;
const poll = async (answer) => {
  env.replies.push(() => ({ ok: true, ...answer }));
  [...timers.values()].filter((entry) => entry.ms === 5000).at(-1).callback();
  await settle();
};
const hideAgent = () => workspace.children.find((el) => el.dataset && el.dataset.terminal === A1).find((node) => node.classes.has("widget-hide"))[0].fire("click");

test("with the project list unknown no pane widget is drawn and a later save keeps the stored pane entry", () => {
  assert.deepEqual(widgetIds(), [A1]);
  hideAgent();
  assert.ok(`${UA}:host` in stored(), "the stored pane entry survives the save");
});

test("a successful list brings the stored pane widget back", async () => {
  await poll(reply([{ project_id: UA, name: "실험 A", power: "on", panes: ["manager", "worker", "host"].map(paneView) }]));
  assert.ok(widgetIds().includes(`${UA}:host`));
});

test("an empty list means no project is registered: the pane widget goes and the next save prunes its entry", async () => {
  await poll(reply([]));
  assert.ok(!widgetIds().includes(`${UA}:host`));
  element("board-reset-layout").fire("click"); // any save of this browser's layout
  assert.ok(!(`${UA}:host` in stored()));
});
