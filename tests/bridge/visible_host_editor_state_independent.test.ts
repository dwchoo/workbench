// Independent bridge test: live editor_state reflects getEditorText() and deduplicates identical states.
import assert from "node:assert/strict";
import { randomUUID } from "node:crypto";
import { mkdtemp, rm } from "node:fs/promises";
import net from "node:net";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";
import extension from "../../omp_bridge/g3/bridge.ts";

test("bridge emits editor state only on empty/draft/unknown transitions and omits editorLength", async () => {
	const dir = await mkdtemp(join(tmpdir(), "wb-editor-state-"));
	const socketPath = join(dir, "g3.sock");
	const states: any[] = [];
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
				if (frame.kind === "hello") connectedResolve?.();
				if (frame.kind === "state") states.push(frame);
			}
		});
	});
	await new Promise<void>(resolve => server.listen(socketPath, resolve));
	const vars: Record<string, string> = {
		WORKBENCH_G3_BRIDGE_SOCKET: socketPath,
		WORKBENCH_G3_ROLE: "manager",
		WORKBENCH_G3_TOKEN: randomUUID(),
		WORKBENCH_G3_GENERATION: "1",
	};
	const prev = Object.fromEntries(Object.keys(vars).map(k => [k, process.env[k]]));
	Object.assign(process.env, vars);
	let editorMode: "empty" | "draft1" | "draft2" | "throw" = "empty";
	const handlers = new Map<string, Function>();
	extension({
		on: (name: string, fn: Function) => handlers.set(name, fn),
		registerTool: () => {},
		getActiveTools: () => [],
		setActiveTools: () => {},
	});
	const ctx = {
		sessionManager: { getSessionId: () => randomUUID() },
		isIdle: () => true,
		hasPendingMessages: () => false,
		ui: {
			getEditorText() {
				if (editorMode === "throw") throw new Error("unavailable");
				if (editorMode === "empty") return "";
				return editorMode;
			},
		},
	};
	try {
		handlers.get("session_start")!({}, ctx);
		await connected;
		const wait = (ms: number) => new Promise(r => setTimeout(r, ms));
		await wait(550);
		// Same empty state must not resend.
		assert.equal(states.length, 1);
		assert.equal(states[0].editorKnown, true);
		assert.equal(states[0].editorEmpty, true);
		assert.equal("editorLength" in states[0], false);

		// Transition empty -> draft sends once; changing draft text without changing state does not resend.
		editorMode = "draft1";
		await wait(550);
		assert.equal(states.length, 2);
		assert.equal(states[1].editorKnown, true);
		assert.equal(states[1].editorEmpty, false);
		assert.equal("editorLength" in states[1], false);
		editorMode = "draft2";
		await wait(550);
		assert.equal(states.length, 2);

		// Transition draft -> unknown (exception) -> empty sends each transition once.
		editorMode = "throw";
		await wait(550);
		assert.equal(states.length, 3);
		assert.equal(states[2].editorKnown, false);
		editorMode = "empty";
		await wait(550);
		assert.equal(states.length, 4);
		assert.equal(states[3].editorKnown, true);
		assert.equal(states[3].editorEmpty, true);
	} finally {
		handlers.get("session_shutdown")?.();
		for (const s of sockets) s.destroy();
		await new Promise<void>(resolve => server.close(() => resolve()));
		for (const k of Object.keys(vars)) {
			if (prev[k] === undefined) delete process.env[k];
			else process.env[k] = prev[k];
		}
		await rm(dir, { recursive: true, force: true });
	}
});
