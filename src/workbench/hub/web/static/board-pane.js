import { GONE_TEXT } from "./board-state.js";

// Project pane widgets (web-board-ux SPEC s5 "화면", WBX-E3): pure rules, no DOM and no timers. board.js draws what
// these return (textContent only: a project name is text, never markup) and carries out the effects.

// ---- Ctrl-d double press (WBX-D61): the TUI's `_send_input` rule (ui/product/model.py) ---------------------------
// OMP exits on Ctrl-d, so in a manager or worker widget the first Ctrl-d is held (not sent) and announced; a second
// one in the same widget within 2 s is delivered. Any other byte, a paste or moving focus drops the hold. ESC Ctrl-d
// (Alt+Ctrl-d) is ONE key. A host widget sends everything as typed.
export const CTRL_D = 0x04;
const ESC = 0x1b;
export const CTRL_D_CONFIRM_MS = 2000;
export const CTRL_D_NOTICE = "Ctrl-d는 OMP를 종료할 수 있습니다 — 2초 안에 Ctrl-d를 한 번 더 누르면 전달";

export function newInput() {
  return { held: null }; // held: the time (ms) until which a second Ctrl-d counts, or null
}

const done = (state, send, notice = null, clearNotice = false) => ({ state, send: Uint8Array.from(send), notice, clearNotice });

// `bytes` typed or pasted into the `pane` widget at time `now` (ms) -> {state, send, notice, clearNotice}: `send` is
// what goes to the Hub, `notice` the sentence to show (or null), `clearNotice` that a shown Ctrl-d notice ends.
export function filterInput(state, pane, bytes, now) {
  if (pane === "host" || !bytes.includes(CTRL_D)) {
    return done({ held: null }, bytes, null, state.held !== null);
  }
  const out = [];
  let held = state.held;
  let notice = null;
  let clearNotice = false;
  let index = 0;
  while (index < bytes.length) {
    const byte = bytes[index];
    const isAlt = byte === ESC && bytes[index + 1] === CTRL_D;
    const length = isAlt ? 2 : 1;
    if (!isAlt && byte !== CTRL_D) {
      if (held !== null) { held = null; clearNotice = true; notice = null; } // the byte after a held Ctrl-d cancels it
      out.push(byte);
      index += 1;
      continue;
    }
    const key = bytes.subarray(index, index + length);
    index += length;
    if (held !== null && now <= held) { // confirmed: exactly the key pressed second is delivered, whole
      held = null;
      out.push(...key);
      clearNotice = true;
      notice = null;
    } else {
      held = now + CTRL_D_CONFIRM_MS;
      notice = CTRL_D_NOTICE;
      clearNotice = false;
    }
  }
  return done({ held }, out, notice, clearNotice);
}

// Focus moved to another widget: the held Ctrl-d is dropped.
export function cancelInput(state) {
  return done({ held: null }, [], null, state.held !== null);
}

// The window is over: the first Ctrl-d stays dropped.
export function expireInput(state, now) {
  if (state.held === null || now <= state.held) return done(state, [], null, false);
  return done({ held: null }, [], null, true);
}

// ---- ids and titles -------------------------------------------------------------------------------------------
export const PANES = ["manager", "worker", "host"];
const PANE_ID = /^([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}):(manager|worker|host)$/;

// {projectId, pane} of a pane id, else null (a Board terminal id, a bad UUID, a trailing line feed ...).
export function parsePaneId(id) {
  if (typeof id !== "string" || id.endsWith("\n")) return null;
  const match = PANE_ID.exec(id);
  return match ? { projectId: match[1], pane: match[2] } : null;
}

export const isPaneId = (id) => parsePaneId(id) !== null;
export const paneIds = (projectId) => PANES.map((pane) => `${projectId}:${pane}`);
export const paneTitle = (view) => `${view.project_name} · ${view.pane}`;

// ---- buttons (WBX-D62) ------------------------------------------------------------------------------------------
const BUTTONS = [
  { action: "takeover_request", label: "인수 요청", hostOnly: true },
  { action: "takeover_confirm", label: "인수 확인", hostOnly: true },
  { action: "handoff", label: "넘기기", hostOnly: true },
  { action: "stop", label: "명령 중지", hostOnly: true, dialog: true },
  { action: "kill", label: "강제 종료", hostOnly: true, dialog: true, danger: true },
  { action: "restart", label: "재시작", hostOnly: false },
];

// The buttons of a pane widget: {action, label, enabled, danger}. A button is enabled only when the pane view lists
// its action in `actions` and neither the pane (`busy`) nor this page (`pendingAction`) has an action in flight.
export function buttonsFor(view, pendingAction = null) {
  const host = Boolean(view) && view.pane === "host";
  const offered = new Set(view && Array.isArray(view.actions) ? view.actions : []);
  const free = Boolean(view) && view.busy !== true && !pendingAction;
  return BUTTONS.filter((button) => host || !button.hostOnly).map((button) => ({
    action: button.action, label: button.label, enabled: free && offered.has(button.action), danger: button.danger === true,
  }));
}

const STOP_CONFIRM_TAIL = "을 중지합니다. SIGINT 뒤 끝나지 않으면 SIGTERM, SIGKILL로 이어집니다";
export const KILL_CONFIRM_TEXT = "host terminal과 그 안의 process를 바로 끝냅니다. 실행 중인 manager 명령은 결과를 알 수 없게 됩니다";
const LABEL_MAX = 60; // the command text in the dialog is cut to this many characters (the TUI cuts to 60 columns)
const OWNER_MAX = 20;

// A command text for a dialog: control characters (ESC, BEL ...) become spaces, then it is clipped.
function plain(value, max) {
  const text = typeof value === "string" ? value.replace(/[\u0000-\u001f\u007f-\u009f\u2028\u2029]+/g, " ").trim() : "";
  const chars = [...text];
  return chars.length > max ? `${chars.slice(0, max - 1).join("")}…` : text;
}

// What a button press sends: {action, body, confirm} (`confirm`: the dialog text, or null for none), or null when
// the view does not offer the action. 명령 중지 carries the command id the dialog shows (SPEC: 보인 id, 더 새 것이 아님).
export function actionPlan(action, view) {
  const known = BUTTONS.find((button) => button.action === action);
  if (!known || !view || view.busy === true || !(view.actions || []).includes(action)) return null;
  if (known.hostOnly && view.pane !== "host") return null;
  if (action === "stop") {
    const command = view.command;
    if (!command || typeof command.command_id !== "string" || command.command_id === "") return null;
    const label = plain(command.label, LABEL_MAX) || "(이름 없음)";
    const owner = plain(command.owner, OWNER_MAX) || "?";
    return { action, body: { confirm: true, command_id: command.command_id }, confirm: `${label}(${owner} 명령)${STOP_CONFIRM_TAIL}` };
  }
  if (action === "kill") return { action, body: { confirm: true }, confirm: KILL_CONFIRM_TEXT };
  return { action, body: {}, confirm: null };
}

// ---- results, refusals, notices (WBX-D62, D67) ----------------------------------------------------------------
const OK_TEXT = {
  takeover_request: "인수 요청됨",
  takeover_confirm: "인수 확인됨: host 입력 owner 변경",
  handoff: "host shell을 manager에게 되돌림",
  restart: "재시작했습니다",
  kill: "host terminal 강제 종료됨 — 재시작을 누르세요",
};
export const STOP_RUNNING_TEXT = "명령 중지 중… (SIGINT → SIGTERM → SIGKILL, 최대 약 20초) — 결과는 여기에 표시됩니다";
export const TIMEOUT_TEXT = "결과를 알 수 없음 — pane 상태를 확인하세요.";
// ui_v1 reasons of a `backend_refused` answer (SPEC "Pane 동작 API"), in plain Korean; an unknown one is shown as it is.
const BACKEND_REASON = {
  takeover_held: "자동 작업이 진행 중이라 인수할 수 없습니다",
  handoff_held: "사용자 job이나 자동 작업이 남아 있어 넘길 수 없습니다",
  pane_alive: "pane이 아직 실행 중입니다",
  pane_not_restartable: "이 pane은 다시 시작할 수 없습니다",
  restart_in_progress: "재시작이 이미 진행 중입니다",
  restart_failed: "재시작하지 못했습니다",
  pane_not_killable: "이 pane은 강제 종료할 수 없습니다",
  pane_exited: "pane이 이미 끝났습니다",
  kill_in_progress: "강제 종료가 이미 진행 중입니다",
  kill_failed: "강제 종료하지 못했습니다",
  pane_unavailable: "pane이 지금 backend에 없습니다",
  queue_full: "backend 대기열이 가득 찼습니다. 잠시 뒤 다시 시도하세요",
  backend_shutdown: "프로젝트 backend가 끝나는 중입니다",
};
const TOO_OLD_TEXT = "이 프로젝트의 backend는 이전 판입니다. 프로젝트를 끄고 다시 켜면 웹에서 pane을 쓸 수 있습니다";
const FALLBACK = {
  network: "서버에 닿지 않았습니다. 잠시 뒤 다시 시도하세요.",
  backend_timeout: TIMEOUT_TEXT,
  backend_too_old: TOO_OLD_TEXT,
  backend_off: "프로젝트 backend가 꺼져 있습니다.",
  backend_unreachable: "프로젝트 backend에 연결하지 못했습니다.",
  backend_refused: "프로젝트 backend가 요청을 거절했습니다.",
  bad_input: "요청 형식이 맞지 않습니다.",
};
const GENERIC = "동작하지 못했습니다.";
const NOTICE_MAX = 200;
const clip = (text) => (text.length > NOTICE_MAX ? `${text.slice(0, NOTICE_MAX - 1)}…` : text);

// The Panel.createApi reply of a pane action -> {kind: ok|pending|error|unknown, text} for the widget's status line.
// `unknown` (504): the backend did not answer in time; the action is not sent again, the pane state decides.
export function actionOutcome(action, result) {
  if (result && result.ok === true) {
    if (action === "stop") return { kind: "pending", text: STOP_RUNNING_TEXT };
    const pane = result.json && result.json.pane;
    if (action === "takeover_request" && pane) { // the answer carries the view: the request may already have taken it
      if (pane.input_owner === "user") return { kind: "ok", text: "인수됨: host 입력 owner가 사용자입니다" };
      if (Array.isArray(pane.actions) && pane.actions.includes("takeover_confirm")) return { kind: "ok", text: "인수 요청됨 — 인수 확인을 누르세요" };
    }
    return { kind: "ok", text: OK_TEXT[action] || "완료했습니다" };
  }
  const reason = result && typeof result.reason === "string" ? result.reason : "bad_response";
  const detail = result && typeof result.detail === "string" && result.detail !== "" ? result.detail : (FALLBACK[reason] || GENERIC);
  if (reason === "backend_timeout") return { kind: "unknown", text: detail };
  if (reason === "backend_refused") {
    const why = result.json && typeof result.json.backend_reason === "string" ? result.json.backend_reason : "";
    if (why !== "") return { kind: "error", text: `${detail} (${BACKEND_REASON[why] || why})` };
  }
  return { kind: "error", text: detail };
}

// The final result of 명령 중지 (`{"t":"notice","action":"stop","stop":{status, ...}}`): the TUI's sentences
// (`_stop_outcome`); a success only when the command exited. Null for a notice of another action.
export function stopNotice(message) {
  if (!message || message.action !== "stop") return null;
  const stop = message.stop !== null && typeof message.stop === "object" ? message.stop : {};
  const reason = stop.reason || "";
  const why = reason && stop.detail ? `${reason}: ${stop.detail}` : (reason || stop.detail || "");
  switch (stop.status) {
    case "exited": {
      const code = stop.exit_code !== undefined && stop.exit_code !== null ? String(stop.exit_code) : "?";
      return { kind: "ok", text: `명령 중지됨 — 종료 코드 ${code}${stop.signal_name ? ` (${stop.signal_name})` : ""}` };
    }
    case "unknown": return { kind: "unknown", text: `명령 중지 결과 불명 — 종료를 확인하지 못했습니다${why ? `: ${why}` : ""}` };
    case "stopping": return { kind: "pending", text: "명령 중지 진행 중 — 종료 확인을 기다리세요" };
    case "already_exited": {
      const code = stop.exit_code !== undefined && stop.exit_code !== null ? ` (종료 코드 ${stop.exit_code})` : "";
      return { kind: "ok", text: `이미 끝난 명령입니다 — 중지할 것이 없음${code}` };
    }
    case "not_found": return { kind: "error", text: `명령 중지 대상 없음 — 이미 끝났거나 알 수 없는 명령${why ? `: ${why}` : ""}` };
    case "refused": return { kind: "error", text: `명령 중지 거부${why ? `: ${why}` : ""}` };
    case "error": return { kind: "error", text: `명령 중지 실패${why ? `: ${why}` : ""}` };
    default: return { kind: "unknown", text: "명령 중지 결과를 해석하지 못했습니다 — 명령이 아직 실행 중일 수 있습니다" };
  }
}

// `{"t":"input_refused","reason","detail"}`: the Hub's fixed sentence, else the reason named.
export function refusedText(message) {
  if (message && typeof message.detail === "string" && message.detail !== "") return clip(message.detail);
  const reason = message && typeof message.reason === "string" && message.reason !== "" ? ` (${message.reason})` : "";
  return clip(`입력이 전달되지 않았습니다${reason}`);
}

// ---- size (WBX-D60): the TUI owns it while attached ---------------------------------------------------------------
export const SIZE_NOTE = "TUI가 크기를 정함";
export const sizeNote = (view) => (view && view.ui_attached === true ? SIZE_NOTE : "");

// How a terminal drawn at the server's [rows, cols] sits in a widget that holds `own` [rows, cols]: "fit", "letterbox"
// (smaller: empty room around it) or "scroll" (bigger in either direction: the widget scrolls). The widget never
// answers a server `size` with a resize; only its own layout change resizes (board-state.js).
export function sizeFit(server, own) {
  if (!Array.isArray(server) || !Array.isArray(own)) return "fit";
  if (server[0] > own[0] || server[1] > own[1]) return "scroll";
  return server[0] < own[0] || server[1] < own[1] ? "letterbox" : "fit";
}

// ---- texts, dot and cover ---------------------------------------------------------------------------------------------
const STATE_TEXT = {
  running: "실행 중", connecting: "연결 중", idle: "연결 대기", off: "꺼짐", unreachable: "연결 불가", too_old: "재시작 필요",
  unavailable: "준비 안 됨",
};
const DOT = { running: "on", connecting: "warn", idle: "warn", exited: "error", off: "off", unreachable: "error", too_old: "error", unavailable: "warn" };
export const PENDING_TEXT = {
  takeover_request: "인수 요청 중…", takeover_confirm: "인수 확인 중…", handoff: "넘기는 중…", stop: "중지 요청 중…",
  kill: "강제 종료 중…", restart: "재시작 중…",
};
const OWNER_TEXT = { manager: "manager", user: "사용자" };

// The status text of a pane widget and of a panel row; `pending` is this page's action in progress (or null).
export function stateText(view, pending = null) {
  if (pending && PENDING_TEXT[pending]) return PENDING_TEXT[pending];
  let text = view.state === "exited"
    ? (view.exit_status === null || view.exit_status === undefined ? "종료됨" : `종료됨 (종료 코드 ${view.exit_status})`)
    : STATE_TEXT[view.state] || String(view.state);
  if (view.pane === "host" && view.state === "running") {
    if (OWNER_TEXT[view.input_owner]) text += ` · 입력: ${OWNER_TEXT[view.input_owner]}`;
    if (view.automation_hold) text += " · 자동 작업 보류";
  }
  return view.busy === true ? `${text} · 처리 중…` : text;
}

export const dotOf = (view) => DOT[view.state] || "off";

const NO_SCREEN = new Set(["off", "unreachable", "too_old", "unavailable"]);
const NO_SCREEN_TEXT = {
  off: "프로젝트 backend가 꺼져 있습니다.", unreachable: "프로젝트 backend에 연결하지 못했습니다.",
  too_old: TOO_OLD_TEXT, unavailable: "이 pane은 지금 backend에 없습니다.",
};
export const PROJECT_LINK_LABEL = "프로젝트 화면";
export const projectUrl = (projectId) => `/projects/${projectId}`;

// What covers the body: {text, action, label, href} or null. `desc` is board-state describe(). A gone project and a
// connection problem come first (the pane state shown would be old); then a pane without a screen (off, unreachable,
// too_old, unavailable) with the Hub's message and the link to the project page; connecting says so.
export function coverFor(view, desc) {
  const cover = (text, action = null, label = null, href = null) => ({ text, action, label, href });
  if (desc.gone) return cover(GONE_TEXT);
  if (desc.action === "login") return cover(desc.connection, "login", "다시 로그인");
  if (desc.action === "reconnect") return cover(desc.connection, "reconnect", "다시 연결");
  if (!view) return null;
  if (NO_SCREEN.has(view.state)) {
    const text = typeof view.message === "string" && view.message !== "" ? view.message : NO_SCREEN_TEXT[view.state];
    return cover(text, "link", PROJECT_LINK_LABEL, projectUrl(view.project_id));
  }
  return view.state === "connecting" ? cover("연결 중") : null;
}

// ---- the panel's "프로젝트" group (WBX-D64) -----------------------------------------------------------------------
const POWER_DOT = { on: "on", off: "off" };
const POWER_TEXT = { on: "켜짐", off: "꺼짐" };

// One group per project of `GET /api/board` `projects`: {projectId, name, dot, powerText, adds: [{pane, label, id,
// shown, aria}]}. ctx.widgets is this browser's layout; `shown` is true when that widget is visible (the button then
// only focuses it).
export function projectGroups(projects, ctx) {
  if (!Array.isArray(projects)) return [];
  return projects.map((project) => ({
    projectId: project.project_id,
    name: project.name,
    dot: POWER_DOT[project.power] || "warn",
    powerText: POWER_TEXT[project.power] || "알 수 없음",
    adds: PANES.map((pane) => {
      const id = `${project.project_id}:${pane}`;
      return { pane, label: pane, id, shown: Boolean(ctx.widgets[id] && ctx.widgets[id].visible), aria: `${project.name} ${pane} 추가` };
    }),
  }));
}

// The pane widgets this browser has (visible or hidden), project order then manager/worker/host: the rows that show,
// hide or (narrow screen) choose them. ctx: {widgets, narrow, chosen}.
export function paneRows(projects, ctx) {
  const rows = [];
  if (!Array.isArray(projects)) return rows;
  for (const project of projects) {
    for (const view of project.panes || []) {
      const entry = ctx.widgets[view.id];
      if (!entry) continue;
      let toggle;
      if (ctx.narrow) {
        const chosen = ctx.chosen === view.id;
        toggle = { label: chosen ? "보는 중" : "보기", disabled: chosen, kind: "choose" };
      } else {
        toggle = { label: entry.visible ? "숨기기" : "보이기", disabled: false, kind: "visibility" };
      }
      rows.push({ id: view.id, name: view.name || paneTitle(view), dot: dotOf(view), stateText: stateText(view), toggle });
    }
  }
  return rows;
}

// ---- /board#open=<project id> (WBX-D64): the project page's "작업 공간에서 열기" link ---------------------------------
const OPEN_FRAGMENT = /^#?open=([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$/;

// The project id to open from `location.hash`: a canonical UUID that `projects` lists, else null. The server never
// sees a fragment; the page clears it once it has acted.
export function openRequest(hash, projects) {
  if (typeof hash !== "string" || !Array.isArray(projects)) return null;
  const match = OPEN_FRAGMENT.exec(hash);
  return match && projects.some((project) => project.project_id === match[1]) ? match[1] : null;
}
