// Independent RED tests for multi-tab Shell routing in bridge.ts:
// terminal(shell_id, shell_generation, task_id, ...), to_worker(shell_id),
// null compatibility, invalid target refusal and notice metadata preservation.
import assert from "node:assert/strict";
import { randomUUID } from "node:crypto";
import { mkdtemp, rm } from "node:fs/promises";
import net from "node:net";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";
import extension from "../../omp_bridge/g3/bridge.ts";

async function mountRole(role: "manager" | "worker", engine: "omp" | "pi" = "omp") {
	const dir = await mkdtemp(join(tmpdir(), `wb-tabs-${role}-${engine}-`));
	const socketPath = join(dir, "g3.sock");
	const received: any[] = [];
	const sockets: net.Socket[] = [];
	let connectedResolve: (() => void) | undefined;
	const connected = new Promise<void>(resolve => { connectedResolve = resolve; });
	const server = net.createServer(socket => {
		sockets.push(socket);
		let buf = "";
		socket.on("data", chunk => {
			buf += chunk.toString("utf8");
			const lines = buf.split("\n");
			buf = lines.pop() ?? "";
			for (const line of lines) {
				if (!line.trim()) continue;
				const frame = JSON.parse(line);
				received.push(frame);
				if (frame.kind === "hello") {
					connectedResolve?.();
				} else if (frame.kind === "tool_request") {
					const reply = frame.args?.observe
						? { status: "ok", epoch: randomUUID(), manual_shared: false,
							shell_tabs: [{ shell_id: "main", generation: 1, kind: "local", state: "ready" }] }
						: { status: "exited", exit_code: 0, output_tail: "ok",
							log_path: "/secret/tab.log", read_command: "wb logs raw" };
					socket.write(JSON.stringify({ kind: "tool_result", requestId: frame.requestId, toolCallId: frame.toolCallId, result: reply }) + "\n");
				}
			}
		});
	});
	await new Promise<void>(resolve => server.listen(socketPath, resolve));
	const vars: Record<string, string> = {
		WORKBENCH_G3_BRIDGE_SOCKET: socketPath,
		WORKBENCH_G3_ROLE: role,
		WORKBENCH_G3_TOKEN: randomUUID(),
		WORKBENCH_G3_GENERATION: "1",
		WORKBENCH_AGENT_ENGINE: engine,
	};
	const prev = Object.fromEntries(Object.keys(vars).map(k => [k, process.env[k]]));
	Object.assign(process.env, vars);
	const tools = new Map<string, any>();
	const handlers = new Map<string, Function>();
	const sentMessages: string[] = [];
	let active = ["read", "ls", "grep", "find", "bash", "edit", "write", "to_worker", "to_manager",
		"terminal", "restart_worker", "workbench_status", "stop_survivor", "stop_command",
		"workbench_inbox", "workbench_records", "workbench_logs"];
	extension({
		on: (name: string, fn: Function) => handlers.set(name, fn),
		registerTool: (tool: any) => tools.set(tool.name, tool),
		getActiveTools: () => active,
		setActiveTools: (names: string[]) => { active = names; },
		async sendUserMessage(text: string) { sentMessages.push(text); },
	});
	const sessionId = randomUUID();
	const ctx = {
		sessionManager: { getSessionId: () => sessionId },
		isIdle: () => true, hasPendingMessages: () => false, ui: { getEditorText: () => "" },
	};
	handlers.get("session_start")!({}, ctx);
	await connected;
	return {
		tools, received, sentMessages, sockets, ctx,
		toolRequests: () => received.filter(f => f.kind === "tool_request"),
		async close() {
			handlers.get("session_shutdown")?.();
			for (const s of sockets) s.destroy();
			await new Promise<void>(resolve => server.close(() => resolve()));
			for (const k of Object.keys(vars)) {
				if (prev[k] === undefined) delete process.env[k];
				else process.env[k] = prev[k];
			}
			await rm(dir, { recursive: true, force: true });
		},
	};
}

const emptyTerminal = {
	command: null, stop: null, observe: null, cursor: null, epoch: null, commands: null,
	shell_id: null, shell_generation: null, task_id: null,
};

test("shell tabs: Pi and OMP Manager/Worker expose nullable routing fields and preserve metadata", async () => {
	const tabId = randomUUID();
	const taskId = randomUUID();
	const epoch = randomUUID();

	for (const engine of ["omp", "pi"] as const) {
		const mgr = await mountRole("manager", engine);
		try {
			const term = mgr.tools.get("terminal")!;
			for (const key of ["shell_id", "shell_generation", "task_id"]) {
				assert.ok(key in term.parameters.properties, `${engine} terminal schema missing ${key}`);
				assert.ok(term.parameters.required.includes(key), `${engine} terminal strict schema must require nullable ${key}`);
				assert.ok(term.parameters.properties[key].type.includes("null"), `${key} must be nullable`);
			}
			const toWorker = mgr.tools.get("to_worker")!;
			assert.ok("shell_id" in toWorker.parameters.properties, `${engine} to_worker schema missing shell_id`);
			assert.ok(toWorker.parameters.properties.shell_id.type.includes("null"));

			// observe:true preserves shell_tabs list and forwards shell_id/shell_generation.
			const obs = await term.execute("m-obs", { ...emptyTerminal, observe: true, shell_id: tabId, shell_generation: 2 },
				undefined, undefined, mgr.ctx);
			assert.equal(obs.details.status, "ok");
			assert.equal(obs.details.shell_tabs[0].shell_id, "main");
			const obsReq = mgr.toolRequests().at(-1);
			assert.equal(obsReq.args.shell_id, tabId);
			assert.equal(obsReq.args.shell_generation, 2);

			// Invalid target shapes are rejected locally without sending a frame.
			const before = mgr.toolRequests().length;
			for (const bad of [
				{ ...emptyTerminal, observe: true, shell_id: "not-a-uuid" },
				{ ...emptyTerminal, observe: true, shell_id: tabId, shell_generation: 0 },
				{ ...emptyTerminal, observe: true, shell_id: tabId, shell_generation: 1.5 },
				{ ...emptyTerminal, observe: true, shell_id: tabId, shell_generation: "2" },
				{ ...emptyTerminal, command: "echo no", epoch, task_id: "not-a-uuid" },
			]) {
				const res = await term.execute("m-bad", bad, undefined, undefined, mgr.ctx);
				assert.deepEqual(res.details, { status: "rejected", reason: "invalid_arguments" }, JSON.stringify(bad));
			}
			assert.equal(mgr.toolRequests().length, before, "invalid targets must not reach backend");

			// to_worker forwards explicit shell_id ("main" or UUID) and null compatibility.
			await toWorker.execute("tw-1", { kind: "work", message: "run on main", shell_id: "main",
				spec: { goal: "g", paths: [] } }, undefined, undefined, mgr.ctx);
			assert.equal(mgr.toolRequests().at(-1).args.shell_id, "main");
			await toWorker.execute("tw-2", { kind: "work", message: "run on tab2", shell_id: tabId,
				spec: { goal: "g", paths: [] } }, undefined, undefined, mgr.ctx);
			assert.equal(mgr.toolRequests().at(-1).args.shell_id, tabId);
			const twBefore = mgr.toolRequests().length;
			const twBad = await toWorker.execute("tw-bad", { kind: "work", message: "bad", shell_id: "bad-id",
				spec: { goal: "g", paths: [] } }, undefined, undefined, mgr.ctx);
			assert.deepEqual(twBad.details, { status: "rejected", reason: "invalid_arguments" });
			assert.equal(mgr.toolRequests().length, twBefore);
		} finally {
			await mgr.close();
		}
	}

	const wrk = await mountRole("worker", "omp");
	try {
		const term = wrk.tools.get("terminal")!;
		assert.ok("task_id" in wrk.tools.get("to_manager")!.parameters.properties);

		// Explicit shell_id + shell_generation + task_id + epoch forwarded; archive fields stripped.
		const run = await term.execute("w-run", { ...emptyTerminal, command: "echo hi", epoch,
			shell_id: tabId, shell_generation: 3, task_id: taskId }, undefined, undefined, wrk.ctx);
		assert.equal(run.details.status, "exited");
		assert.equal("log_path" in run.details, false);
		const runReq = wrk.toolRequests().at(-1);
		assert.equal(runReq.args.shell_id, tabId);
		assert.equal(runReq.args.shell_generation, 3);
		assert.equal(runReq.args.task_id, taskId);
		assert.equal(runReq.args.epoch, epoch);

		// Null omission compatibility still forwards cleanly.
		await term.execute("w-legacy", { ...emptyTerminal, command: "echo legacy" }, undefined, undefined, wrk.ctx);
		assert.equal(wrk.toolRequests().at(-1).args.command, "echo legacy");

		// Notice preserves shell_id, task_id and run_id while stripping log_path/read_command.
		const runId = randomUUID();
		wrk.sockets[0].write(JSON.stringify({
			kind: "notice", requestId: "n1",
			notice: { notice_id: randomUUID(), type: "terminal_done", command_id: randomUUID(),
				shell_id: tabId, task_id: taskId, run_id: runId, status: "exited", exit_code: 0,
				output_tail: "done-mem", log_path: "/secret/n.log", read_command: "wb logs raw" },
		}) + "\n");
		await new Promise(resolve => setTimeout(resolve, 40));
		assert.equal(wrk.sentMessages.length, 1);
		const delivered = JSON.parse(wrk.sentMessages[0]);
		assert.equal(delivered.shell_id, tabId);
		assert.equal(delivered.task_id, taskId);
		assert.equal(delivered.run_id, runId);
		assert.equal("log_path" in delivered, false);
		assert.equal("read_command" in delivered, false);
	} finally {
		await wrk.close();
	}
});

test("shell tabs: empty string unused shell_id/task_id allowed by schema and omitted on wire", async () => {
	const tabId = randomUUID();
	const mgr = await mountRole("manager", "omp");
	try {
		const term = mgr.tools.get("terminal")!;
		const toWorker = mgr.tools.get("to_worker")!;
		const termShellPattern = new RegExp(term.parameters.properties.shell_id.pattern);
		const termTaskPattern = new RegExp(term.parameters.properties.task_id.pattern);
		const twShellPattern = new RegExp(toWorker.parameters.properties.shell_id.pattern);
		assert.equal(termShellPattern.test(""), true, "terminal.shell_id schema must accept empty string");
		assert.equal(termTaskPattern.test(""), true, "terminal.task_id schema must accept empty string");
		assert.equal(twShellPattern.test(""), true, "to_worker.shell_id schema must accept empty string");
		assert.equal(termShellPattern.test("bad-id"), false);
		assert.equal(termTaskPattern.test("bad-id"), false);
		assert.equal(twShellPattern.test("bad-id"), false);
		assert.equal(termShellPattern.test("main"), true);
		assert.equal(termShellPattern.test(tabId), true);
		assert.equal(twShellPattern.test("main"), true);
		assert.equal(twShellPattern.test(tabId), true);

		const obs = await term.execute("m-empty-obs", { ...emptyTerminal, observe: true, shell_id: "", task_id: "" },
			undefined, undefined, mgr.ctx);
		assert.equal(obs.details.status, "ok", JSON.stringify(obs.details));
		const obsArgs = mgr.toolRequests().at(-1).args;
		assert.equal("shell_id" in obsArgs, false, "blank shell_id must be omitted on wire");
		assert.equal("task_id" in obsArgs, false, "blank task_id must be omitted on wire");

		await toWorker.execute("tw-empty", { kind: "work", message: "default", shell_id: "",
			spec: { goal: "g", paths: [] } }, undefined, undefined, mgr.ctx);
		assert.equal("shell_id" in mgr.toolRequests().at(-1).args, false, "blank to_worker.shell_id must be omitted on wire");
	} finally {
		await mgr.close();
	}
});
