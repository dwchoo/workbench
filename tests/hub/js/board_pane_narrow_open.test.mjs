// WBX-E3 / seam S8: a narrow screen (375 px) opened with /board#open=<project id>. The fragment's selection is applied
// before the first widget is made: no Board agent widget is created and disposed again (a terminal disposed before
// xterm rendered it throws in xterm's Viewport.syncScrollArea).
import test from "node:test";
import assert from "node:assert/strict";
import { env, element, terminals, sockets, storageData, setNarrow, settle } from "./pane_glue_env.mjs";

const UA = "0b1f6c1e-2f4a-4c38-9a54-3f1c2d7e8a90";
const A1 = "a-00000000000a";
const paneView = (pane) => ({
  id: `${UA}:${pane}`, kind: "pane", project_id: UA, project_name: "실험 A", pane, name: `실험 A · ${pane}`, state: "idle", size: [30, 100],
  ui_attached: false, input_owner: "user", automation_hold: null, command: null, actions: [], clients: 0, busy: false,
});
env.board = {
  board: { state: "ok" }, options: { agent_limit: 4, shell_limit: 10, agent_range: [1, 8], shell_range: [1, 32] },
  terminals: [{ id: A1, kind: "agent", name: "agent-1", state: "running", detail: null, exit_status: null, clients: 0, busy: false }],
  projects: [{ project_id: UA, name: "실험 A", power: "on", panes: ["manager", "worker", "host"].map(paneView) }],
};
setNarrow(true);
globalThis.location.hash = `#open=${UA}`;
await import("../../../src/workbench/hub/web/static/board.js");
await settle();

const workspace = element("board-workspace");
const widgetIds = () => workspace.children.filter((child) => child.classes.has("board-widget")).map((el) => el.dataset.terminal);

test("only the project's manager widget is ever made on a narrow screen: no widget is disposed", () => {
  assert.deepEqual(widgetIds(), [`${UA}:manager`]);
  assert.equal(terminals.length, 1, "one xterm in all");
  assert.deepEqual(terminals.filter((term) => term.disposed), []);
  assert.deepEqual(sockets.map((socket) => socket.url), [`ws://127.0.0.1:8780/ws/board/${UA}%3Amanager`]);
});

test("the three widgets are in this browser's layout, manager is chosen and focused, the fragment is gone", () => {
  const saved = JSON.parse(storageData["wb.board.layout"]).widgets;
  for (const pane of ["manager", "worker", "host"]) assert.equal(saved[`${UA}:${pane}`].visible, true, pane);
  assert.equal(storageData["wb.board.narrow"], `${UA}:manager`);
  assert.equal(terminals[0].focused >= 1, true);
  assert.equal(globalThis.location.hash, "");
  assert.deepEqual(globalThis.history.replaced, ["/board"]);
});

test("the Hub is asked to open no Board terminal for the pane widget on screen", () => {
  assert.deepEqual(env.fetches.find((call) => call.path === "/api/board/open").body, { visible: [] });
});
