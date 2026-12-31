// P2-G independent bridge tests: Manager & Worker terminal tool registration,
// observe/commands/epoch validation, role separation and no-bash-fallback guidance.
import assert from "node:assert/strict";
import { randomUUID } from "node:crypto";
import { mkdtemp, rm } from "node:fs/promises";
import net from "node:net";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";
import extension from "../../omp_bridge/g3/bridge.ts";

async function mountRole(role: "manager" | "worker", engine: "omp" | "pi" = "omp") {
	const dir = await mkdtemp(join(tmpdir(), `wb-p2g-${role}-${engine}-`));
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
						? { status: "ok", epoch: randomUUID(), manual_shared: role === "manager", output_tail: "live-mem",
							log_path: "/secret/log", log_format: "segmented-v1", raw_log_ref: "ref",
							read_command: "wb logs raw", raw_source_status: "ok", raw_source_error: null }
						: { status: "exited", exit_code: 0, output_tail: "ran-ok",
							log_path: "/secret/cmd.log", read_command: "wb logs raw" };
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
	let active = ["read", "ls", "grep", "find", "bash", "edit", "write", "to_worker", "to_manager",
		"terminal", "restart_worker", "workbench_status", "stop_survivor", "stop_command",
		"workbench_inbox", "workbench_records", "workbench_logs"];
	const sentMessages: string[] = [];
	const pi = {
		on: (name: string, fn: Function) => handlers.set(name, fn),
		registerTool: (tool: any) => tools.set(tool.name, tool),
		getActiveTools: () => active,
		setActiveTools: (names: string[]) => { active = names; },
		async sendUserMessage(text: string) { sentMessages.push(text); },
	};
	extension(pi);
	const sessionId = randomUUID();
	const ctx = {
		sessionManager: { getSessionId: () => sessionId },
		isIdle: () => true, hasPendingMessages: () => false, ui: { getEditorText: () => "" },
	};
	handlers.get("session_start")!({}, ctx);
	await connected;
	return {
		tools, handlers, received, sentMessages, sockets, ctx, sessionId, getActive: () => active,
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

const empty = { command: null, stop: null, observe: null, cursor: null, epoch: null, commands: null };

test("P2-G: Pi and OMP Manager run directly without approval, reject commands batch, and strip archive fields", async () => {
	for (const engine of ["omp", "pi"] as const) {
		const mgr = await mountRole("manager", engine);
		try {
			assert.ok(mgr.tools.has("terminal"), `${engine} manager must register terminal`);
			assert.ok(mgr.getActive().includes("terminal"), `${engine} manager active tools include terminal`);
			const desc: string = mgr.tools.get("terminal").description;
			assert.match(desc, /bash/i, "description warns against bash fallback");
			assert.match(desc, /no separate command approval/i);
			assert.match(desc, /observe:true/i);
			assert.match(desc, /explicitly requests archival lookup/i);

			const obs = await mgr.tools.get("terminal").execute("c1", { ...empty, observe: true }, undefined, undefined, mgr.ctx);
			assert.equal(obs.details.status, "ok", JSON.stringify(obs.details));
			assert.equal(obs.details.output_tail, "live-mem");
			for (const hidden of ["log_path", "log_format", "raw_log_ref", "read_command", "raw_source_status", "raw_source_error"]) {
				assert.equal(hidden in obs.details, false, `${hidden} must be stripped from automatic view`);
			}

			// Direct command with epoch executes without approval and strips archive fields.
			const epoch = randomUUID();
			const run = await mgr.tools.get("terminal").execute("c2", { ...empty, epoch, command: "echo hi" }, undefined, undefined, mgr.ctx);
			assert.equal(run.details.status, "exited");
			assert.equal(run.details.output_tail, "ran-ok");
			assert.equal("log_path" in run.details, false);
			assert.equal("read_command" in run.details, false);

			// Deprecated commands batch is refused locally without reaching backend.
			const before = mgr.received.filter(f => f.kind === "tool_request").length;
			const batch = await mgr.tools.get("terminal").execute("c2b", { ...empty, epoch, commands: ["echo hi"] }, undefined, undefined, mgr.ctx);
			assert.deepEqual(batch.details, { status: "rejected", reason: "approval_not_required" });
			assert.equal(mgr.received.filter(f => f.kind === "tool_request").length, before);

			// Mixed observe + command is rejected before reaching backend.
			const bad = await mgr.tools.get("terminal").execute("c3", { ...empty, observe: true, command: "ls" }, undefined, undefined, mgr.ctx);
			assert.deepEqual(bad.details, { status: "rejected", reason: "invalid_arguments" });
			assert.equal(mgr.received.filter(f => f.kind === "tool_request").length, before);

			// Notice strips archive fields while keeping memory fields.
			const noticeId = randomUUID();
			mgr.sockets[0].write(JSON.stringify({
				kind: "notice", requestId: "n1",
				notice: { notice_id: noticeId, type: "terminal_done", command_id: randomUUID(),
					status: "exited", exit_code: 0, output_tail: "done-mem",
					log_path: "/secret/n.log", read_command: "wb logs raw" },
			}) + "\n");
			await new Promise(resolve => setTimeout(resolve, 40));
			assert.equal(mgr.sentMessages.length, 1);
			const delivered = JSON.parse(mgr.sentMessages[0]);
			assert.equal(delivered.output_tail, "done-mem");
			assert.equal("log_path" in delivered, false);
			assert.equal("read_command" in delivered, false);

			// Worker report delivery strips archive fields from commands_run while keeping command_id and spec verbatim.
			const reportCmdId = randomUUID();
			const envelope = JSON.stringify({
				schemaVersion: 1,
				messageId: randomUUID(),
				deliveryAttemptId: randomUUID(),
				senderRole: "worker",
				sessionId: mgr.sessionId,
				sessionGeneration: 1,
				taskId: randomUUID(),
				event: {
					type: "message",
					messageKind: "report",
					payload: {
						kind: "done", summary: "ok",
						commands_run: [{ command_id: reportCmdId, command: "pytest", exit_code: 0,
							log_path: "/secret/r.log", read_command: "wb logs raw" }],
						spec: { execution: { log_path: "keep-business-spec" } },
					},
				},
			});
			mgr.sockets[0].write(JSON.stringify({ kind: "deliver", requestId: "d1", envelope }) + "\n");
			await new Promise(resolve => setTimeout(resolve, 40));
			assert.equal(mgr.sentMessages.length, 2);
			const report = JSON.parse(mgr.sentMessages[1]);
			assert.equal(report.payload.commands_run[0].command_id, reportCmdId);
			assert.equal("log_path" in report.payload.commands_run[0], false);
			assert.equal("read_command" in report.payload.commands_run[0], false);
			assert.equal(report.payload.spec.execution.log_path, "keep-business-spec");
		} finally {
			await mgr.close();
		}
	}

	const wrk = await mountRole("worker", "omp");
	try {
		assert.ok(wrk.tools.has("terminal"));
		const badBatch = await wrk.tools.get("terminal").execute("w1", {
			...empty, epoch: randomUUID(), commands: ["echo forbidden"],
		}, undefined, undefined, wrk.ctx);
		assert.deepEqual(badBatch.details, { status: "rejected", reason: "approval_not_required" });
		assert.equal(wrk.received.filter(f => f.kind === "tool_request").length, 0);
	} finally {
		await wrk.close();
	}
});
