// WBX-E3 independent adversarial verification (test_designer), seam S8. Expected values come from the contract, not
// from the worker's tests: web-board-ux SPEC s5 "트랙 E" (pane view `actions`, 입력 WBX-D61, 크기 WBX-D60, 화면 WBX-D64,
// 실패와 경계 WBX-D67, 보안 AC-47), the TUI's `_send_input` rule (ui/product/model.py) and ticket WBX-E3.
// Part 1 is pure (board-pane.js, board-layout.js). Part 2 drives board.js against the stub DOM, xterm, WebSocket,
// fetch and timers of pane_glue_env.mjs (stubs shared with the worker's glue test; the real browser is Chrome in
// test_web_pages_board_pane_independent.py). Part 2 boots board.js once, so its tests run in order.
import test from "node:test";
import assert from "node:assert/strict";
import * as Pane from "../../../src/workbench/hub/web/static/board-pane.js";
import * as Layout from "../../../src/workbench/hub/web/static/board-layout.js";
import { env, element, terminals, sockets, timers, storageData, windowListeners, mediaListeners, setNarrow, clock, settle } from "./pane_glue_env.mjs";

const UA = "0b1f6c1e-2f4a-4c38-9a54-3f1c2d7e8a90";
const UB = "7c2d9f10-1111-4222-8333-444455556666";
const UGONE = "99999999-aaaa-4bbb-8ccc-dddddddddddd";
const A1 = "a-00000000000a";
const NOTICE = "Ctrl-d는 OMP를 종료할 수 있습니다 — 2초 안에 Ctrl-d를 한 번 더 누르면 전달";
const bytes = (...values) => Uint8Array.from(values);
const ascii = (text) => Uint8Array.from([...text].map((c) => c.charCodeAt(0)));
const asArray = (value) => [...value];
const ESC4 = [0x1b, 0x04];

// ================================================================================================================
// Part 1: pure rules
// ================================================================================================================

// ---- Ctrl-d (WBX-D61) --------------------------------------------------------------------------------------------
test("Ctrl-d: the constants are the TUI's: the sentence and the 2 s window", () => {
  assert.equal(Pane.CTRL_D_NOTICE, NOTICE);
  assert.equal(Pane.CTRL_D_CONFIRM_MS, 2000);
});

test("Ctrl-d in manager and worker: the first is held and announced, nothing is sent", () => {
  for (const pane of ["manager", "worker"]) {
    const result = Pane.filterInput(Pane.newInput(), pane, bytes(4), 1000);
    assert.deepEqual(asArray(result.send), [], pane);
    assert.equal(result.notice, NOTICE, pane);
    assert.notEqual(result.state.held, null, pane);
  }
});

test("Ctrl-d: a second one inside 2 s (the boundary included, like the TUI's <=) is delivered; 1 ms later it is a new first", () => {
  const first = Pane.filterInput(Pane.newInput(), "manager", bytes(4), 1000);
  const second = Pane.filterInput(first.state, "manager", bytes(4), 3000);
  assert.deepEqual(asArray(second.send), [4]);
  assert.equal(second.state.held, null);
  assert.equal(second.clearNotice, true);
  const late = Pane.filterInput(first.state, "manager", bytes(4), 3001);
  assert.deepEqual(asArray(late.send), [], "too late: held again, not delivered");
  assert.equal(late.notice, NOTICE);
  const third = Pane.filterInput(second.state, "manager", bytes(4), 3100);
  assert.deepEqual(asArray(third.send), [], "after a delivery the next Ctrl-d is a first again");
});

test("Ctrl-d: any other key, a paste or a focus move drops the held one, and the other bytes still go", () => {
  const held = Pane.filterInput(Pane.newInput(), "manager", bytes(4), 1000).state;
  const key = Pane.filterInput(held, "manager", ascii("a"), 1100);
  assert.deepEqual(asArray(key.send), [0x61]);
  assert.equal(key.state.held, null);
  assert.equal(key.clearNotice, true);
  const paste = Pane.filterInput(held, "manager", ascii("hello world\r"), 1100);
  assert.deepEqual(asArray(paste.send), asArray(ascii("hello world\r")));
  assert.equal(Pane.filterInput(paste.state, "manager", bytes(4), 1200).send.length, 0, "the drop made the next Ctrl-d a first");
  const moved = Pane.cancelInput(held);
  assert.equal(moved.state.held, null);
  assert.equal(moved.clearNotice, true);
  assert.equal(Pane.filterInput(moved.state, "manager", bytes(4), 1300).send.length, 0);
  assert.equal(Pane.cancelInput(Pane.newInput()).clearNotice, false, "nothing held, nothing to clear");
});

test("Ctrl-d: ESC Ctrl-d is one key: held whole, delivered whole, never split", () => {
  const first = Pane.filterInput(Pane.newInput(), "worker", bytes(...ESC4), 1000);
  assert.deepEqual(asArray(first.send), [], "not even the ESC goes");
  const second = Pane.filterInput(first.state, "worker", bytes(...ESC4), 1500);
  assert.deepEqual(asArray(second.send), ESC4);
  const plain = Pane.filterInput(first.state, "worker", bytes(4), 1500);
  assert.deepEqual(asArray(plain.send), [4], "exactly the key pressed second is delivered");
  const mixed = Pane.filterInput(Pane.filterInput(Pane.newInput(), "worker", bytes(4), 1000).state, "worker", bytes(...ESC4), 1500);
  assert.deepEqual(asArray(mixed.send), ESC4);
});

test("Ctrl-d: several keys in one chunk follow the TUI loop", () => {
  const two = Pane.filterInput(Pane.newInput(), "manager", bytes(4, 4), 1000);
  assert.deepEqual(asArray(two.send), [4], "first held, second (same instant) delivered");
  const three = Pane.filterInput(Pane.newInput(), "manager", bytes(4, 4, 4), 1000);
  assert.deepEqual(asArray(three.send), [4]);
  assert.notEqual(three.state.held, null, "the third is a new first");
  const mixed = Pane.filterInput(Pane.newInput(), "manager", bytes(0x61, 4, 0x62), 1000);
  assert.deepEqual(asArray(mixed.send), [0x61, 0x62], "the byte after the held Ctrl-d cancels it and goes");
  assert.equal(mixed.state.held, null);
  const trailing = Pane.filterInput(Pane.newInput(), "manager", bytes(0x61, 4), 1000);
  assert.deepEqual(asArray(trailing.send), [0x61]);
  assert.notEqual(trailing.state.held, null);
});

test("Ctrl-d: a lone ESC is an ordinary key and cancels a held Ctrl-d", () => {
  const held = Pane.filterInput(Pane.newInput(), "manager", bytes(4), 1000).state;
  const esc = Pane.filterInput(held, "manager", bytes(0x1b), 1100);
  assert.deepEqual(asArray(esc.send), [0x1b]);
  assert.equal(esc.state.held, null);
});

test("host: every byte goes as typed, Ctrl-d included, never held and never announced", () => {
  let state = Pane.newInput();
  for (const input of [bytes(4), bytes(...ESC4), bytes(4, 4), bytes(0x61, 4, 0x62)]) {
    const result = Pane.filterInput(state, "host", input, 1000);
    assert.deepEqual(asArray(result.send), asArray(input));
    assert.equal(result.notice, null);
    assert.equal(result.state.held, null);
    state = result.state;
  }
});

test("Ctrl-d: the filter never mutates the state it is given and never aliases the input", () => {
  const state = Object.freeze({ held: 2500 });
  const input = bytes(4, 0x61);
  const result = Pane.filterInput(state, "manager", input, 2000);
  assert.deepEqual(state, { held: 2500 });
  assert.notEqual(result.send.buffer, input.buffer);
  const idle = Pane.expireInput(Object.freeze({ held: 2500 }), 2000);
  assert.equal(idle.clearNotice, false);
  assert.equal(Pane.expireInput({ held: 2500 }, 2501).clearNotice, true);
});

// ---- ids, buttons, dialogs --------------------------------------------------------------------------------------
test("pane ids: only <canonical lower-case UUID>:<manager|worker|host>", () => {
  assert.deepEqual(Pane.parsePaneId(`${UA}:host`), { projectId: UA, pane: "host" });
  for (const bad of [`${UA.toUpperCase()}:host`, `${UA}:shell`, `${UA}`, `${UA}:host:x`, `${UA}:host\n`, `${UA}:HOST`, A1, "", null, undefined, 7,
    `${UA.slice(0, -1)}:host`, `__proto__:host`, `${UA}: host`, ` ${UA}:host`]) {
    assert.equal(Pane.parsePaneId(bad), null, String(bad));
    assert.equal(Pane.isPaneId(bad), false);
  }
});

const hostView = (over = {}) => ({ id: `${UA}:host`, kind: "pane", project_id: UA, project_name: "실험", pane: "host", state: "running", actions: [], busy: false,
  command: null, input_owner: "manager", automation_hold: null, ui_attached: false, size: [30, 100], ...over });
const mgrView = (over = {}) => hostView({ id: `${UA}:manager`, pane: "manager", input_owner: "user", ...over });
const enabled = (view, pending = null) => Pane.buttonsFor(view, pending).filter((b) => b.enabled).map((b) => b.action);

test("buttons: only the actions the view lists are enabled; the host-only buttons exist for host only", () => {
  assert.deepEqual(enabled(hostView({ actions: ["takeover_request"] })), ["takeover_request"]);
  assert.deepEqual(enabled(hostView({ actions: ["takeover_confirm", "handoff", "kill"] })), ["takeover_confirm", "handoff", "kill"]);
  assert.deepEqual(enabled(hostView({ actions: [] })), []);
  assert.deepEqual(Pane.buttonsFor(mgrView({ actions: ["kill", "stop", "takeover_request", "handoff", "restart"] })).map((b) => b.action), ["restart"],
    "a manager/worker widget has no host button, whatever the view lists");
  assert.deepEqual(enabled(mgrView({ actions: ["kill", "stop", "takeover_request", "restart"] })), ["restart"]);
  assert.deepEqual(enabled(mgrView({ actions: ["restart"], state: "exited" })), ["restart"]);
  assert.deepEqual(enabled(hostView({ actions: ["kill"], busy: true })), [], "busy: nothing");
  assert.deepEqual(enabled(hostView({ actions: ["kill"] }), "kill"), [], "this page has an action in flight: nothing");
  assert.deepEqual(enabled(null), []);
  assert.equal(Pane.buttonsFor(hostView()).find((b) => b.action === "kill").danger, true);
});

test("actionPlan: kill is only host, asks first with the spec sentence, sends confirm:true", () => {
  const plan = Pane.actionPlan("kill", hostView({ actions: ["kill"] }));
  assert.deepEqual(plan.body, { confirm: true });
  assert.equal(plan.confirm, "host terminal과 그 안의 process를 바로 끝냅니다. 실행 중인 manager 명령은 결과를 알 수 없게 됩니다");
  assert.equal(Pane.actionPlan("kill", mgrView({ actions: ["kill"] })), null, "a manager widget never kills, even if the view lists it");
  assert.equal(Pane.actionPlan("kill", hostView({ actions: [] })), null);
  assert.equal(Pane.actionPlan("kill", hostView({ actions: ["kill"], busy: true })), null);
  assert.equal(Pane.actionPlan("rm -rf", hostView({ actions: ["rm -rf"] })), null);
  assert.equal(Pane.actionPlan("__proto__", hostView({ actions: ["__proto__"] })), null);
});

test("actionPlan: stop carries the command_id of the command the dialog shows, with its name and owner", () => {
  const view = hostView({ actions: ["stop"], command: { command_id: "c-1", label: "sleep 300", owner: "worker", state: "running" } });
  const plan = Pane.actionPlan("stop", view);
  assert.deepEqual(plan.body, { confirm: true, command_id: "c-1" });
  assert.equal(plan.confirm, "sleep 300(worker 명령)을 중지합니다. SIGINT 뒤 끝나지 않으면 SIGTERM, SIGKILL로 이어집니다");
  const newer = { ...view, command: { ...view.command, command_id: "c-2", label: "other" } };
  assert.deepEqual(plan.body, { confirm: true, command_id: "c-1" }, "a later view cannot change a plan already made");
  assert.equal(Pane.actionPlan("stop", newer).body.command_id, "c-2");
  assert.equal(Pane.actionPlan("stop", { ...view, actions: [] }), null, "no `stop` in actions (stopping): no plan");
  assert.equal(Pane.actionPlan("stop", { ...view, command: null }), null);
  assert.equal(Pane.actionPlan("stop", { ...view, command: { ...view.command, command_id: "" } }), null);
  assert.equal(Pane.actionPlan("stop", { ...view, command: { ...view.command, command_id: 7 } }), null);
  assert.equal(Pane.actionPlan("stop", mgrView({ actions: ["stop"], command: view.command })), null);
});

test("actionPlan: a hostile command name is plain text (controls become spaces, HTML stays text), clipped, owner kept", () => {
  const label = "<img src=x onerror=alert(1)>\u001b[31m\u0007" + "x".repeat(200);
  const plan = Pane.actionPlan("stop", hostView({ actions: ["stop"], command: { command_id: "c", label, owner: "manager", state: "running" } }));
  assert.equal(typeof plan.confirm, "string");
  assert.ok(!/[\u0000-\u001f\u007f]/.test(plan.confirm), "no control character reaches the dialog");
  assert.ok(plan.confirm.includes("<img src=x onerror=alert(1)>"), "kept as text");
  assert.ok(plan.confirm.length < 260, "clipped");
  assert.ok(plan.confirm.includes("(manager 명령)"), "the owner survives the clip");
});

test("actionPlan: the other buttons post an empty body without a dialog", () => {
  for (const action of ["takeover_request", "takeover_confirm", "handoff"]) {
    assert.deepEqual(Pane.actionPlan(action, hostView({ actions: [action] })), { action, body: {}, confirm: null }, action);
  }
  for (const pane of [mgrView, hostView]) assert.deepEqual(Pane.actionPlan("restart", pane({ actions: ["restart"] })), { action: "restart", body: {}, confirm: null });
});

// ---- results, refusals, notices -----------------------------------------------------------------------------------
test("outcomes: ok, a refusal's Korean text from the server, backend_refused with its reason, 504 as unknown", () => {
  assert.equal(Pane.actionOutcome("handoff", { ok: true, json: { ok: true } }).kind, "ok");
  assert.equal(Pane.actionOutcome("stop", { ok: true, json: {} }).kind, "pending", "a stop is accepted, the final result comes as a notice");
  const refused = Pane.actionOutcome("takeover_request", { ok: false, reason: "backend_refused", detail: "자동 작업이 진행 중입니다", json: { backend_reason: "takeover_held" } });
  assert.equal(refused.kind, "error");
  assert.ok(refused.text.startsWith("자동 작업이 진행 중입니다"));
  assert.ok(/[가-힣]/.test(refused.text.slice("자동 작업이 진행 중입니다".length)), "the backend reason is explained in Korean too");
  const timeout = Pane.actionOutcome("kill", { ok: false, reason: "backend_timeout", detail: "결과를 알 수 없음 — pane 상태를 확인하세요." });
  assert.equal(timeout.kind, "unknown");
  assert.ok(timeout.text.includes("결과를 알 수 없음"));
  assert.equal(Pane.actionOutcome("kill", { ok: false, reason: "backend_timeout", detail: null }).kind, "unknown", "without a detail the widget has its own sentence");
  assert.ok(Pane.actionOutcome("kill", { ok: false, reason: "backend_timeout", detail: null }).text.includes("결과를 알 수 없음"));
  for (const reason of ["backend_off", "backend_unreachable", "backend_too_old", "terminal_busy", "network", "bad_response", "weird"]) {
    const outcome = Pane.actionOutcome("restart", { ok: false, reason, detail: null });
    assert.equal(outcome.kind, "error", reason);
    assert.ok(outcome.text.length > 0, reason);
  }
  const html = Pane.actionOutcome("restart", { ok: false, reason: "x", detail: "<img onerror=1>" });
  assert.equal(html.text, "<img onerror=1>", "returned as text; the widget writes it with textContent");
});

test("stop notices: success only for an exited command; unknown/refused/error are never shown as success", () => {
  const n = (stop) => Pane.stopNotice({ t: "notice", action: "stop", command_id: "c", stop });
  assert.equal(n({ status: "exited", exit_code: 130, signal_name: "SIGINT" }).kind, "ok");
  assert.ok(n({ status: "exited", exit_code: 130, signal_name: "SIGINT" }).text.includes("130"));
  for (const status of ["unknown", "refused", "error", "not_found", "garbage"]) assert.notEqual(n({ status }).kind, "ok", status);
  assert.equal(n({ status: "stopping" }).kind, "pending");
  assert.equal(Pane.stopNotice({ t: "notice", action: "other" }), null);
  assert.equal(Pane.stopNotice(null), null);
  assert.doesNotThrow(() => Pane.stopNotice({ t: "notice", action: "stop", stop: null }));
  assert.doesNotThrow(() => Pane.stopNotice({ t: "notice", action: "stop" }));
});

test("input_refused: the Hub's fixed sentence, else the reason; always a bounded plain string", () => {
  assert.equal(Pane.refusedText({ reason: "host_shell_automation", detail: "자동 작업 중이라 입력할 수 없습니다" }), "자동 작업 중이라 입력할 수 없습니다");
  assert.ok(Pane.refusedText({ reason: "queue_full" }).includes("queue_full"));
  assert.ok(Pane.refusedText({}).length > 0);
  assert.ok(Pane.refusedText({ detail: "y".repeat(5000) }).length <= 201);
  assert.ok(Pane.refusedText(null).length > 0);
});

// ---- size (WBX-D60) --------------------------------------------------------------------------------------------------
test("size: smaller than the widget is letterboxed, bigger in any direction scrolls, equal fits", () => {
  assert.equal(Pane.sizeFit([30, 100], [30, 100]), "fit");
  assert.equal(Pane.sizeFit([20, 60], [30, 100]), "letterbox");
  assert.equal(Pane.sizeFit([40, 100], [30, 100]), "scroll");
  assert.equal(Pane.sizeFit([20, 120], [30, 100]), "scroll", "wider but shorter: it scrolls");
  assert.equal(Pane.sizeFit(null, [30, 100]), "fit");
  assert.equal(Pane.sizeFit([30, 100], null), "fit");
  assert.equal(Pane.sizeNote({ ui_attached: true }), "TUI가 크기를 정함");
  assert.equal(Pane.sizeNote({ ui_attached: false }), "");
  assert.equal(Pane.sizeNote(null), "");
});

// ---- covers and recovery -----------------------------------------------------------------------------------------
test("cover: off, unreachable, too_old, unavailable show the Hub's message and the project page link; running and idle show none", () => {
  const desc = { gone: false, action: null, connection: "" };
  for (const state of ["off", "unreachable", "too_old", "unavailable"]) {
    const cover = Pane.coverFor(mgrView({ state, message: "고정 문장 <b>x</b>" }), desc);
    assert.equal(cover.text, "고정 문장 <b>x</b>", state);
    assert.equal(cover.href, `/projects/${UA}`, state);
    assert.equal(cover.action, "link", state);
    const fallback = Pane.coverFor(mgrView({ state }), desc);
    assert.ok(/[가-힣]/.test(fallback.text), `${state}: its own sentence when the Hub sent no message`);
  }
  assert.equal(Pane.coverFor(mgrView({ state: "too_old" }), desc).text.includes("프로젝트를 끄고 다시 켜면"), true);
  assert.equal(Pane.coverFor(mgrView({ state: "running" }), desc), null, "recovery: the backend is back, the cover goes");
  assert.equal(Pane.coverFor(mgrView({ state: "exited" }), desc), null);
  assert.equal(Pane.coverFor(mgrView({ state: "idle" }), desc), null);
  assert.equal(Pane.coverFor(mgrView({ state: "connecting" }), desc).action, null);
  assert.equal(Pane.coverFor(mgrView({ state: "off" }), { gone: true, action: null, connection: "" }).href, null, "a gone project is not offered a link");
});

test("state text and dots: a state of the Hub's that this page does not know is shown, not crashed on", () => {
  assert.doesNotThrow(() => Pane.stateText(mgrView({ state: "brand_new" })));
  assert.equal(Pane.dotOf(mgrView({ state: "brand_new" })), "off");
  assert.equal(Pane.dotOf(mgrView({ state: "running" })), "on");
  assert.ok(Pane.stateText(hostView({ state: "running", input_owner: "user" })).includes("사용자"));
  assert.ok(Pane.stateText(hostView({ state: "running", automation_hold: "x" })).includes("자동 작업 보류"));
  assert.equal(Pane.stateText(mgrView({ state: "exited", exit_status: 3 })), "종료됨 (종료 코드 3)");
});

// ---- #open= ------------------------------------------------------------------------------------------------------
test("#open=: only a canonical lower-case UUID that the projects list names; every crafted form is rejected", () => {
  const projects = [{ project_id: UA }, { project_id: UB }];
  assert.equal(Pane.openRequest(`#open=${UA}`, projects), UA);
  assert.equal(Pane.openRequest(`open=${UA}`, projects), UA);
  for (const hash of [`#open=${UA.toUpperCase()}`, `#open=${UGONE}`, `#open=${UA}x`, `#open=${UA}\n`, `#open=${UA}&open=${UB}`, `#open=${UA}%00`, `#open=${UA} `,
    "#open=", "#open=__proto__", "#open=<img src=x>", `#open=${UA}:host`, `#OPEN=${UA}`, `#x=1&open=${UA}`, `##open=${UA}`, "", "#", `#open=${UA.slice(1)}`,
    `#open=../${UA}`, `#open=${encodeURIComponent("<script>")}`, null, undefined, 5]) {
    assert.equal(Pane.openRequest(hash, projects), null, String(hash));
  }
  assert.equal(Pane.openRequest(`#open=${UA}`, []), null, "no registered project: nothing");
  assert.equal(Pane.openRequest(`#open=${UA}`, null), null);
  assert.equal(Pane.openRequest(`#open=${UA}`, [{ project_id: UA.toUpperCase() }]), null);
});

// ---- panel groups ---------------------------------------------------------------------------------------------------
test("panel groups: a hostile project name is data, add ids are pane ids, a shown widget is marked", () => {
  const name = "<img src=x onerror=alert(1)>";
  const groups = Pane.projectGroups([{ project_id: UA, name, power: "on" }, { project_id: UB, name: "b", power: "weird" }],
    { widgets: { [`${UA}:host`]: { visible: true }, [`${UA}:worker`]: { visible: false } } });
  assert.equal(groups[0].name, name);
  assert.deepEqual(groups[0].adds.map((a) => a.id), [`${UA}:manager`, `${UA}:worker`, `${UA}:host`]);
  assert.deepEqual(groups[0].adds.map((a) => a.shown), [false, false, true]);
  assert.equal(groups[0].powerText, "켜짐");
  assert.equal(groups[1].powerText.length > 0, true);
  assert.deepEqual(Pane.projectGroups(null, { widgets: {} }), []);
  assert.deepEqual(Pane.projectGroups(undefined, { widgets: {} }), []);
});

// ---- layout ---------------------------------------------------------------------------------------------------------
const storage = (text) => ({ getItem: () => text, setItem() {} });
test("layout storage: pane ids are accepted, crafted ids and wrong shapes are dropped", () => {
  const text = JSON.stringify({ v: 1, widgets: {
    [`${UA}:host`]: { x: 0, y: 0, w: 6, h: 10, visible: true },
    [`${UA.toUpperCase()}:host`]: { x: 6, y: 0, w: 6, h: 10, visible: true },
    [`${UA}:shell`]: { x: 0, y: 10, w: 6, h: 10, visible: true },
    "__proto__:host": { x: 0, y: 20, w: 6, h: 10, visible: true },
    [`${UA}:host\n`]: { x: 0, y: 30, w: 6, h: 10, visible: true },
    [A1]: { x: 6, y: 10, w: 6, h: 10, visible: true },
  } });
  const loaded = Layout.loadLayout(storage(text));
  assert.deepEqual(Object.keys(loaded).sort(), [A1, `${UA}:host`].sort());
  assert.equal(Object.getPrototypeOf(loaded) === Object.prototype || Object.getPrototypeOf(loaded) === null, true);
});

test("reconcile: a stored pane widget of an existing project stays as it was, a gone project's is dropped, none is auto added", () => {
  const terminalsNow = [{ id: A1 }];
  const stored = { [A1]: { x: 0, y: 0, w: 6, h: 10, visible: true }, [`${UA}:host`]: { x: 6, y: 0, w: 6, h: 10, visible: false },
    [`${UGONE}:manager`]: { x: 0, y: 10, w: 6, h: 10, visible: true } };
  const out = Layout.reconcile(stored, terminalsNow, [], [`${UA}:manager`, `${UA}:worker`, `${UA}:host`]);
  assert.deepEqual(Object.keys(out).sort(), [A1, `${UA}:host`].sort());
  assert.equal(out[`${UA}:host`].visible, false, "hidden stays hidden");
  assert.ok(!(`${UA}:manager` in out), "a pane the owner did not add is not placed");
  const fresh = Layout.reconcile(null, terminalsNow, [], [`${UA}:manager`]);
  assert.deepEqual(Object.keys(fresh), [A1], "nothing stored: the auto placement has no pane widget");
  const rects = Object.values(Layout.reconcile({ ...stored, [`${UA}:host`]: { x: 0, y: 0, w: 6, h: 10, visible: true } }, terminalsNow, [], [`${UA}:host`])).filter((e) => e.visible);
  for (const a of rects) for (const b of rects) if (a !== b) assert.ok(!(a.x < b.x + b.w && b.x < a.x + a.w && a.y < b.y + b.h && b.y < a.y + a.h), "no overlap");
});

test("addPane: a new pane gets a free place and is shown; a shown one asks for focus; a hidden one is shown; a non-pane id changes nothing", () => {
  const base = { [A1]: { x: 0, y: 0, w: 6, h: 10, visible: true } };
  const added = Layout.addPane(base, `${UA}:manager`);
  assert.equal(added.widgets[`${UA}:manager`].visible, true);
  assert.equal(added.focus, false);
  const again = Layout.addPane(added.widgets, `${UA}:manager`);
  assert.equal(again.focus, true);
  assert.deepEqual(again.widgets, added.widgets);
  const hidden = Layout.addPane({ ...added.widgets, [`${UA}:manager`]: { ...added.widgets[`${UA}:manager`], visible: false } }, `${UA}:manager`);
  assert.equal(hidden.widgets[`${UA}:manager`].visible, true);
  for (const bad of [A1, "x", `${UA.toUpperCase()}:host`, "__proto__:host", `${UA}:shell`]) assert.equal(Layout.addPane(base, bad).widgets, base, bad);
  const [a, b] = [added.widgets[A1], added.widgets[`${UA}:manager`]];
  assert.ok(!(a.x < b.x + b.w && b.x < a.x + a.w && a.y < b.y + b.h && b.y < a.y + a.h), "placed without overlap");
});

// ================================================================================================================
// Part 2: board.js glue against the stub DOM (ordered; one boot)
// ================================================================================================================
const view = (project, name, pane, over = {}) => ({
  id: `${project}:${pane}`, kind: "pane", project_id: project, project_name: name, pane, name: `${name} · ${pane}`, state: "idle",
  size: [30, 100], ui_attached: false, input_owner: pane === "host" ? "manager" : "user", automation_hold: null, command: null, actions: [],
  clients: 0, busy: false, ...over,
});
const HOSTILE = "<img src=x onerror=globalThis.__pwned=1>";
const project = (id, name, power, over = {}) => ({
  project_id: id, name, power,
  panes: ["manager", "worker", "host"].map((pane) => view(id, name, pane, power === "on" ? {} : { state: "off", message: "꺼져 있습니다. <b>켜세요</b>" })), ...over,
});
const boardReply = (projects) => ({
  board: { state: "ok" }, options: { agent_limit: 4, shell_limit: 10, agent_range: [1, 8], shell_range: [1, 32] },
  terminals: [{ id: A1, kind: "agent", name: "agent-1", state: "running", detail: null, exit_status: null, clients: 0, busy: false }], projects,
});
env.board = boardReply([project(UA, HOSTILE, "on"), project(UB, "다른 프로젝트", "off")]);
storageData["wb.board.layout"] = JSON.stringify({ v: 1, widgets: {
  [A1]: { x: 0, y: 0, w: 6, h: 10, visible: true },
  [`${UA}:manager`]: { x: 6, y: 0, w: 6, h: 10, visible: true },
  [`${UGONE}:host`]: { x: 0, y: 10, w: 6, h: 10, visible: true },
  [`${UA.toUpperCase()}:host`]: { x: 0, y: 20, w: 6, h: 10, visible: true },
  [`${UA}:shell`]: { x: 6, y: 20, w: 6, h: 10, visible: true },
  "__proto__:host": { x: 0, y: 30, w: 6, h: 10, visible: true },
} });
globalThis.location.hash = `#open=${UA.toUpperCase()}`; // a crafted fragment on the first load
await import("../../../src/workbench/hub/web/static/board.js");
await settle();

const workspace = element("board-workspace");
const widgetEls = () => workspace.children.filter((child) => child.classes && child.classes.has("board-widget"));
const widgetIds = () => widgetEls().map((el) => el.dataset.terminal);
const widgetOf = (id) => widgetEls().find((el) => el.dataset.terminal === id);
const part = (el, cls) => el.find((node) => node.classes.has(cls))[0];
const button = (el, action) => el.find((node) => node.tagName === "BUTTON" && node.dataset.action === action)[0];
const socketOf = (id) => sockets.filter((socket) => socket.url.endsWith(`/${encodeURIComponent(id)}`)).at(-1);
const json = (socket) => socket.sent.filter((item) => typeof item === "string").map((item) => JSON.parse(item));
const binary = (socket) => socket.sent.filter((item) => typeof item !== "string").map((item) => [...item]);
const message = (socket, body) => socket.onmessage({ data: JSON.stringify(body) });
const addButton = (id) => element("board-projects").find((node) => node.tagName === "BUTTON" && node.dataset.add === id)[0];
const noteOf = (id) => part(widgetOf(id), "widget-note").textContent;
const termOf = (id) => terminals.find((term) => term.host && widgetOf(id) && widgetOf(id).find((node) => node === term.host).length > 0);
const paneCalls = () => env.fetches.filter((call) => call.path.startsWith("/api/board/panes/"));
const saved = () => JSON.parse(storageData["wb.board.layout"]).widgets;
const everyNode = () => [...workspace.find(() => true), ...element("board-panel").find(() => true), ...element("board-projects").find(() => true), ...element("board-notice").find(() => true)];
const attach = (id, over = {}, size = [30, 100]) => {
  const [projectId, pane] = id.split(":");
  const socket = socketOf(id);
  socket.onopen();
  message(socket, { t: "attached", v: 2, terminal: view(projectId, projectId === UA ? HOSTILE : "x", pane, { state: "running", clients: 1, ...over }), size, clients: 1, heartbeat: 10 });
  return socket;
};
const type = (id, text) => termOf(id).handlers.data(text);

test("boot: the stored pane widget of a listed project is back; a gone project, crafted ids and a wrong pane name are not; the crafted fragment opens nothing", () => {
  assert.deepEqual(widgetIds().sort(), [A1, `${UA}:manager`].sort());
  assert.deepEqual(env.fetches.find((call) => call.path === "/api/board/open").body, { visible: [A1] }, "the Hub is asked for Board terminals only");
  assert.ok(!sockets.some((socket) => /GONE|99999999|__proto__|%3Ashell/i.test(socket.url) && !socket.url.includes(UA)), "no socket for a crafted id");
  assert.equal(sockets.filter((s) => s.url.includes("ws/board/")).length, 2);
});

test("a hostile project name is text everywhere: widget title, panel, aria label; no element is made from it", () => {
  assert.equal(part(widgetOf(`${UA}:manager`), "widget-name").textContent, `${HOSTILE} · manager`);
  assert.equal(part(element("board-projects").children[0], "panel-name").textContent, HOSTILE);
  assert.equal(everyNode().filter((node) => node.tagName === "IMG").length, 0);
  assert.equal(globalThis.__pwned, undefined);
});

test("Ctrl-d in a manager widget: the first is held (no frame, the sentence in the widget), a second inside 2 s is sent, the sentence goes", () => {
  const socket = attach(`${UA}:manager`);
  const before = binary(socket).length;
  clock.now = 5_000_000;
  type(`${UA}:manager`, "\x04");
  assert.equal(binary(socket).length, before, "held: nothing sent");
  assert.equal(noteOf(`${UA}:manager`), NOTICE);
  clock.now += 1999;
  type(`${UA}:manager`, "\x04");
  assert.deepEqual(binary(socket).slice(before), [[4]]);
  assert.equal(noteOf(`${UA}:manager`), "", "the sentence ends with the delivery");
  clock.now += 10;
  type(`${UA}:manager`, "\x04");
  assert.equal(binary(socket).length, before + 1, "the next one is a first again");
  assert.equal(noteOf(`${UA}:manager`), NOTICE);
  clock.now += 2500; // the window is over
  type(`${UA}:manager`, "\x04");
  assert.equal(binary(socket).length, before + 1, "late: held again, not sent");
});

test("Ctrl-d: another key or a paste after a held one drops it and goes; the 2 s timer drops it too", () => {
  const socket = socketOf(`${UA}:manager`);
  clock.now += 10_000;
  const base = binary(socket).length;
  type(`${UA}:manager`, "\x04");
  type(`${UA}:manager`, "a");
  assert.deepEqual(binary(socket).slice(base), [[0x61]]);
  assert.equal(noteOf(`${UA}:manager`), "");
  clock.now += 100;
  type(`${UA}:manager`, "\x04");
  assert.equal(binary(socket).length, base + 1, "the earlier drop made this a first");
  type(`${UA}:manager`, "pasted text\r");
  assert.equal(binary(socket).length, base + 2, "a paste goes through and cancels");
  type(`${UA}:manager`, "\x04");
  assert.equal(binary(socket).length, base + 2);
  const timer = [...timers.entries()].find(([, entry]) => entry.ms === 2000 && entry.callback.toString().includes("cancelHeld"));
  assert.ok(timer, "a 2 s timer drops the hold");
  timer[1].callback();
  assert.equal(noteOf(`${UA}:manager`), "", "the sentence is gone with the hold");
  clock.now += 50;
  type(`${UA}:manager`, "\x04");
  assert.equal(binary(socket).length, base + 2, "after the timer the next Ctrl-d is a first again");
  type(`${UA}:manager`, "\x1b\x04"); // a second, in the window: the key pressed second goes, whole
  assert.deepEqual(binary(socket).slice(base + 2), [[0x1b, 4]]);
});

test("Ctrl-d: moving the focus to another widget drops the hold", () => {
  addButton(`${UA}:worker`).fire("click");
  attach(`${UA}:worker`);
  const socket = socketOf(`${UA}:manager`);
  clock.now += 10_000;
  const base = binary(socket).length;
  type(`${UA}:manager`, "\x04");
  assert.equal(noteOf(`${UA}:manager`), NOTICE);
  widgetOf(`${UA}:worker`).fire("pointerdown");
  assert.equal(noteOf(`${UA}:manager`), "", "focus moved: the sentence is gone");
  clock.now += 100;
  type(`${UA}:manager`, "\x04");
  assert.equal(binary(socket).length, base, "so this Ctrl-d is a first again");
  // the hold is per widget: a Ctrl-d in the worker does not complete the manager's
  type(`${UA}:worker`, "\x04");
  assert.equal(binary(socketOf(`${UA}:worker`)).length, 0);
  type(`${UA}:manager`, "\x04");
  assert.equal(binary(socket).length, base + 1, "the manager's own second one is delivered");
});

test("a host widget sends Ctrl-d at once, Ctrl-d Ctrl-d too, with no sentence", () => {
  addButton(`${UA}:host`).fire("click");
  const socket = attach(`${UA}:host`, { input_owner: "user" });
  type(`${UA}:host`, "\x04");
  type(`${UA}:host`, "\x1b\x04");
  assert.deepEqual(binary(socket), [[4], [0x1b, 4]]);
  assert.equal(noteOf(`${UA}:host`), "");
});

test("input_refused reaches only the widget that typed: the text is the Hub's, as text; the others stay silent", () => {
  const detail = "자동 작업 중이라 입력할 수 없습니다 <img src=x onerror=1>";
  message(socketOf(`${UA}:host`), { t: "input_refused", reason: "host_shell_automation", detail });
  assert.equal(noteOf(`${UA}:host`), detail);
  assert.equal(noteOf(`${UA}:manager`), "");
  assert.equal(noteOf(`${UA}:worker`), "");
  assert.equal(everyNode().filter((node) => node.tagName === "IMG").length, 0);
  assert.equal(part(widgetOf(`${UA}:host`), "widget-note").dataset.kind, "error");
  message(socketOf(`${UA}:manager`), { t: "input_refused", reason: "pane_unavailable" });
  assert.ok(noteOf(`${UA}:manager`).includes("pane_unavailable"));
  assert.equal(noteOf(`${UA}:worker`), "");
  assert.equal(element("board-notice").hidden, true, "no global toast for a pane refusal");
});

test("reset clears the terminal exactly once per message, only while attached", () => {
  const term = termOf(`${UA}:manager`);
  const before = term.resets;
  message(socketOf(`${UA}:manager`), { t: "reset" });
  assert.equal(term.resets, before + 1);
  message(socketOf(`${UA}:manager`), { t: "reset" });
  assert.equal(term.resets, before + 2);
  const worker = termOf(`${UA}:worker`);
  const base = worker.resets;
  // a not yet attached widget: open a fresh socket and reset before `attached`
  addButton(`${UB}:manager`).fire("click");
  const fresh = socketOf(`${UB}:manager`);
  fresh.onopen();
  const freshTerm = termOf(`${UB}:manager`);
  const resets = freshTerm.resets;
  message(fresh, { t: "reset" });
  assert.equal(freshTerm.resets, resets, "before attached, a reset does nothing");
  assert.equal(worker.resets, base, "another widget's terminal is untouched");
  message(fresh, { t: "attached", v: 2, terminal: view(UB, "다른 프로젝트", "manager", { state: "off", message: "꺼져 있습니다. <b>켜세요</b>" }), size: [30, 100], clients: 1, heartbeat: 10 });
  assert.equal(freshTerm.resets, resets + 1, "the attach itself clears once");
});

test("size: with a TUI attached the widget says so and never sends a resize in answer to a size, state or attached message", () => {
  const socket = socketOf(`${UA}:host`);
  const resizes = () => json(socket).filter((m) => m.t === "resize").length;
  const base = resizes();
  const el = widgetOf(`${UA}:host`);
  message(socket, { t: "state", terminal: view(UA, HOSTILE, "host", { state: "running", ui_attached: true, size: [40, 120], input_owner: "user" }) });
  assert.equal(part(el, "widget-size").textContent, "TUI가 크기를 정함");
  message(socket, { t: "size", rows: 40, cols: 120 });
  assert.equal(el.classes.has("fit-scroll"), true, "bigger than the widget: it scrolls");
  message(socket, { t: "size", rows: 10, cols: 50 });
  assert.equal(el.classes.has("fit-letterbox"), true, "smaller: letterbox");
  assert.equal(el.classes.has("fit-scroll"), false);
  message(socket, { t: "size", rows: 24, cols: 80 });
  message(socket, { t: "size", rows: 30, cols: 100 });
  assert.equal(el.classes.has("fit-letterbox") || el.classes.has("fit-scroll"), false, "the widget's own size: fit");
  assert.equal(resizes(), base, "no resize frame at all");
  assert.equal([...timers.values()].filter((t) => t.ms === 150).length, 0, "not even a debounced resize is scheduled");
  message(socket, { t: "state", terminal: view(UA, HOSTILE, "host", { state: "running", ui_attached: false, input_owner: "user" }) });
  assert.equal(part(el, "widget-size").textContent, "", "the TUI left: the note goes");
});

test("buttons follow `actions` only; a disabled button that is clicked anyway sends nothing; manager has no kill/stop", async () => {
  const socket = socketOf(`${UA}:host`);
  message(socket, { t: "state", terminal: view(UA, HOSTILE, "host", { state: "running", actions: ["takeover_request"], input_owner: "manager" }) });
  const el = widgetOf(`${UA}:host`);
  const live = () => el.find((node) => node.tagName === "BUTTON" && node.dataset.action && !node.disabled).map((node) => node.dataset.action);
  assert.deepEqual(live(), ["takeover_request"]);
  const before = paneCalls().length;
  button(el, "kill").fire("click");
  await settle();
  assert.equal(paneCalls().length, before, "a click on a button the view does not offer sends nothing");
  assert.equal(element("board-confirm").open, false);
  const manager = widgetOf(`${UA}:manager`);
  assert.equal(button(manager, "kill"), undefined);
  assert.equal(button(manager, "stop"), undefined);
  assert.equal(button(manager, "takeover_request"), undefined);
  assert.ok(button(manager, "restart"));
  assert.equal(button(manager, "restart").disabled, true, "alive: restart is off");
});

test("강제 종료: the dialog first; cancel sends nothing; ok sends one POST with the CSRF header and confirm:true", async () => {
  message(socketOf(`${UA}:host`), { t: "state", terminal: view(UA, HOSTILE, "host", { state: "running", actions: ["kill"], input_owner: "user" }) });
  const el = widgetOf(`${UA}:host`);
  assert.equal(button(el, "kill").disabled, false);
  const before = paneCalls().length;
  button(el, "kill").fire("click");
  await settle();
  assert.equal(element("board-confirm").open, true);
  assert.ok(element("board-confirm-text").textContent.includes("host terminal과 그 안의 process를 바로 끝냅니다"));
  assert.equal(paneCalls().length, before, "nothing is sent while the dialog is open");
  element("board-confirm-cancel").fire("click");
  await settle();
  assert.equal(paneCalls().length, before, "cancel: nothing");
  button(el, "kill").fire("click");
  await settle();
  env.replies.push(() => ({ ok: true, pane: view(UA, HOSTILE, "host", { state: "exited", actions: ["restart"] }) }));
  element("board-confirm-ok").fire("click");
  await settle();
  const posts = paneCalls().slice(before);
  assert.equal(posts.length, 1);
  assert.equal(posts[0].method, "POST");
  assert.equal(posts[0].path, `/api/board/panes/${UA}%3Ahost/kill`);
  assert.deepEqual(posts[0].body, { confirm: true });
  assert.equal(posts[0].options.headers["X-CSRF-Token"], "csrf-from-meta");
});

test("명령 중지: the body carries the command_id the dialog showed, even if the view changes while the dialog is open", async () => {
  const socket = socketOf(`${UA}:host`);
  const command = (id, label) => ({ command_id: id, label, owner: "worker", state: "running" });
  message(socket, { t: "state", terminal: view(UA, HOSTILE, "host", { state: "running", actions: ["stop"], input_owner: "user", command: command("c-1", "sleep 300") }) });
  const el = widgetOf(`${UA}:host`);
  const managerNote = noteOf(`${UA}:manager`);
  const before = paneCalls().length;
  button(el, "stop").fire("click");
  await settle();
  assert.equal(element("board-confirm-text").textContent, "sleep 300(worker 명령)을 중지합니다. SIGINT 뒤 끝나지 않으면 SIGTERM, SIGKILL로 이어집니다");
  message(socket, { t: "state", terminal: view(UA, HOSTILE, "host", { state: "running", actions: ["stop"], input_owner: "user", command: command("c-2", "newer") }) });
  env.replies.push(() => ({ status: 202, ok: true, command_id: "c-1", stop: { status: "stopping" } }));
  element("board-confirm-ok").fire("click");
  await settle();
  const post = paneCalls().slice(before);
  assert.equal(post.length, 1);
  assert.deepEqual(post[0].body, { confirm: true, command_id: "c-1" });
  assert.ok(noteOf(`${UA}:host`).includes("명령 중지 중"), "accepted: the final result comes later");
  message(socket, { t: "notice", action: "stop", command_id: "c-1", stop: { status: "unknown", reason: "x" } });
  assert.ok(noteOf(`${UA}:host`).includes("결과 불명"), "an unknown final result is never shown as success");
  assert.equal(noteOf(`${UA}:manager`), managerNote, "the manager's note is not touched by the host's result");
});

test("a 504 shows 'result unknown' in the widget and is not retried; a backend_refused reason is explained; both only in the sender's note", async () => {
  const socket = socketOf(`${UA}:host`);
  message(socket, { t: "state", terminal: view(UA, HOSTILE, "host", { state: "running", actions: ["takeover_request", "kill"], input_owner: "manager" }) });
  const el = widgetOf(`${UA}:host`);
  const [managerNote, workerNote] = [noteOf(`${UA}:manager`), noteOf(`${UA}:worker`)];
  const before = paneCalls().length;
  env.replies.push(() => ({ status: 504, ok: false, reason: "backend_timeout", detail: "결과를 알 수 없음 — pane 상태를 확인하세요." }));
  button(el, "takeover_request").fire("click");
  await settle();
  assert.equal(paneCalls().length, before + 1);
  assert.ok(noteOf(`${UA}:host`).includes("결과를 알 수 없음"));
  await settle();
  clock.now += 60_000;
  assert.equal(paneCalls().length, before + 1, "no automatic retry");
  env.replies.push(() => ({ status: 409, ok: false, reason: "backend_refused", backend_reason: "takeover_held", detail: "backend가 거절했습니다 <img src=x onerror=1>" }));
  button(el, "takeover_request").fire("click");
  await settle();
  assert.ok(noteOf(`${UA}:host`).startsWith("backend가 거절했습니다 <img src=x onerror=1>"));
  assert.ok(/[가-힣]/.test(noteOf(`${UA}:host`).split("<img src=x onerror=1>")[1]), "the backend reason in Korean");
  assert.equal(noteOf(`${UA}:manager`), managerNote);
  assert.equal(noteOf(`${UA}:worker`), workerNote);
  assert.equal(everyNode().filter((node) => node.tagName === "IMG").length, 0);
});

test("covers: off/unreachable/too_old/unavailable show the message and the project link (text only); a running state clears the cover", () => {
  const socket = socketOf(`${UB}:manager`);
  const el = widgetOf(`${UB}:manager`);
  for (const state of ["off", "unreachable", "too_old", "unavailable"]) {
    message(socket, { t: "state", terminal: view(UB, "다른 프로젝트", "manager", { state, message: `${state} <b>문장</b>` }) });
    assert.equal(part(el, "widget-cover").hidden, false, state);
    assert.equal(part(el, "cover-text").textContent, `${state} <b>문장</b>`, state);
    assert.equal(part(el, "cover-link").attrs.href, `/projects/${UB}`, state);
    assert.equal(part(el, "cover-link").hidden, false, state);
  }
  message(socket, { t: "state", terminal: view(UB, "다른 프로젝트", "manager", { state: "running" }) });
  assert.equal(part(el, "widget-cover").hidden, true, "recovery: the backend is back (the cover, link included, is hidden)");
  message(socket, { t: "state", terminal: view(UB, "다른 프로젝트", "manager", { state: "off", message: "다시 꺼짐" }) });
  assert.equal(part(el, "widget-cover").hidden, false, "and off again");
  assert.equal(everyNode().filter((node) => node.tagName === "B").length, 0);
});

test("×: a pane widget is only hidden: no request of any kind, nothing else changes, the socket is released", () => {
  const before = env.fetches.length;
  part(widgetOf(`${UA}:worker`), "widget-close").fire("click");
  assert.equal(env.fetches.length, before, "no request");
  assert.equal(widgetOf(`${UA}:worker`), undefined);
  assert.equal(saved()[`${UA}:worker`].visible, false);
  assert.ok(json(socketOf(`${UA}:worker`)).some((m) => m.t === "release"));
  assert.ok(widgetOf(`${UA}:manager`) && widgetOf(`${UA}:host`), "the others stay");
});

test("#open=: a registered id adds exactly its three widgets once and clears the fragment; crafted fragments change nothing", () => {
  const count = () => widgetIds().filter((id) => id.startsWith(`${UB}:`)).length;
  const before = widgetIds().slice().sort();
  for (const crafted of [`#open=${UB.toUpperCase()}`, `#open=${UGONE}`, `#open=${UB}x`, `#open=${UB}\n`, "#open=__proto__", "#open=<img src=x>", `#open=${UB}&open=${UA}`]) {
    globalThis.location.hash = crafted;
    windowListeners.hashchange();
    assert.equal(count() <= 1, true, crafted);
    assert.deepEqual(widgetIds().filter((id) => !id.startsWith(`${UB}:`)).sort(), before.filter((id) => !id.startsWith(`${UB}:`)).sort(), crafted);
  }
  const already = count();
  for (const pane of ["worker", "host"]) assert.ok(!widgetIds().includes(`${UB}:${pane}`) || already > 0);
  globalThis.history.replaced.length = 0;
  globalThis.location.hash = `#open=${UB}`;
  windowListeners.hashchange();
  assert.equal(count(), 3);
  assert.deepEqual(widgetIds().filter((id) => id.startsWith(`${UB}:`)).sort(), ["manager", "worker", "host"].map((p) => `${UB}:${p}`).sort());
  assert.equal(globalThis.location.hash, "");
  windowListeners.hashchange();
  windowListeners.hashchange();
  assert.equal(count(), 3, "doing it again adds nothing");
  assert.equal(widgetEls().filter((el) => el.classes.has("is-focused")).map((el) => el.dataset.terminal).join(), `${UB}:manager`);
  assert.equal(new Set(widgetIds()).size, widgetIds().length, "no duplicated widget");
  for (const pane of ["manager", "worker", "host"]) assert.equal(saved()[`${UB}:${pane}`].visible, true);
  assert.ok(saved()[`${UGONE}:host`] === undefined, "a gone project's entry never comes back");
});

test("narrow screen: pane widgets are in the choose list, one widget shows at a time, and a pane row switches to it", () => {
  setNarrow(true);
  for (const handler of mediaListeners) handler();
  assert.equal(widgetEls().length, 1);
  const rows = element("board-projects").find((node) => node.dataset.pane);
  assert.ok(rows.length >= 3, "the pane widgets of this browser are listed");
  const labels = rows.map((row) => row.find((node) => node.tagName === "BUTTON")[0].textContent);
  assert.ok(labels.every((label) => label === "보기" || label === "보는 중"), labels.join());
  const target = rows.find((row) => row.find((node) => node.tagName === "BUTTON")[0].textContent === "보기");
  target.find((node) => node.tagName === "BUTTON")[0].fire("click");
  assert.deepEqual(widgetIds(), [target.dataset.pane]);
  setNarrow(false);
  for (const handler of mediaListeners) handler();
});

test("decided contract: `projects: null` (+ `projects_error`, the Hub could not read its registry) must not wipe the stored pane entries", async () => {
  const ids = Object.keys(saved()).filter((id) => id.includes(":"));
  assert.ok(ids.length >= 3, "precondition: pane entries are stored");
  const poll = [...timers.entries()].filter(([, entry]) => entry.ms === 5000).at(-1);
  assert.ok(poll, "the poll timer");
  env.replies.push(() => ({ ok: true, ...boardReply(null), projects_error: "registry_unreadable" })); // orchestrator contract: null, not []
  poll[1].callback();
  await settle();
  // an ordinary later save of this browser's layout (hiding the Board agent) writes whatever the page holds now
  part(widgetOf(A1) || widgetEls()[0], "widget-hide").fire("click");
  const after = Object.keys(saved()).filter((id) => id.includes(":"));
  assert.deepEqual(after.sort(), ids.sort(), "the pane entries survive one empty answer");
});
