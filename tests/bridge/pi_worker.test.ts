import assert from "node:assert/strict";
import { randomUUID } from "node:crypto";
import { mkdtemp, rm } from "node:fs/promises";
import net from "node:net";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { setTimeout as delay } from "node:timers/promises";
import { test } from "node:test";
import extension from "../../omp_bridge/g3/bridge.ts";

type Frame = Record<string, any>;
async function fixture(role = "worker") {
 const directory = await mkdtemp(join(tmpdir(), "wb-pi-bridge-"));
 const path = join(directory, "bridge.sock");
 const frames: Frame[] = [];
 const sockets: net.Socket[] = [];
 const server = net.createServer(socket => {
  sockets.push(socket);
  let pending = "";
  socket.on("data", data => {
   pending += data.toString();
   while (pending.includes("\n")) {
    const end = pending.indexOf("\n");
    frames.push(JSON.parse(pending.slice(0, end)));
    pending = pending.slice(end + 1);
   }
  });
 });
 await new Promise<void>(resolve => server.listen(path, resolve));
 const variables = { WORKBENCH_G3_BRIDGE_SOCKET: path, WORKBENCH_G3_ROLE: role,
  WORKBENCH_G3_TOKEN: randomUUID(), WORKBENCH_G3_GENERATION: "1", WORKBENCH_AGENT_ENGINE: "pi" };
 const previous = Object.fromEntries(Object.keys(variables).map(name => [name, process.env[name]]));
 Object.assign(process.env, variables);
 const handlers = new Map<string, Function>();
 const tools = new Map<string, Frame>();
 const state = { session: randomUUID(), active: ["read", "bash", "write", "task", "mcp__foreign", "to_manager", "terminal"], editor: "" };
 const context = { sessionManager: { getSessionId: () => state.session }, isIdle: () => true,
  hasPendingMessages: () => false, ui: { getEditorText: () => state.editor } };
 extension({ on: (name: string, fn: Function) => handlers.set(name, fn),
  registerTool: (tool: Frame) => tools.set(tool.name, tool),
  getActiveTools: () => state.active,
  setActiveTools: (names: string[]) => { state.active = names; } });
 async function wait(kind: string) {
  for (let n = 0; n < 200; n++) {
   const index = frames.findIndex(frame => frame.kind === kind);
   if (index >= 0) return frames.splice(index, 1)[0];
   await delay(5);
  }
  throw new Error(`missing ${kind}`);
 }
 handlers.get("session_start")!({}, context);
 const hello = await wait("hello");
 return { handlers, tools, state, context, hello, wait, reply(frame: Frame) { sockets.at(-1)!.write(JSON.stringify(frame) + "\n"); }, async close() {
  handlers.get("session_shutdown")?.();
  for (const socket of sockets) socket.destroy();
  await new Promise<void>(resolve => server.close(() => resolve()));
  for (const name of Object.keys(variables)) {
   if (previous[name] === undefined) delete process.env[name]; else process.env[name] = previous[name];
  }
  await rm(directory, { recursive: true });
 } };
}

test("Pi changed session_start advances generation and discards old session identity", async () => {
 const f = await fixture();
 try {
  assert.equal(f.hello.generation, 1);
  f.state.session = randomUUID();
  f.handlers.get("session_start")!({}, f.context);
  const next = await f.wait("hello");
  assert.equal(next.generation, 2);
  assert.notEqual(next.ompSessionId, f.hello.ompSessionId);
 } finally { await f.close(); }
});

test("Pi Worker exposes read tools and Workbench tools and blocks execution aliases", async () => {
 const f = await fixture();
 try {
  assert.deepEqual(f.state.active, ["read", "to_manager", "terminal"]);
  for (const toolName of ["bash", "write", "edit", "task", "mcp__foreign", "codemode", "python"]) {
   const answer = f.handlers.get("tool_call")!({ toolName, toolCallId: randomUUID() });
   assert.equal(answer?.block, true, toolName);
  }
  assert.equal(f.handlers.get("tool_call")!({ toolName: "read", toolCallId: randomUUID() }), undefined);
  const direct = f.handlers.get("user_bash")!({ command: "touch forbidden" });
  assert.equal(direct.result.exitCode, 1);
  assert.match(direct.result.output, /terminal/);
 } finally { await f.close(); }
});

test("a Pi Worker subsession has neither local execution nor bridge tools", async () => {
 const f = await fixture();
 try {
  f.state.active = ["read", "bash", "write", "terminal", "to_manager", "mcp__foreign"];
  f.handlers.get("session_start")!({}, { ...f.context, agent: { kind: "sub" } });
  assert.deepEqual(f.state.active, ["read"]);
 } finally { await f.close(); }
});

test("Pi Manager keeps its tools and native bash path", async () => {
 const f = await fixture("manager");
 try {
  assert.equal(f.state.active.includes("bash"), true);
  assert.equal(f.handlers.get("user_bash")!({ command: "echo allowed" }), undefined);
  assert.equal(f.handlers.get("tool_call")!({ toolName: "write", toolCallId: randomUUID() }), undefined);
 } finally { await f.close(); }
});


test("Pi Worker preserves a draft and defers new delivery while paused", async () => {
 const f = await fixture();
 try {
  const envelope = () => JSON.stringify({ schemaVersion: 1, messageId: randomUUID(),
   deliveryAttemptId: randomUUID(), senderRole: "manager", sessionId: f.state.session,
   sessionGeneration: 1, taskId: randomUUID(), revisionId: randomUUID(), runId: randomUUID(),
   event: { type: "message", messageKind: "task", payload: { message: "Run once" } } });
  f.state.editor = "사용자 초안";
  f.reply({ kind: "deliver", requestId: "draft", envelope: envelope() });
  const draft = await f.wait("api_ack");
  assert.equal(draft.status, "deferred");
  assert.equal(f.state.editor, "사용자 초안");
  f.state.editor = "";
  f.reply({ kind: "pause", requestId: "pause" });
  await f.wait("api_ack");
  f.reply({ kind: "deliver", requestId: "paused", envelope: envelope() });
  const paused = await f.wait("api_ack");
  assert.equal(paused.status, "deferred");
  assert.match(paused.reason, /paused/);
 } finally { await f.close(); }
});
