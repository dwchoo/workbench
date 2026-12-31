import assert from "node:assert/strict";
import { randomUUID } from "node:crypto";
import { mkdtemp, rm } from "node:fs/promises";
import net from "node:net";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";
import extension from "../../omp_bridge/g3/bridge.ts";

test("Pi Manager keeps its work and recovery tools while refusing ambient and worker tools", async () => {
    const directory = await mkdtemp(join(tmpdir(), "wb-pi-manager-"));
    const socketPath = join(directory, "g3.sock");
    const sockets: net.Socket[] = [];
    const server = net.createServer(socket => sockets.push(socket));
    await new Promise<void>(resolve => server.listen(socketPath, resolve));
    const variables = {
        WORKBENCH_G3_BRIDGE_SOCKET: socketPath, WORKBENCH_G3_ROLE: "manager",
        WORKBENCH_G3_TOKEN: randomUUID(), WORKBENCH_G3_GENERATION: "1", WORKBENCH_AGENT_ENGINE: "pi",
    };
    const previous = Object.fromEntries(Object.keys(variables).map(name => [name, process.env[name]]));
    Object.assign(process.env, variables);
    const handlers = new Map<string, Function>();
    const allowed = ["read", "ls", "grep", "find", "bash", "edit", "write", "to_worker",
        "restart_worker", "workbench_status", "stop_survivor", "stop_command",
        "workbench_inbox", "workbench_records", "workbench_logs", "terminal"];
    let active = [...allowed, "task", "mcp__foreign", "to_manager"];
    try {
        extension({
            on: (name: string, handler: Function) => handlers.set(name, handler),
            registerTool: () => {},
            getActiveTools: () => active,
            setActiveTools: (names: string[]) => { active = names; },
        });
        handlers.get("session_start")!({}, {
            sessionManager: { getSessionId: () => randomUUID() }, isIdle: () => true,
            hasPendingMessages: () => false, ui: { getEditorText: () => "" },
        });
        assert.deepEqual(active, allowed);
        for (const name of ["task", "mcp__foreign", "to_manager"]) {
            const result = handlers.get("tool_call")!({ toolName: name, toolCallId: randomUUID() });
            assert.equal(result?.block, true, name);
        }
        assert.equal(handlers.get("tool_call")!({ toolName: "terminal", toolCallId: randomUUID() }), undefined);
        assert.equal(handlers.get("tool_call")!({ toolName: "to_worker", toolCallId: randomUUID() }), undefined);
        assert.equal(handlers.get("user_bash")!({ command: "echo allowed" }), undefined);
    } finally {
        handlers.get("session_shutdown")?.();
        for (const socket of sockets) socket.destroy();
        await new Promise<void>(resolve => server.close(() => resolve()));
        for (const name of Object.keys(variables)) {
            if (previous[name] === undefined) delete process.env[name];
            else process.env[name] = previous[name];
        }
        await rm(directory, { recursive: true });
    }
});

test("Pi Manager summary dispatch is deferred before the OMP SDK boundary", async () => {
    const directory = await mkdtemp(join(tmpdir(), "wb-pi-summary-"));
    const socketPath = join(directory, "g3.sock");
    let connection: net.Socket;
    const responses: any[] = [];
    const server = net.createServer(socket => {
        connection = socket;
        let pending = "";
        socket.on("data", chunk => {
            pending += chunk.toString();
            while (pending.includes("\n")) {
                const end = pending.indexOf("\n");
                const frame = JSON.parse(pending.slice(0, end));
                pending = pending.slice(end + 1);
                responses.push(frame);
            }
        });
    });
    await new Promise<void>(resolve => server.listen(socketPath, resolve));
    const variables = {
        WORKBENCH_G3_BRIDGE_SOCKET: socketPath, WORKBENCH_G3_ROLE: "manager",
        WORKBENCH_G3_TOKEN: randomUUID(), WORKBENCH_G3_GENERATION: "1", WORKBENCH_AGENT_ENGINE: "pi",
    };
    const previous = Object.fromEntries(Object.keys(variables).map(name => [name, process.env[name]]));
    Object.assign(process.env, variables);
    const handlers = new Map<string, Function>();
    try {
        extension({ on: (name: string, handler: Function) => handlers.set(name, handler),
            getActiveTools: () => [], setActiveTools: () => {} });
        handlers.get("session_start")!({}, {
            sessionManager: { getSessionId: () => randomUUID() }, isIdle: () => true,
            hasPendingMessages: () => false, ui: { getEditorText: () => "" },
        });
        const wait = async (kind: string) => {
            for (let count = 0; count < 100; count++) {
                const frame = responses.find(item => item.kind === kind);
                if (frame) return frame;
                await new Promise(resolve => setTimeout(resolve, 5));
            }
            throw new Error("missing " + kind);
        };
        const hello = await wait("hello");
        connection!.write(JSON.stringify({kind: "ready", sessionId: hello.ompSessionId, generation: 1}) + "\n");
        connection!.write(JSON.stringify({kind: "summary_request", requestId: "unverified"}) + "\n");
        const answer = await wait("api_ack");
        assert.equal(answer.reason, "pi_summary_unverified");
        assert.equal(answer.sent, false);
    } finally {
        handlers.get("session_shutdown")?.();
        connection!?.destroy();
        await new Promise<void>(resolve => server.close(() => resolve()));
        for (const name of Object.keys(variables)) {
            if (previous[name] === undefined) delete process.env[name];
            else process.env[name] = previous[name];
        }
        await rm(directory, { recursive: true });
    }
});
