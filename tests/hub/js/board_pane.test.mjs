// WBX-E3 / seam S8: the pure rules of static/board-pane.js (no DOM, no browser): the pane id and title, the Ctrl-d
// double press of manager and worker widgets (the TUI's `_send_input` rule: ui/product/model.py), the buttons from a
// pane view's `actions`, action results, the size verdict, the cover texts, the panel's project group and `#open=`.
// Expected strings come from SPEC s5 "화면" and "Pane 동작 API" and from the TUI's own sentences.
import test from "node:test";
import assert from "node:assert/strict";
import * as P from "../../../src/workbench/hub/web/static/board-pane.js";

const bytes = (...values) => Uint8Array.from(values);
const text = (value) => new TextDecoder().decode(value);
const CTRL_D = 0x04;
const ESC = 0x1b;

// ---- (1) Ctrl-d double press ---------------------------------------------------------------------------------
test("the first Ctrl-d of a manager widget is held and announced; the second within 2 s is delivered", () => {
  let result = P.filterInput(P.newInput(), "manager", bytes(CTRL_D), 1000);
  assert.equal(result.send.length, 0, "the first Ctrl-d is not sent");
  assert.equal(result.notice, "Ctrl-d는 OMP를 종료할 수 있습니다 — 2초 안에 Ctrl-d를 한 번 더 누르면 전달");
  assert.equal(P.CTRL_D_NOTICE, result.notice);
  assert.equal(P.CTRL_D_CONFIRM_MS, 2000);
  result = P.filterInput(result.state, "manager", bytes(CTRL_D), 3000);
  assert.deepEqual([...result.send], [CTRL_D], "exactly at 2 s still counts (the TUI compares <=)");
  assert.equal(result.clearNotice, true);
  assert.equal(result.notice, null);
  const again = P.filterInput(result.state, "manager", bytes(CTRL_D), 3100);
  assert.equal(again.send.length, 0, "a delivered press leaves nothing held: the next one is a first press again");
});

test("a second Ctrl-d after the 2 s window is a first press again", () => {
  const first = P.filterInput(P.newInput(), "worker", bytes(CTRL_D), 1000);
  const late = P.filterInput(first.state, "worker", bytes(CTRL_D), 3001);
  assert.equal(late.send.length, 0);
  assert.equal(late.notice, P.CTRL_D_NOTICE);
  assert.deepEqual([...P.filterInput(late.state, "worker", bytes(CTRL_D), 3500).send], [CTRL_D], "the new hold is counted from 3001");
});

test("any other key after a held Ctrl-d drops the hold and goes through itself", () => {
  const first = P.filterInput(P.newInput(), "manager", bytes(CTRL_D), 1000);
  const next = P.filterInput(first.state, "manager", bytes(0x61), 1500);
  assert.deepEqual([...next.send], [0x61]);
  assert.equal(next.clearNotice, true);
  assert.equal(P.filterInput(next.state, "manager", bytes(CTRL_D), 1600).send.length, 0, "the hold is gone");
});

test("a paste after a held Ctrl-d drops the hold; a Ctrl-d inside typed data is the first press and the rest goes through", () => {
  const held = P.filterInput(P.newInput(), "manager", bytes(CTRL_D), 1000).state;
  const pasted = P.filterInput(held, "manager", new TextEncoder().encode("echo hi\r"), 1200);
  assert.equal(text(pasted.send), "echo hi\r");
  assert.equal(pasted.clearNotice, true);
  const mixed = P.filterInput(P.newInput(), "manager", Uint8Array.from([0x61, 0x62, CTRL_D]), 1000);
  assert.equal(text(mixed.send), "ab", "bytes before the Ctrl-d go; the Ctrl-d is held");
  assert.equal(mixed.notice, P.CTRL_D_NOTICE);
});

test("ESC Ctrl-d (Alt+Ctrl-d) is one key: held whole and delivered whole, never split", () => {
  const first = P.filterInput(P.newInput(), "manager", bytes(ESC, CTRL_D), 1000);
  assert.equal(first.send.length, 0, "no lone ESC leaks");
  assert.equal(first.notice, P.CTRL_D_NOTICE);
  const second = P.filterInput(first.state, "manager", bytes(ESC, CTRL_D), 1500);
  assert.deepEqual([...second.send], [ESC, CTRL_D]);
  const plainThenAlt = P.filterInput(P.filterInput(P.newInput(), "manager", bytes(CTRL_D), 1000).state, "manager", bytes(ESC, CTRL_D), 1500);
  assert.deepEqual([...plainThenAlt.send], [ESC, CTRL_D], "exactly the key pressed second is delivered");
  const altThenPlain = P.filterInput(first.state, "manager", bytes(CTRL_D), 1500);
  assert.deepEqual([...altThenPlain.send], [CTRL_D]);
});

test("a host widget sends Ctrl-d at once and never holds", () => {
  const result = P.filterInput(P.newInput(), "host", bytes(0x61, CTRL_D, 0x62), 1000);
  assert.deepEqual([...result.send], [0x61, CTRL_D, 0x62]);
  assert.equal(result.notice, null);
  assert.equal(result.state.held, null);
});

test("moving focus away drops a held Ctrl-d; an expired hold is dropped without sending", () => {
  const held = P.filterInput(P.newInput(), "manager", bytes(CTRL_D), 1000);
  const moved = P.cancelInput(held.state);
  assert.equal(moved.clearNotice, true);
  assert.equal(P.filterInput(moved.state, "manager", bytes(CTRL_D), 1100).send.length, 0, "the next press is a first press");
  assert.equal(P.cancelInput(P.newInput()).clearNotice, false, "nothing held, nothing to clear");
  assert.equal(P.expireInput(held.state, 2999).clearNotice, false, "still inside the window");
  const expired = P.expireInput(held.state, 3001);
  assert.equal(expired.clearNotice, true);
  assert.equal(expired.state.held, null);
});

// ---- pane views -----------------------------------------------------------------------------------------------
const UUID = "0b1f6c1e-2f4a-4c38-9a54-3f1c2d7e8a90";
const paneView = (pane, over = {}) => ({
  id: `${UUID}:${pane}`, kind: "pane", project_id: UUID, project_name: "실험 A", pane, name: `실험 A · ${pane}`, state: "running",
  size: [30, 100], ui_attached: false, input_owner: pane === "host" ? "manager" : "user", automation_hold: null, command: null,
  actions: [], clients: 1, busy: false, ...over,
});
const COMMAND = { command_id: "c-1", label: "python train.py --epochs 3", owner: "manager", state: "running" };

test("a pane id is <lower-case canonical UUID>:<manager|worker|host>; the title is the project name and the pane", () => {
  assert.deepEqual(P.parsePaneId(`${UUID}:manager`), { projectId: UUID, pane: "manager" });
  assert.deepEqual(P.parsePaneId(`${UUID}:host`), { projectId: UUID, pane: "host" });
  for (const bad of [`${UUID.toUpperCase()}:host`, `${UUID}:other`, `${UUID}`, "a-00000000000a", `${UUID}:host\n`, "", null, undefined, 3]) {
    assert.equal(P.parsePaneId(bad), null, String(bad));
  }
  assert.equal(P.paneTitle(paneView("manager")), "실험 A · manager");
  assert.equal(P.paneTitle(paneView("worker", { project_name: "<b>x</b>" })), "<b>x</b> · worker", "text, never parsed");
  assert.deepEqual(P.paneIds(UUID), [`${UUID}:manager`, `${UUID}:worker`, `${UUID}:host`]);
});

// ---- (2) actions -> buttons -------------------------------------------------------------------------------------
const enabled = (buttons) => buttons.filter((button) => button.enabled).map((button) => button.action);

test("a host widget shows the six buttons and enables only those in `actions`", () => {
  const view = paneView("host", { actions: ["takeover_request", "stop", "kill"], command: COMMAND });
  const buttons = P.buttonsFor(view);
  assert.deepEqual(buttons.map((button) => [button.action, button.label]), [
    ["takeover_request", "인수 요청"], ["takeover_confirm", "인수 확인"], ["handoff", "넘기기"], ["stop", "명령 중지"],
    ["kill", "강제 종료"], ["restart", "재시작"]]);
  assert.deepEqual(enabled(buttons), ["takeover_request", "stop", "kill"]);
  assert.deepEqual(enabled(P.buttonsFor(paneView("host", { actions: ["takeover_confirm", "kill"] }))), ["takeover_confirm", "kill"]);
  assert.deepEqual(enabled(P.buttonsFor(paneView("host", { input_owner: "user", actions: ["handoff", "kill"] }))), ["handoff", "kill"]);
  assert.deepEqual(enabled(P.buttonsFor(paneView("host", { state: "exited", actions: ["restart"] }))), ["restart"]);
});

test("manager and worker widgets have only 재시작, enabled when the pane has exited", () => {
  for (const pane of ["manager", "worker"]) {
    assert.deepEqual(P.buttonsFor(paneView(pane)).map((button) => button.action), ["restart"]);
    assert.deepEqual(enabled(P.buttonsFor(paneView(pane))), []);
    assert.deepEqual(enabled(P.buttonsFor(paneView(pane, { state: "exited", actions: ["restart"] }))), ["restart"]);
  }
});

test("every button is disabled while the pane has an action in flight and when there is no view or no actions", () => {
  assert.deepEqual(enabled(P.buttonsFor(paneView("host", { actions: ["handoff", "kill"], busy: true }))), []);
  assert.deepEqual(enabled(P.buttonsFor(paneView("host", { state: "off", actions: [] }))), []);
  assert.deepEqual(enabled(P.buttonsFor(null)), []);
  assert.deepEqual(enabled(P.buttonsFor(paneView("host", { actions: ["handoff"] }), "kill")), [], "an action of this page in progress disables all");
});

test("the plain actions send {}; 명령 중지 and 강제 종료 ask first, with the command shown and its id kept", () => {
  const host = paneView("host", { actions: ["takeover_request", "takeover_confirm", "handoff", "restart", "stop", "kill"], command: COMMAND });
  for (const action of ["takeover_request", "takeover_confirm", "handoff", "restart"]) {
    assert.deepEqual(P.actionPlan(action, host), { action, body: {}, confirm: null }, action);
  }
  const stop = P.actionPlan("stop", host);
  assert.deepEqual(stop.body, { confirm: true, command_id: "c-1" }, "the id shown in the dialog, never a newer one");
  assert.equal(stop.confirm, "python train.py --epochs 3(manager 명령)을 중지합니다. SIGINT 뒤 끝나지 않으면 SIGTERM, SIGKILL로 이어집니다");
  const kill = P.actionPlan("kill", host);
  assert.deepEqual(kill.body, { confirm: true });
  assert.equal(kill.confirm, "host terminal과 그 안의 process를 바로 끝냅니다. 실행 중인 manager 명령은 결과를 알 수 없게 됩니다");
});

test("an action that is not offered, a stop without a command and a busy pane have no plan; a command text is cleaned and clipped", () => {
  assert.equal(P.actionPlan("kill", paneView("host", { actions: [] })), null);
  assert.equal(P.actionPlan("stop", paneView("host", { actions: ["stop"], command: null })), null);
  assert.equal(P.actionPlan("handoff", paneView("host", { actions: ["handoff"], busy: true })), null);
  assert.equal(P.actionPlan("nonsense", paneView("host", { actions: ["nonsense"] })), null);
  const messy = { command_id: "c-2", label: `echo \u0007\u001b[31m${"x".repeat(100)}`, owner: "user", state: "running" };
  const plan = P.actionPlan("stop", paneView("host", { actions: ["stop"], command: messy }));
  assert.ok(!/[\u0000-\u001f\u007f]/.test(plan.confirm), "no control characters in the dialog text");
  assert.ok(plan.confirm.length < 140, "the command text is clipped");
  assert.ok(plan.confirm.includes("(user 명령)"));
});

// ---- (3) results, refusals, notices ----------------------------------------------------------------------------
const reply = (over) => ({ ok: false, status: 409, json: null, unauthorized: false, networkError: false, reason: "bad_response", detail: null, ...over });

test("a successful action says what happened; 명령 중지 is accepted (202) and its end follows as a notice", () => {
  assert.deepEqual(P.actionOutcome("takeover_request", reply({ ok: true, status: 200 })), { kind: "ok", text: "인수 요청됨" });
  const withPane = (pane) => reply({ ok: true, status: 200, json: { ok: true, pane } });
  assert.equal(P.actionOutcome("takeover_request", withPane({ input_owner: "manager", actions: ["takeover_confirm", "kill"] })).text, "인수 요청됨 — 인수 확인을 누르세요");
  assert.equal(P.actionOutcome("takeover_request", withPane({ input_owner: "user", actions: ["handoff"] })).text, "인수됨: host 입력 owner가 사용자입니다", "the request alone already took it");
  assert.equal(P.actionOutcome("takeover_confirm", reply({ ok: true, status: 200 })).text, "인수 확인됨: host 입력 owner 변경");
  assert.equal(P.actionOutcome("handoff", reply({ ok: true, status: 200 })).text, "host shell을 manager에게 되돌림");
  assert.equal(P.actionOutcome("restart", reply({ ok: true, status: 200 })).text, "재시작했습니다");
  assert.equal(P.actionOutcome("kill", reply({ ok: true, status: 200 })).text, "host terminal 강제 종료됨 — 재시작을 누르세요");
  assert.deepEqual(P.actionOutcome("stop", reply({ ok: true, status: 202 })),
    { kind: "pending", text: "명령 중지 중… (SIGINT → SIGTERM → SIGKILL, 최대 약 20초) — 결과는 여기에 표시됩니다" });
});

test("a refusal shows the Hub's sentence; backend_refused adds the backend's reason in plain Korean", () => {
  const refused = P.actionOutcome("handoff", reply({ reason: "backend_refused", detail: "프로젝트 backend가 요청을 거절했습니다.", json: { backend_reason: "handoff_held" } }));
  assert.equal(refused.kind, "error");
  assert.equal(refused.text, "프로젝트 backend가 요청을 거절했습니다. (사용자 job이나 자동 작업이 남아 있어 넘길 수 없습니다)");
  const unknownReason = P.actionOutcome("kill", reply({ reason: "backend_refused", detail: "거절", json: { backend_reason: "new_reason" } }));
  assert.equal(unknownReason.text, "거절 (new_reason)", "an unknown backend reason is shown as it is");
  for (const [status, reason, detail] of [[400, "wrong_pane", "이 pane에는 할 수 없는 동작입니다 (host 전용)."],
    [400, "confirm_required", "확인이 필요한 동작입니다."], [400, "bad_input", "요청 형식이 맞지 않습니다."],
    [404, "unknown_terminal", "그런 terminal이 없습니다."], [409, "terminal_busy", "이 terminal의 다른 동작이 진행 중입니다."],
    [503, "backend_off", "프로젝트 backend가 꺼져 있습니다."], [503, "backend_unreachable", "프로젝트 backend에 연결하지 못했습니다."]]) {
    assert.deepEqual(P.actionOutcome("restart", reply({ status, reason, detail })), { kind: "error", text: detail }, reason);
  }
  assert.equal(P.actionOutcome("restart", reply({ status: 503, reason: "backend_too_old", detail: null })).text.includes("이전 판"), true, "a fixed fallback without a detail");
});

test("504 backend_timeout says the outcome is unknown and is not retried; a network error is told too", () => {
  const timeout = P.actionOutcome("kill", reply({ status: 504, reason: "backend_timeout", detail: "결과를 알 수 없음 — pane 상태를 확인하세요." }));
  assert.deepEqual(timeout, { kind: "unknown", text: "결과를 알 수 없음 — pane 상태를 확인하세요." });
  assert.equal(P.actionOutcome("kill", reply({ status: 504, reason: "backend_timeout", detail: null })).text, "결과를 알 수 없음 — pane 상태를 확인하세요.");
  assert.equal(P.actionOutcome("kill", reply({ status: 0, networkError: true, reason: "network" })).kind, "error");
});

test("the final result of 명령 중지 (a notice) is told the way the TUI tells it, never a success unless the command exited", () => {
  const notice = (stop) => P.stopNotice({ t: "notice", action: "stop", command_id: "c-1", stop });
  assert.equal(notice({ status: "exited", exit_code: 130, signal_name: "SIGINT" }).text, "명령 중지됨 — 종료 코드 130 (SIGINT)");
  assert.equal(notice({ status: "exited" }).text, "명령 중지됨 — 종료 코드 ?");
  assert.equal(notice({ status: "exited", exit_code: 0 }).kind, "ok");
  assert.deepEqual(notice({ status: "unknown", reason: "no_exit", detail: "pid" }), { kind: "unknown", text: "명령 중지 결과 불명 — 종료를 확인하지 못했습니다: no_exit: pid" });
  assert.equal(notice({ status: "already_exited", exit_code: 2 }).text, "이미 끝난 명령입니다 — 중지할 것이 없음 (종료 코드 2)");
  assert.equal(notice({ status: "not_found", reason: "gone" }).text, "명령 중지 대상 없음 — 이미 끝났거나 알 수 없는 명령: gone");
  assert.equal(notice({ status: "refused", reason: "not_owner" }).text, "명령 중지 거부: not_owner");
  assert.equal(notice({ status: "error", reason: "unencodable_outcome" }).text, "명령 중지 실패: unencodable_outcome");
  assert.equal(notice({ status: "stopping" }).text, "명령 중지 진행 중 — 종료 확인을 기다리세요");
  assert.equal(notice({ status: "???" }).text, "명령 중지 결과를 해석하지 못했습니다 — 명령이 아직 실행 중일 수 있습니다");
  assert.equal(P.stopNotice({ t: "notice", action: "stop" }).kind, "unknown", "no stop object at all");
  assert.equal(P.stopNotice({ t: "notice", action: "other" }), null, "only the stop notice is known");
});

test("input_refused shows the Hub's fixed sentence; without one the reason is named", () => {
  assert.equal(P.refusedText({ t: "input_refused", reason: "input_owner_manager", detail: "host terminal의 입력 주인이 manager입니다. 인수 요청·확인 뒤에 입력할 수 있습니다." }),
    "host terminal의 입력 주인이 manager입니다. 인수 요청·확인 뒤에 입력할 수 있습니다.");
  assert.equal(P.refusedText({ t: "input_refused", reason: "queue_full" }), "입력이 전달되지 않았습니다 (queue_full)");
  assert.equal(P.refusedText({ t: "input_refused" }), "입력이 전달되지 않았습니다");
  assert.equal(P.refusedText({ t: "input_refused", reason: "x", detail: "a".repeat(500) }).length <= 200, true, "bounded");
});

// ---- (4) size: the TUI owns it while attached ----------------------------------------------------------------------
test("the widget says when the TUI decides the size; the terminal is drawn at the server size and letterboxed or scrolled", () => {
  assert.equal(P.sizeNote(paneView("manager", { ui_attached: true })), "TUI가 크기를 정함");
  assert.equal(P.sizeNote(paneView("manager", { ui_attached: false })), "");
  assert.equal(P.sizeNote(null), "");
  assert.equal(P.sizeFit([30, 100], [30, 100]), "fit");
  assert.equal(P.sizeFit([24, 80], [30, 100]), "letterbox", "smaller than the widget: empty room around it");
  assert.equal(P.sizeFit([24, 100], [30, 100]), "letterbox");
  assert.equal(P.sizeFit([40, 80], [30, 100]), "scroll", "taller than the widget: scrolls");
  assert.equal(P.sizeFit([24, 160], [30, 100]), "scroll", "one dimension bigger wins over one smaller");
  assert.equal(P.sizeFit(null, [30, 100]), "fit");
  assert.equal(P.sizeFit([24, 80], null), "fit");
});

// ---- widget texts and covers (WBX-D64, D67) -----------------------------------------------------------------------
test("the state text and dot name each pane state; a host adds its input owner; an action in progress replaces the state", () => {
  const text = (state, over = {}) => P.stateText(paneView("manager", { state, ...over }));
  assert.deepEqual(["running", "connecting", "idle", "off", "unreachable", "too_old", "unavailable"].map((state) => text(state)),
    ["실행 중", "연결 중", "연결 대기", "꺼짐", "연결 불가", "재시작 필요", "준비 안 됨"]);
  assert.equal(text("exited", { exit_status: 3 }), "종료됨 (종료 코드 3)");
  assert.equal(text("exited", { exit_status: null }), "종료됨");
  assert.equal(P.stateText(paneView("host", { input_owner: "manager" })), "실행 중 · 입력: manager");
  assert.equal(P.stateText(paneView("host", { input_owner: "user" })), "실행 중 · 입력: 사용자");
  assert.equal(P.stateText(paneView("host", { input_owner: "user", automation_hold: "paused" })), "실행 중 · 입력: 사용자 · 자동 작업 보류");
  assert.equal(P.stateText(paneView("manager", { busy: true })), "실행 중 · 처리 중…");
  assert.equal(P.stateText(paneView("host"), "kill"), "강제 종료 중…");
  assert.equal(P.stateText(paneView("host"), "takeover_request"), "인수 요청 중…");
  assert.deepEqual(["running", "connecting", "idle", "exited", "off", "unreachable", "too_old", "unavailable"].map((state) => P.dotOf(paneView("host", { state }))),
    ["on", "warn", "warn", "error", "off", "error", "error", "warn"]);
});

test("off, unreachable, too_old and unavailable cover the body with the Hub's message and a link to the project page", () => {
  const live = { gone: false, action: null, connection: "연결됨" };
  for (const state of ["off", "unreachable", "too_old", "unavailable"]) {
    const cover = P.coverFor(paneView("host", { state, message: `${state}-message` }), live);
    assert.deepEqual(cover, { text: `${state}-message`, action: "link", label: "프로젝트 화면", href: `/projects/${UUID}` }, state);
  }
  assert.equal(P.coverFor(paneView("host", { state: "off" }), live).text.length > 0, true, "a fallback sentence without a message");
  assert.equal(P.coverFor(paneView("host"), live), null, "a running pane is not covered");
  assert.equal(P.coverFor(paneView("host", { state: "exited", actions: ["restart"] }), live), null, "an exited pane keeps its output; 재시작 is a button");
  assert.deepEqual(P.coverFor(paneView("host", { state: "connecting" }), live), { text: "연결 중", action: null, label: null, href: null });
});

test("a lost connection, a login that ended and a gone project come before the pane's own state", () => {
  const view = paneView("host", { state: "off", message: "꺼짐" });
  assert.deepEqual(P.coverFor(view, { gone: true, action: null, connection: "" }), { text: "terminal이 없어졌습니다", action: null, label: null, href: null });
  assert.deepEqual(P.coverFor(view, { gone: false, action: "reconnect", connection: "연결 없음" }), { text: "연결 없음", action: "reconnect", label: "다시 연결", href: null });
  assert.deepEqual(P.coverFor(view, { gone: false, action: "login", connection: "연결 없음 — 다시 로그인" }), { text: "연결 없음 — 다시 로그인", action: "login", label: "다시 로그인", href: null });
});

// ---- (6) the panel's "프로젝트" group -----------------------------------------------------------------------------------
const UUID_B = "7c2d9f10-1111-4222-8333-444455556666";
const project = (id, name, power, over = {}) => ({
  project_id: id, name, power, panes: P.PANES.map((pane) => ({ ...paneView(pane), id: `${id}:${pane}`, project_id: id, project_name: name, name: `${name} · ${pane}` })), ...over,
});

test("each project is a group: its name as text, a power dot and the three add buttons; a widget already shown says so", () => {
  const projects = [project(UUID, "실험 A", "on"), project(UUID_B, "<img src=x>", "off")];
  const widgets = { [`${UUID}:manager`]: { visible: true }, [`${UUID}:host`]: { visible: false } };
  const groups = P.projectGroups(projects, { widgets });
  assert.deepEqual(groups.map((group) => [group.projectId, group.name, group.dot, group.powerText]), [[UUID, "실험 A", "on", "켜짐"], [UUID_B, "<img src=x>", "off", "꺼짐"]]);
  assert.deepEqual(groups[0].adds.map((add) => [add.pane, add.label, add.id, add.shown]), [
    ["manager", "manager", `${UUID}:manager`, true], ["worker", "worker", `${UUID}:worker`, false], ["host", "host", `${UUID}:host`, false]],
    "a hidden widget is not shown: the button shows it");
  assert.equal(groups[0].adds[0].aria, "실험 A manager 추가");
  assert.equal(P.projectGroups([project(UUID, "x", "unknown")], { widgets: {} })[0].dot, "warn");
  assert.equal(P.projectGroups([project(UUID, "x", "unknown")], { widgets: {} })[0].powerText, "알 수 없음");
  assert.deepEqual(P.projectGroups([], { widgets: {} }), []);
  assert.deepEqual(P.projectGroups(undefined, { widgets: {} }), [], "a reply without projects (an older Hub)");
});

test("the pane widgets this browser has are listed with show/hide, or 보기 on a narrow screen", () => {
  const projects = [project(UUID, "실험 A", "on"), project(UUID_B, "실험 B", "on")];
  const widgets = { [`${UUID_B}:worker`]: { visible: false }, [`${UUID}:host`]: { visible: true }, "a-00000000000a": { visible: true } };
  const rows = P.paneRows(projects, { widgets, narrow: false, chosen: null });
  assert.deepEqual(rows.map((row) => [row.id, row.name, row.toggle]), [
    [`${UUID}:host`, "실험 A · host", { label: "숨기기", disabled: false, kind: "visibility" }],
    [`${UUID_B}:worker`, "실험 B · worker", { label: "보이기", disabled: false, kind: "visibility" }]], "registry order, then manager/worker/host; Board terminals are not here");
  const narrow = P.paneRows(projects, { widgets, narrow: true, chosen: `${UUID}:host` });
  assert.deepEqual(narrow.map((row) => row.toggle), [{ label: "보는 중", disabled: true, kind: "choose" }, { label: "보기", disabled: false, kind: "choose" }]);
  assert.equal(rows[0].dot, "on");
  assert.equal(rows[0].stateText, "실행 중 · 입력: manager");
});

// ---- (8) /board#open=<project_id> -----------------------------------------------------------------------------------
test("#open=<project id> is read only for a canonical UUID that the Hub lists; anything else is ignored", () => {
  const projects = [project(UUID, "실험 A", "on")];
  assert.equal(P.openRequest(`#open=${UUID}`, projects), UUID);
  assert.equal(P.openRequest(`open=${UUID}`, projects), UUID, "location.hash without the #, too");
  for (const bad of [`#open=${UUID_B}`, `#open=${UUID.toUpperCase()}`, `#open=${UUID}&x=1`, `#open=${UUID}%0a`, "#open=", "#open", "#", "", `#close=${UUID}`,
    "#open=../../x", `#open=${UUID}:host`, null, undefined, 5]) {
    assert.equal(P.openRequest(bad, projects), null, String(bad));
  }
  assert.equal(P.openRequest(`#open=${UUID}`, []), null, "a project that is not listed (removed) opens nothing");
  assert.equal(P.openRequest(`#open=${UUID}`, undefined), null);
});
