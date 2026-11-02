// WBX-E3 / seam S8: first open of /board with a layout stored in this browser that holds pane widgets, and with the
// fragment #open=<project id> of the project page's "작업 공간에서 열기" link: the stored pane widgets of listed projects
// come back, those of a removed project are dropped, the Hub is asked to open Board terminals only, the fragment
// adds the project's three widgets and focuses manager, and the fragment is cleared. board.js runs once per process.
import test from "node:test";
import assert from "node:assert/strict";
import { env, element, sockets, storageData, settle } from "./pane_glue_env.mjs";

const UA = "0b1f6c1e-2f4a-4c38-9a54-3f1c2d7e8a90";
const UB = "7c2d9f10-1111-4222-8333-444455556666";
const UGONE = "99999999-aaaa-4bbb-8ccc-dddddddddddd";
const A1 = "a-00000000000a";
const paneView = (project, name, pane) => ({
  id: `${project}:${pane}`, kind: "pane", project_id: project, project_name: name, pane, name: `${name} · ${pane}`, state: "idle",
  size: [30, 100], ui_attached: false, input_owner: "user", automation_hold: null, command: null, actions: [], clients: 0, busy: false,
});
const projectOf = (id, name) => ({ project_id: id, name, power: "on", panes: ["manager", "worker", "host"].map((pane) => paneView(id, name, pane)) });
env.board = {
  board: { state: "ok" }, options: { agent_limit: 4, shell_limit: 10, agent_range: [1, 8], shell_range: [1, 32] },
  terminals: [{ id: A1, kind: "agent", name: "agent-1", state: "running", detail: null, exit_status: null, clients: 0, busy: false }],
  projects: [projectOf(UA, "실험 A"), projectOf(UB, "실험 B")],
};
storageData["wb.board.layout"] = JSON.stringify({ v: 1, widgets: {
  [A1]: { x: 0, y: 0, w: 6, h: 10, visible: true },
  [`${UA}:host`]: { x: 6, y: 0, w: 6, h: 10, visible: true },
  [`${UGONE}:host`]: { x: 0, y: 10, w: 6, h: 10, visible: true },
} });
globalThis.location.hash = `#open=${UB}`;
await import("../../../src/workbench/hub/web/static/board.js");
await settle();

const workspace = element("board-workspace");
const widgetIds = () => workspace.children.filter((child) => child.classes.has("board-widget")).map((el) => el.dataset.terminal);

test("the stored pane widgets of listed projects come back; one of a removed project is dropped; no pane widget is auto added", () => {
  assert.ok(widgetIds().includes(`${UA}:host`));
  assert.ok(!widgetIds().includes(`${UGONE}:host`));
  assert.ok(!widgetIds().includes(`${UA}:manager`));
});

test("the Hub is asked to open Board terminals only, never a pane id", () => {
  const open = env.fetches.find((call) => call.path === "/api/board/open");
  assert.deepEqual(open.body, { visible: [A1] });
});

test("#open=<project id> adds the project's manager, worker and host, focuses manager and clears the fragment", () => {
  for (const pane of ["manager", "worker", "host"]) assert.ok(widgetIds().includes(`${UB}:${pane}`), pane);
  const managerEl = workspace.children.find((child) => child.dataset && child.dataset.terminal === `${UB}:manager`);
  assert.equal(managerEl.classes.has("is-focused"), true, "manager has the focus");
  assert.equal(workspace.children.filter((child) => child.classes && child.classes.has("is-focused")).length, 1);
  assert.equal(sockets.filter((socket) => socket.url.endsWith(`${UB}%3Amanager`)).length, 1);
  assert.deepEqual(globalThis.history.replaced, ["/board"]);
  assert.equal(globalThis.location.hash, "");
  const saved = JSON.parse(storageData["wb.board.layout"]).widgets;
  for (const pane of ["manager", "worker", "host"]) assert.equal(saved[`${UB}:${pane}`].visible, true, "kept in this browser's layout");
  assert.ok(!(`${UGONE}:host` in saved));
});
