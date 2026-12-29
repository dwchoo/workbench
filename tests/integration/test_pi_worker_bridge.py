"""Real Pi and G3 Unix transport with a local scripted provider and isolated HOME.

No user credentials or model service. Backend terminal authority is covered separately.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import tempfile
import threading
import time
import unittest
from uuid import uuid4

from cw16_harness import ScriptedProvider, Turn, tools, MODEL_ID

ROOT = Path(__file__).resolve().parents[2]
PI = shutil.which("pi")


@unittest.skipUnless(PI, "installed Pi is required for the runtime bridge check")
class PiWorkerBridgeTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="wb-pi-wire-", dir="/var/tmp")
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.provider = ScriptedProvider(default=Turn(text="Finished"))
        self.addCleanup(self.provider.close)
        self.frames = []
        self.rpc_frames = []
        self.errors = []
        self.connections = []
        self.condition = threading.Condition()
        self.server = socket.socket(socket.AF_UNIX)
        self.server.bind(str(self.root / "bridge.sock"))
        self.server.listen(3)
        self.server.settimeout(0.2)
        self.addCleanup(self.server.close)
        self.stopping = threading.Event()
        self.addCleanup(self.stopping.set)
        self.reader = threading.Thread(target=self.accept, daemon=True)
        self.reader.start()
        self.addCleanup(lambda: self.reader.join(2))
        agent = self.root / "agent"
        agent.mkdir()
        (agent / "models.json").write_text(json.dumps({"providers": {
            self.provider.name: {"baseUrl": f"http://127.0.0.1:{self.provider.port}/v1",
                "api": "openai-completions", "apiKey": "local-fixture",
                "models": [{"id": MODEL_ID, "name": MODEL_ID, "contextWindow": 32768, "maxTokens": 1024}]}}}))
        env = {"HOME": str(self.root), "PATH": os.environ["PATH"], "LANG": "C.UTF-8", "TERM": "dumb",
            "HTTPS_PROXY": "http://127.0.0.1:1", "HTTP_PROXY": "http://127.0.0.1:1",
            "NO_PROXY": "127.0.0.1,localhost", "WORKBENCH_AGENT_ENGINE": "pi",
            "WORKBENCH_PI_ISOLATION_PROBE": "1", "WORKBENCH_G3_ROLE": "worker",
            "WORKBENCH_G3_GENERATION": "1", "WORKBENCH_G3_TOKEN": "fixture",
            "WORKBENCH_G3_BRIDGE_SOCKET": str(self.root / "bridge.sock")}
        argv = [PI, "--agent-dir", str(agent), "--no-approve", "--no-context-files", "--no-mcp",
            "--no-extensions", "--no-themes", "--no-prompt-templates", "--no-skills",
            "--tools", "read,ls,grep,find,to_manager,terminal,workbench_records,workbench_logs,bash,write",
            "--model", self.provider.model, "-e", str(ROOT / "omp_bridge/g3/bridge.ts"),
            "--mode", "rpc", "--no-session"]
        self.stderr = tempfile.TemporaryFile()
        self.addCleanup(self.stderr.close)
        self.process = subprocess.Popen(argv, cwd=self.root, env=env, stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=self.stderr, start_new_session=True)
        self.addCleanup(self.stop)
        self.rpc_reader = threading.Thread(target=self.read_rpc, daemon=True)
        self.rpc_reader.start()
        self.hello = self.wait(self.frames, lambda f: f.get("kind") == "hello")
        self.wait(self.frames, lambda f: f.get("kind") == "state" and f.get("editorEmpty") is True)
        self.wait(self.frames, lambda f: f.get("tool") == "workbench_records")

    def stop(self):
        if self.process.poll() is None:
            os.killpg(self.process.pid, signal.SIGKILL)
        self.process.wait(timeout=5)
        for connection in self.connections:
            connection.close()
        self.process.stdin.close()
        self.process.stdout.close()
        self.rpc_reader.join(2)

    def append(self, values, frame):
        with self.condition:
            values.append(frame)
            self.condition.notify_all()

    def accept(self):
        while not self.stopping.is_set():
            try:
                connection, _ = self.server.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            self.connections.append(connection)
            def read(connection=connection):
                try:
                    with connection.makefile("rb") as stream:
                        for line in stream:
                            body = json.loads(line)
                            self.append(self.frames, body)
                            if body.get("kind") == "hello":
                                connection.sendall((json.dumps({"kind": "ready", "sessionId": body["ompSessionId"],
                                    "generation": body["generation"]}) + "\n").encode())
                            if body.get("kind") == "tool_request":
                                result = {"status": "ok", "records": []} if body["tool"] == "workbench_records" else {"status": "accepted"}
                                connection.sendall((json.dumps({"kind": "tool_result", "requestId": body["requestId"],
                                    "toolCallId": body["toolCallId"], "result": result}) + "\n").encode())
                except (OSError, ValueError):
                    pass
            threading.Thread(target=read, daemon=True).start()

    def read_rpc(self):
        for line in self.process.stdout:
            try:
                self.append(self.rpc_frames, json.loads(line))
            except ValueError:
                pass

    def wait(self, values, predicate, timeout=12):
        until = time.monotonic() + timeout
        with self.condition:
            while time.monotonic() < until:
                for value in values:
                    if predicate(value):
                        return value
                self.condition.wait(min(0.2, until - time.monotonic()))
        self.stderr.seek(0)
        self.fail(f"Pi bridge timeout, exit={self.process.poll()}, frames={values[-8:]}, stderr={self.stderr.read()[-1200:]!r}")

    def send(self, frame):
        self.connections[-1].sendall((json.dumps(frame) + "\n").encode())

    def rpc(self, frame):
        self.process.stdin.write((json.dumps(frame) + "\n").encode())
        self.process.stdin.flush()
        return self.wait(self.rpc_frames, lambda f: f.get("id") == frame["id"])

    def test_pi_worker_limits_tools_executes_one_handoff_and_switches_without_replay(self):
        observed = self.wait(self.rpc_frames, lambda f: f.get("type") == "workbench_pi_isolation")
        self.assertEqual(observed["contextFiles"], [])
        self.assertEqual(observed["tools"], ["find", "grep", "ls", "read", "terminal", "to_manager", "workbench_logs", "workbench_records"])
        forbidden = self.root / "forbidden"
        direct = self.rpc({"id": "bash", "type": "bash", "command": f"touch {forbidden}"})
        self.assertEqual(direct["data"]["exitCode"], 1)
        self.assertFalse(forbidden.exists())
        task_id = str(uuid4())
        self.provider.on(lambda r: r.injected is not None and not r.tool_results,
            tools(("terminal", {"command": "printf approved"}, "terminal-once")), role="worker", once=True)
        self.provider.on(lambda r: "terminal-once" in r.tool_results,
            tools(("to_manager", {"kind": "done", "message": "Finished once", "task_id": task_id}, "report-once")), role="worker", once=True)
        envelope = {"schemaVersion": 1, "messageId": str(uuid4()), "deliveryAttemptId": str(uuid4()),
            "senderRole": "manager", "sessionId": self.hello["ompSessionId"], "sessionGeneration": 1,
            "taskId": task_id, "revisionId": str(uuid4()), "runId": str(uuid4()),
            "event": {"type": "message", "messageKind": "task", "payload": {"message": "Report once"}}}
        self.send({"kind": "deliver", "requestId": "deliver-1", "envelope": json.dumps(envelope)})
        self.wait(self.frames, lambda f: f.get("kind") == "omp_event" and f.get("name") == "delivery_omp_processed")
        reports = [f for f in self.frames if f.get("kind") == "tool_request" and f.get("tool") == "to_manager"]
        commands = [f for f in self.frames if f.get("kind") == "tool_request" and f.get("tool") == "terminal"]
        self.assertEqual(len(commands), 1)
        self.assertEqual(commands[0]["args"], {"command": "printf approved"})
        self.assertEqual(len(reports), 1)
        self.assertEqual(reports[0]["args"]["task_id"], task_id)
        self.send({"kind": "deliver", "requestId": "deliver-2", "envelope": json.dumps(envelope)})
        repeated = self.wait(self.frames, lambda f: f.get("kind") == "api_ack" and f.get("requestId") == "deliver-2")
        self.assertEqual(repeated["status"], "duplicate_api_accepted")
        self.assertEqual(self.provider.snapshot()["requests"], {"worker": 3})
        switched = self.rpc({"id": "new", "type": "new_session"})
        self.assertTrue(switched["success"])
        new_hello = self.wait(self.frames, lambda f: f.get("kind") == "hello"
            and f.get("ompSessionId") != self.hello["ompSessionId"])
        self.assertNotEqual(new_hello["ompSessionId"], self.hello["ompSessionId"])
        self.send({"kind": "deliver", "requestId": "old-session", "envelope": json.dumps(envelope)})
        stale = self.wait(self.frames, lambda f: f.get("kind") == "api_ack" and f.get("requestId") == "old-session")
        self.assertEqual(stale["status"], "rejected")
        self.assertEqual(self.provider.snapshot()["requests"], {"worker": 3})
        self.assertEqual(self.provider.errors, [])


if __name__ == "__main__":
    unittest.main()
