// Shared stub DOM, xterm, WebSocket, storage, timers and fetch for the board.js glue tests of project panes (WBX-E3).
// Importing it installs the globals; the test then sets `env.board` (the GET /api/board reply) and imports board.js.
// ---- a small stub DOM -----------------------------------------------------------------------------------------------
class El {
  constructor(tag, id = null) {
    this.tagName = String(tag).toUpperCase(); this.id = id || ""; this.children = []; this.parent = null; this.listeners = {};
    this.attrs = {}; this.dataset = {}; this._text = ""; this.hidden = false; this.disabled = false; this.value = "";
    this.styleProps = new Map(); this.returnValue = ""; this.open = false;
    const classes = new Set();
    this.classes = classes;
    this.classList = {
      add: (...names) => names.forEach((name) => classes.add(name)),
      remove: (...names) => names.forEach((name) => classes.delete(name)),
      toggle: (name, on) => { if (on === undefined ? !classes.has(name) : on) classes.add(name); else classes.delete(name); return classes.has(name); },
      contains: (name) => classes.has(name),
    };
    this.style = { setProperty: (name, value) => this.styleProps.set(name, String(value)), removeProperty: (name) => this.styleProps.delete(name),
      getPropertyValue: (name) => this.styleProps.get(name) || "" };
    this.clientWidth = 600; this.clientHeight = 400; this.captured = null;
  }
  get className() { return [...this.classes].join(" "); }
  set className(value) { this.classes.clear(); for (const name of String(value).split(/\s+/).filter(Boolean)) this.classes.add(name); }
  get textContent() { return this._text + this.children.map((child) => child.textContent).join(""); }
  set textContent(value) { this._text = String(value); this.children = []; }
  setAttribute(name, value) { this.attrs[name] = String(value); if (name.startsWith("data-")) this.dataset[name.slice(5)] = String(value); }
  append(...nodes) { for (const node of nodes) { node.parent = this; this.children.push(node); } }
  insertBefore(node, ref) { node.parent = this; const at = this.children.indexOf(ref); this.children.splice(at < 0 ? this.children.length : at, 0, node); }
  replaceChildren(...nodes) { this.children = []; this.append(...nodes); }
  remove() { if (this.parent) this.parent.children = this.parent.children.filter((child) => child !== this); this.parent = null; }
  addEventListener(type, handler, options) { (this.listeners[type] ||= []).push({ handler, once: Boolean(options && options.once) }); }
  fire(type, event = {}) {
    for (const entry of [...(this.listeners[type] || [])]) {
      if (entry.once) this.listeners[type] = this.listeners[type].filter((item) => item !== entry);
      entry.handler({ target: this, preventDefault() { this.prevented = true; }, ...event });
    }
  }
  contains(node) { for (let n = node; n; n = n.parent) if (n === this) return true; return false; }
  closest(selector) { for (let node = this; node; node = node.parent) if (node.tagName === selector.toUpperCase()) return node; return null; }
  getBoundingClientRect() { return { left: 0, top: 0, width: this.id === "board-workspace" ? 1200 : 600, height: 600 }; }
  focus() { globalThis.document.activeElement = this; this.focused = (this.focused || 0) + 1; }
  select() {}
  showModal() { this.open = true; }
  close(value = "") { this.open = false; this.returnValue = value; this.fire("close"); }
  setPointerCapture(id) { this.captured = id; }
  releasePointerCapture() { this.captured = null; }
  find(predicate, out = []) { if (predicate(this)) out.push(this); for (const child of this.children) child.find(predicate, out); return out; }
}
const elements = new Map();
const element = (id) => { if (!elements.has(id)) elements.set(id, new El("div", id)); return elements.get(id); };
for (const id of ["board-workspace", "board-shell", "board-panel", "board-notice", "board-panel-toggle", "board-agents", "board-shells",
  "board-new-agent", "board-new-shell", "board-agent-note", "board-shell-note", "board-reset-layout", "board-options",
  "board-agent-limit", "board-shell-limit", "board-options-error", "board-confirm", "board-confirm-text", "board-confirm-ok",
  "board-confirm-cancel", "board-projects", "board-projects-note"]) element(id);
element("board-notice").hidden = true;
element("board-options-error").hidden = true;

const terminals = [];
class FakeTerminal {
  constructor(options) {
    this.rows = 24; this.cols = 80; this.options = {}; this.written = []; this.raw = []; this.resets = 0; this.handlers = {};
    this.created = options; this.selection = ""; this.disposed = false; this.focused = 0;
    terminals.push(this);
  }
  attachCustomKeyEventHandler(handler) { this.keyHandler = handler; }
  hasSelection() { return this.selection !== ""; }
  getSelection() { return this.selection; }
  clearSelection() { this.selection = ""; }
  loadAddon(addon) { this.addon = addon; }
  open(host) { this.host = host; this.styleNonceAtOpen = document.createElement("style").nonce; }
  focus() { this.focused += 1; }
  reset() { this.resets += 1; }
  dispose() { this.disposed = true; }
  write(data) { this.raw.push(data); this.written.push(new TextDecoder().decode(data)); }
  onData(handler) { this.handlers.data = handler; }
  onBinary(handler) { this.handlers.binary = handler; }
  resize(cols, rows) { this.resizedTo = [rows, cols]; this.rows = rows; this.cols = cols; }
}
class FakeFit { proposeDimensions() { return { rows: 30, cols: 100 }; } }

const sockets = [];
class FakeWebSocket {
  static OPEN = 1;
  constructor(url) { this.url = url; this.readyState = 1; this.sent = []; this.closed = false; sockets.push(this); }
  send(data) { this.sent.push(data); }
  close() { this.readyState = 3; this.closed = true; }
}

const timers = new Map();
let timerSeq = 0;
const windowListeners = {};
const documentListeners = {};
const storageData = {};
const storage = { getItem: (key) => (key in storageData ? storageData[key] : null), setItem: (key, value) => { storageData[key] = String(value); } };
globalThis.document = {
  getElementById: element,
  querySelector: (selector) => (selector.includes("csrf-token") ? { content: "csrf-from-meta" }
    : selector.includes("style-nonce") ? { content: "nonce-from-meta" } : null),
  createElement: (tagName) => new El(tagName),
  addEventListener: (type, handler) => { documentListeners[type] = handler; },
  execCommand() { return false; },
  activeElement: null,
};
Object.defineProperty(globalThis, "navigator", { value: { platform: "Linux x86_64", userAgent: "test" }, configurable: true });
globalThis.isSecureContext = false;
globalThis.window = { addEventListener: (type, handler) => { windowListeners[type] = handler; } };
globalThis.localStorage = storage;
globalThis.getComputedStyle = () => ({ columnGap: "8px", rowGap: "8px", gridAutoRows: "40px" });
let narrowNow = false;
export const setNarrow = (value) => { narrowNow = value; };
const mediaListeners = [];
globalThis.matchMedia = () => ({ get matches() { return narrowNow; }, addEventListener: (type, handler) => mediaListeners.push(handler) });
globalThis.location = { protocol: "http:", host: "127.0.0.1:8780", href: "/board", pathname: "/board", search: "", hash: "" };
globalThis.history = { replaceState: (_state, _title, url) => { history.replaced.push(url); globalThis.location.hash = ""; }, replaced: [] };
export const clock = { now: 1_000_000 };
Date.now = () => clock.now;
globalThis.Terminal = FakeTerminal;
globalThis.FitAddon = { FitAddon: FakeFit };
globalThis.WebSocket = FakeWebSocket;
globalThis.requestAnimationFrame = (callback) => callback();
globalThis.setTimeout = (callback, ms) => { timerSeq += 1; timers.set(timerSeq, { callback, ms }); return timerSeq; };
globalThis.clearTimeout = (id) => { timers.delete(id); };
const observed = [];
globalThis.ResizeObserver = class { constructor(callback) { this.callback = callback; globalThis.__observer = this; } observe(target) { observed.push(target); } unobserve() {} };


export const env = { board: null, fetches: [], replies: [] };
export { element, terminals, sockets, timers, storageData, windowListeners, documentListeners, mediaListeners, observed };
globalThis.fetch = (path, options = {}) => {
  const body = options.body === undefined ? undefined : JSON.parse(options.body);
  env.fetches.push({ path, method: options.method || "GET", body, options });
  let reply = env.replies.length ? env.replies.shift()(path, body) : null;
  if (reply === null) {
    reply = path === "/api/board" ? { ok: true, ...env.board }
      : path === "/api/board/open" ? { ok: true, terminals: env.board.terminals }
      : { ok: true };
  }
  return Promise.resolve({ status: reply.status || 200, json: () => Promise.resolve(reply) });
};
export const settle = async () => { for (let i = 0; i < 8; i += 1) await new Promise((resolve) => setImmediate(resolve)); };
