// WBX-E3 / seam S8: board.js with project pane widgets against the stub DOM, fetch, xterm and WebSocket of
// pane_glue_env.mjs (no browser). It checks the glue only: the panel's "프로젝트" group, adding a pane widget (layout,
// socket, hello), the Ctrl-d double press and the host's plain input, input_refused / reset / notice messages, the
// buttons and their dialogs and CSRF calls, covers, × that only hides, focus moves and the narrow list. The rules
// are in board_pane.test.mjs. Real rendering, IME and two browsers: headless Chrome and S7.
import test from "node:test";
import assert from "node:assert/strict";
import { env, element, terminals, sockets, timers, storageData, mediaListeners, setNarrow, clock, settle } from "./pane_glue_env.mjs";

const UA = "0b1f6c1e-2f4a-4c38-9a54-3f1c2d7e8a90";
const UB = "7c2d9f10-1111-4222-8333-444455556666";
const A1 = "a-00000000000a";
const paneView = (project, name, pane, over = {}) => ({
  id: `${project}:${pane}`, kind: "pane", project_id: project, project_name: name, pane, name: `${name} · ${pane}`, state: "idle",
  size: [30, 100], ui_attached: false, input_owner: pane === "host" ? "manager" : "user", automation_hold: null, command: null,
  actions: [], clients: 0, busy: false, ...over,
});
const projectOf = (id, name, power, over = {}) => ({
  project_id: id, name, power, panes: ["manager", "worker", "host"].map((pane) => paneView(id, name, pane, power === "on" ? {} : { state: "off", message: "프로젝트 backend가 꺼져 있습니다. 프로젝트를 켜면 pane이 보입니다." })), ...over,
});
env.board = {
  board: { state: "ok" }, options: { agent_limit: 4, shell_limit: 10, agent_range: [1, 8], shell_range: [1, 32] },
  terminals: [{ id: A1, kind: "agent", name: "agent-1", state: "running", detail: null, exit_status: null, clients: 0, busy: false }],
  projects: [projectOf(UA, "실험 A", "on"), projectOf(UB, "<b>꺼진</b>", "off")],
};
await import("../../../src/workbench/hub/web/static/board.js");
await settle();

const workspace = element("board-workspace");
const widgetEls = () => workspace.children.filter((child) => child.classes.has("board-widget"));
const widgetOf = (id) => widgetEls().find((el) => el.dataset.terminal === id);
const part = (el, cls) => el.find((node) => node.classes.has(cls))[0];
const buttons = (el) => el.find((node) => node.tagName === "BUTTON");
const button = (el, action) => el.find((node) => node.tagName === "BUTTON" && node.dataset.action === action)[0];
const json = (socket) => socket.sent.filter((item) => typeof item === "string").map((item) => JSON.parse(item));
const binary = (socket) => socket.sent.filter((item) => typeof item !== "string").map((item) => new TextDecoder().decode(item));
const message = (socket, body) => socket.onmessage({ data: JSON.stringify(body) });
const socketOf = (id) => sockets.filter((socket) => socket.url.endsWith(`/${encodeURIComponent(id)}`)).at(-1);
const groups = () => element("board-projects").children;
const groupOf = (id) => groups().find((row) => row.dataset.project === id);
const addButton = (id) => element("board-projects").find((node) => node.tagName === "BUTTON" && node.dataset.add === id)[0];
const noteOf = (id) => part(widgetOf(id), "widget-note").textContent;
const calls = () => env.fetches.filter((call) => call.path.startsWith("/api/board/panes/"));
const attach = (id, over = {}) => {
  const socket = socketOf(id);
  socket.onopen();
  message(socket, { t: "attached", v: 2, terminal: paneView(id.split(":")[0], id.startsWith(UA) ? "실험 A" : "x", id.split(":")[1], { state: "running", clients: 1, ...over }), size: [30, 100], clients: over.clients ?? 1, heartbeat: 10 });
  return socket;
};
const typeInto = (id, text) => {
  widgetTerm(id).handlers.data(text);
  return socketOf(id);
};
const widgetTerm = (id) => terminals.find((term) => term.host && widgetOf(id) && widgetOf(id).find((node) => node === term.host).length > 0);

test("the panel has a 프로젝트 group per project: the name as text, the power, and add buttons for manager, worker and host", () => {
  assert.deepEqual(groups().map((row) => row.dataset.project), [UA, UB]);
  assert.equal(part(groupOf(UB), "panel-name").textContent, "<b>꺼진</b>", "a name is text, never markup");
  assert.equal(part(groupOf(UA), "panel-state").textContent, "켜짐");
  assert.equal(part(groupOf(UB), "panel-state").textContent, "꺼짐");
  assert.deepEqual(groupOf(UA).find((node) => node.dataset.add).map((node) => node.textContent), ["manager", "worker", "host"]);
  assert.equal(widgetEls().length, 1, "no pane widget until the owner adds one; only the Board agent is auto placed");
  assert.deepEqual(env.fetches[1].body, { visible: [A1] });
});

test("adding host: a widget titled '<project> · host', placed on the grid, saved in this browser's layout, one socket, the v2 hello", () => {
  addButton(`${UA}:host`).fire("click");
  const el = widgetOf(`${UA}:host`);
  assert.ok(el, "the widget exists");
  assert.equal(part(el, "widget-name").textContent, "실험 A · host");
  assert.equal(el.styleProps.get("grid-column"), "7 / span 6");
  assert.ok(JSON.parse(storageData["wb.board.layout"]).widgets[`${UA}:host`].visible);
  const socket = socketOf(`${UA}:host`);
  assert.equal(socket.url, `ws://127.0.0.1:8780/ws/board/${UA}%3Ahost`);
  socket.onopen();
  assert.deepEqual(json(socket)[0], { t: "hello", v: 2, csrf: "csrf-from-meta", size: [30, 100] });
  assert.equal(env.fetches.filter((call) => call.path === "/api/board/open").length, 1, "adding a pane widget does not call /api/board/open");
});

test("adding it again only focuses the widget; a hidden one is shown by the same button", () => {
  const before = widgetEls().length;
  const term = widgetTerm(`${UA}:host`);
  const focused = term.focused;
  addButton(`${UA}:host`).fire("click");
  assert.equal(widgetEls().length, before);
  assert.equal(term.focused, focused + 1);
});

test("the attached message fills in the state, the input owner, the clients and the TUI size note", () => {
  const socket = attach(`${UA}:host`, { input_owner: "manager", clients: 3, ui_attached: true, actions: ["takeover_request", "kill"] });
  const el = widgetOf(`${UA}:host`);
  assert.equal(part(el, "widget-status").textContent.startsWith("실행 중 · 입력: manager"), true);
  assert.equal(part(el, "widget-others").textContent, "다른 화면 2개 연결됨");
  assert.equal(part(el, "widget-size").textContent, "TUI가 크기를 정함");
  assert.equal(part(el, "widget-cover").hidden, true);
  assert.deepEqual(buttons(el).filter((node) => node.dataset.action).map((node) => [node.dataset.action, node.textContent, node.disabled]), [
    ["takeover_request", "인수 요청", false], ["takeover_confirm", "인수 확인", true], ["handoff", "넘기기", true], ["stop", "명령 중지", true],
    ["kill", "강제 종료", false], ["restart", "재시작", true]]);
  assert.equal(socket.closed, false);
});

test("host input is sent as typed, Ctrl-d included", () => {
  const socket = typeInto(`${UA}:host`, "ls\r\x04");
  assert.deepEqual(binary(socket), ["ls\r\x04"]);
});

test("a manager widget holds the first Ctrl-d with the notice and sends the second within 2 s; any other key drops the hold", () => {
  addButton(`${UA}:manager`).fire("click");
  const socket = attach(`${UA}:manager`);
  typeInto(`${UA}:manager`, "\x04");
  assert.deepEqual(binary(socket), [], "the first Ctrl-d is not sent");
  assert.equal(noteOf(`${UA}:manager`), "Ctrl-d는 OMP를 종료할 수 있습니다 — 2초 안에 Ctrl-d를 한 번 더 누르면 전달");
  clock.now += 1500;
  typeInto(`${UA}:manager`, "\x04");
  assert.deepEqual(binary(socket), ["\x04"]);
  assert.equal(noteOf(`${UA}:manager`), "", "the notice ends once the second press is delivered");
  typeInto(`${UA}:manager`, "\x04");
  typeInto(`${UA}:manager`, "x");
  assert.deepEqual(binary(socket), ["\x04", "x"], "the key after a held Ctrl-d goes through and the held one is gone");
  assert.equal(noteOf(`${UA}:manager`), "");
});

test("the notice and the hold end after 2 s; moving focus to another widget drops a held Ctrl-d", () => {
  const socket = socketOf(`${UA}:manager`);
  typeInto(`${UA}:manager`, "\x04");
  assert.notEqual(noteOf(`${UA}:manager`), "");
  const expiry = [...timersWith(2000)];
  assert.ok(expiry.length >= 1, "a 2 s timer ends the notice");
  for (const timer of expiry) timer.callback();
  assert.equal(noteOf(`${UA}:manager`), "");
  clock.now += 100;
  typeInto(`${UA}:manager`, "\x04");
  widgetOf(`${UA}:host`).fire("focusin");
  clock.now += 100;
  const before = binary(socket).length;
  typeInto(`${UA}:manager`, "\x04");
  assert.equal(binary(socket).length, before, "a Ctrl-d after a focus move is a first press again");
  widgetOf(`${UA}:manager`).fire("focusout", { relatedTarget: null });
  clock.now += 100;
  typeInto(`${UA}:manager`, "\x04");
  assert.equal(binary(socket).length, before, "leaving the widget drops the hold too");
});

function* timersWith(ms) { for (const timer of timers.values()) if (timer.ms === ms) yield timer; }

test("input_refused shows the Hub's sentence in the widget without a dialog; reset clears the xterm", () => {
  const socket = socketOf(`${UA}:host`);
  message(socket, { t: "input_refused", reason: "input_owner_manager", detail: "host terminal의 입력 주인이 manager입니다. 인수 요청·확인 뒤에 입력할 수 있습니다." });
  assert.equal(noteOf(`${UA}:host`), "host terminal의 입력 주인이 manager입니다. 인수 요청·확인 뒤에 입력할 수 있습니다.");
  assert.equal(element("board-confirm").open, false);
  const term = widgetTerm(`${UA}:host`);
  const resets = term.resets;
  message(socket, { t: "reset" });
  assert.equal(term.resets, resets + 1);
});

test("a state message updates the buttons: 인수 요청 posts to the pane action API with the CSRF header and tells the result", async () => {
  const socket = socketOf(`${UA}:host`);
  message(socket, { t: "state", terminal: paneView(UA, "실험 A", "host", { state: "running", actions: ["takeover_request", "kill"], clients: 1 }) });
  env.replies.push(() => ({ ok: true, pane: { input_owner: "manager", actions: ["takeover_confirm"] } }));
  button(widgetOf(`${UA}:host`), "takeover_request").fire("click");
  await settle();
  const [call] = calls();
  assert.deepEqual([call.method, call.path, call.body], ["POST", `/api/board/panes/${UA}%3Ahost/takeover_request`, {}]);
  assert.equal(call.options.headers["X-CSRF-Token"], "csrf-from-meta");
  assert.equal(noteOf(`${UA}:host`), "인수 요청됨 — 인수 확인을 누르세요");
});

test("a refused action shows the Hub's sentence with the backend reason; a 504 says the outcome is unknown", async () => {
  env.replies.push(() => ({ status: 409, ok: false, reason: "backend_refused", detail: "프로젝트 backend가 요청을 거절했습니다.", backend_reason: "takeover_held" }));
  button(widgetOf(`${UA}:host`), "takeover_request").fire("click");
  await settle();
  assert.equal(noteOf(`${UA}:host`), "프로젝트 backend가 요청을 거절했습니다. (자동 작업이 진행 중이라 인수할 수 없습니다)");
  env.replies.push(() => ({ status: 504, ok: false, reason: "backend_timeout", detail: "결과를 알 수 없음 — pane 상태를 확인하세요." }));
  button(widgetOf(`${UA}:host`), "takeover_request").fire("click");
  await settle();
  assert.equal(noteOf(`${UA}:host`), "결과를 알 수 없음 — pane 상태를 확인하세요.");
  assert.equal(calls().length, 3, "a timeout is not sent again by itself");
});

test("명령 중지 asks first with the command and its owner, cancel sends nothing, OK sends the shown command id, and the notice tells the end", async () => {
  const socket = socketOf(`${UA}:host`);
  const command = { command_id: "c-9", label: "python train.py", owner: "manager", state: "running" };
  message(socket, { t: "state", terminal: paneView(UA, "실험 A", "host", { state: "running", actions: ["stop", "kill"], command }) });
  const before = calls().length;
  button(widgetOf(`${UA}:host`), "stop").fire("click");
  await settle();
  assert.equal(element("board-confirm").open, true);
  assert.equal(element("board-confirm-text").textContent, "python train.py(manager 명령)을 중지합니다. SIGINT 뒤 끝나지 않으면 SIGTERM, SIGKILL로 이어집니다");
  element("board-confirm-cancel").fire("click");
  await settle();
  assert.equal(calls().length, before, "cancel sends nothing");
  env.replies.push(() => ({ status: 202, ok: true, command_id: "c-9", stop: { status: "stopping" } }));
  button(widgetOf(`${UA}:host`), "stop").fire("click");
  await settle();
  element("board-confirm-ok").fire("click");
  await settle();
  const last = calls().at(-1);
  assert.deepEqual([last.path, last.body], [`/api/board/panes/${UA}%3Ahost/stop`, { confirm: true, command_id: "c-9" }]);
  assert.equal(noteOf(`${UA}:host`).startsWith("명령 중지 중…"), true);
  message(socket, { t: "notice", action: "stop", command_id: "c-9", stop: { status: "exited", exit_code: 130, signal_name: "SIGINT" } });
  assert.equal(noteOf(`${UA}:host`), "명령 중지됨 — 종료 코드 130 (SIGINT)");
});

test("강제 종료 asks with its own sentence before the request", async () => {
  button(widgetOf(`${UA}:host`), "kill").fire("click");
  await settle();
  assert.equal(element("board-confirm-text").textContent, "host terminal과 그 안의 process를 바로 끝냅니다. 실행 중인 manager 명령은 결과를 알 수 없게 됩니다");
  const before = calls().length;
  env.replies.push(() => ({ ok: true, pane: {} }));
  element("board-confirm-ok").fire("click");
  await settle();
  assert.deepEqual([calls().length, calls().at(-1).path, calls().at(-1).body], [before + 1, `/api/board/panes/${UA}%3Ahost/kill`, { confirm: true }]);
});

test("an exited pane offers 재시작 only; it posts with an empty body and no dialog", async () => {
  const socket = socketOf(`${UA}:manager`);
  message(socket, { t: "state", terminal: paneView(UA, "실험 A", "manager", { state: "exited", exit_status: 0, actions: ["restart"] }) });
  const el = widgetOf(`${UA}:manager`);
  assert.equal(part(el, "widget-status").textContent.startsWith("종료됨 (종료 코드 0)"), true);
  assert.deepEqual(buttons(el).filter((node) => node.dataset.action && !node.disabled).map((node) => node.dataset.action), ["restart"]);
  env.replies.push(() => ({ ok: true, pane: {} }));
  button(el, "restart").fire("click");
  await settle();
  assert.deepEqual([calls().at(-1).path, calls().at(-1).body], [`/api/board/panes/${UA}%3Amanager/restart`, {}]);
  assert.equal(element("board-confirm").open, false, "no dialog for a restart");
});

test("a project that is off covers the widget with the message and a link to its project page", () => {
  addButton(`${UB}:worker`).fire("click");
  const el = widgetOf(`${UB}:worker`);
  const cover = part(el, "widget-cover");
  assert.equal(cover.hidden, false);
  assert.equal(part(el, "cover-text").textContent, "프로젝트 backend가 꺼져 있습니다. 프로젝트를 켜면 pane이 보입니다.");
  const link = part(el, "cover-link");
  assert.equal(link.attrs.href, `/projects/${UB}`);
  assert.equal(link.hidden, false);
  assert.equal(part(el, "widget-name").textContent, "<b>꺼진</b> · worker");
});

test("× on a pane widget only hides it in this browser: no pane action, the socket is released, the layout entry stays hidden", () => {
  const before = env.fetches.length;
  part(widgetOf(`${UA}:host`), "widget-close").fire("click");
  assert.equal(widgetOf(`${UA}:host`), undefined);
  assert.equal(env.fetches.length, before, "no request at all");
  assert.ok(json(socketOf(`${UA}:host`)).some((item) => item.t === "release"));
  assert.equal(JSON.parse(storageData["wb.board.layout"]).widgets[`${UA}:host`].visible, false);
  const row = element("board-projects").find((node) => node.dataset.pane === `${UA}:host`)[0];
  assert.equal(buttonText(row), "보이기");
  row.find((node) => node.tagName === "BUTTON")[0].fire("click");
  assert.ok(widgetOf(`${UA}:host`), "the row shows it again");
});
const buttonText = (row) => row.find((node) => node.tagName === "BUTTON")[0].textContent;

test("on a narrow screen the pane widgets are in the choose list and one is shown at a time", () => {
  setNarrow(true);
  for (const handler of mediaListeners) handler();
  const rows = element("board-projects").find((node) => node.dataset.pane);
  assert.ok(rows.length >= 3);
  assert.equal(rows.filter((row) => buttonText(row) === "보는 중").length, 0, "the Board agent is the one shown");
  assert.equal(widgetEls().length, 1);
  const other = rows.find((row) => buttonText(row) === "보기");
  other.find((node) => node.tagName === "BUTTON")[0].fire("click");
  assert.equal(widgetEls().length, 1);
  assert.equal(widgetEls()[0].dataset.terminal, other.dataset.pane);
  setNarrow(false);
  for (const handler of mediaListeners) handler();
});

test("배치 초기화 keeps the shown pane widgets", () => {
  element("board-reset-layout").fire("click");
  const saved = JSON.parse(storageData["wb.board.layout"]).widgets;
  assert.ok(saved[A1].visible);
  assert.ok(Object.keys(saved).some((id) => id.includes(":")), "pane widgets are still in the layout");
});
