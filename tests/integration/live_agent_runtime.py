"""Opt-in live Pi or OMP Manager + Pi Worker smoke through the product PTY and local CW-16 provider.

Run from the repository root with an isolated report directory::

    WB_LIVE_CW16=1 WB_CW16_REPORT_DIR=/var/tmp/wb-ar02-reports \
      PYTHONPATH=src:tests/integration .venv/bin/python -m unittest \
      tests/integration/live_agent_runtime.py -v

No model or provider outside the test's loopback ScriptedProvider is contacted.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import cw16_harness as h  # noqa: E402
import cw16_flow_rig as fr  # noqa: E402
from cw16_flow_rig import Rig, spec  # noqa: E402


SKIP = fr.skip_reason()


@unittest.skipIf(SKIP, SKIP or "")
class LiveAgentRuntime(unittest.TestCase):
    def setUp(self) -> None:
        self.pi = h.find_tool("pi")
        self.node = shutil.which("node")
        if not self.pi:
            self.skipTest("Pi is not installed")
        if not self.node:
            self.skipTest("node is not on PATH for the Pi launcher")

    def test_omp_manager_pi_worker_handoff_duplicate_and_restart(self) -> None:
        self._exercise("omp")

    def test_pi_manager_pi_worker_handoff_duplicate_and_restart(self) -> None:
        self._exercise("pi")

    def _exercise(self, manager: str) -> None:
        rig = Rig(self, f"agent-runtime-{manager}-manager")
        pi_only = manager == "pi"
        login = rig.sb.home / ".pi/agent/auth.json"
        login.parent.mkdir(mode=0o700, parents=True)
        login.write_text("{}")
        login.chmod(0o600)
        agent_dir = rig.sb.data / "pi-worker" / "agent"
        agent_dir.mkdir(parents=True, mode=0o700)
        (agent_dir / "models.json").write_text(json.dumps({
            "providers": {
                rig.p.name: {
                    "baseUrl": f"http://127.0.0.1:{rig.p.port}/v1",
                    "api": "openai-completions",
                    "apiKey": "dummy",
                    "models": [{
                        "id": h.MODEL_ID,
                        "name": "CW-16 scripted",
                        "contextWindow": 32768,
                        "maxTokens": 1024,
                    }],
                },
            },
        }, indent=2))

        # OMP, Pi and Pi's node runtime are explicit in the private child environment.
        node_dir = str(Path(self.node).resolve().parent)
        rig.sb.env["PATH"] = os.pathsep.join((
            node_dir,
            str(Path(self.pi).resolve().parent),
            str(Path(rig.sb.omp).resolve().parent),
            "/usr/bin",
            "/bin",
        ))

        if pi_only:
            manager_dir = rig.sb.data / "pi-manager" / "agent"
            manager_dir.mkdir(parents=True, mode=0o700)
            shutil.copyfile(agent_dir / "models.json", manager_dir / "models.json")
            # Move the shared harness's OMP fixture aside to exercise a fresh Pi-only start.
            h.omp_root(rig.sb.data).rename(rig.sb.root / "unused-omp-fixture")
            rig.sb.env["WORKBENCH_OMP"] = "/absent/omp"
            rig.sb.env["PATH"] = os.pathsep.join((node_dir, "/usr/bin", "/bin"))

        command = "sleep 2; printf 'PI_WORKER_ONCE\\n' >> pi-worker-once.txt"
        state: dict = {"terminal_calls": []}

        def manager_response(request: h.Request):
            if (request.injected is None and request.last_role == "user"
                    and request.last_text.endswith("ar02-pi-dispatch")):
                state["dispatch"] = rig.to_worker(
                    kind="work",
                    message="Run the one authorized command and report done.",
                    spec=spec("AR-02 scripted Pi worker smoke", ["pi-worker-once.txt"]),
                    commands=[command],
                )
                if pi_only:
                    state["dispatch"] = pi_call(state["dispatch"])
                return h.tools(state["dispatch"])

            dispatch = state.get("dispatch")
            if dispatch and request.last_role == "tool":
                matching = [(call_id, result) for call_id, result in request.tool_results.items()
                            if call_id == dispatch[2] or call_id.startswith(dispatch[2] + "_dup")]
                if matching and not state.get("duplicate_sent"):
                    state["duplicate_sent"] = True
                    return h.tools(dispatch)
                if matching and state.get("duplicate_sent") and "duplicate_result" not in state:
                    state["duplicate_result"] = matching[-1][1]
                    return "duplicate dispatch reply observed"
            return None

        rig.p.on(lambda request: True, manager_response, role="manager", name="ar02-manager-dispatch")

        def pi_call(call):
            # The OMP fixture supplies an extra intent field outside the Pi tool schema.
            name, args, call_id = call
            return name, {key: value for key, value in args.items() if key != "i"}, call_id

        def worker_response(request: h.Request):
            injected = request.injected or {}
            if injected.get("kind") == "task" and "terminal" not in state:
                state["task_id"] = injected.get("task_id")
                state["terminal"] = pi_call(rig.terminal(command))
                state["terminal_calls"].append(state["terminal"])
                return h.tools(state["terminal"])

            terminal = state.get("terminal")
            if terminal and terminal[2] in request.tool_results and "report" not in state:
                state["terminal_result"] = request.tool_results[terminal[2]]
                state["report"] = rig.to_manager(
                    kind="done",
                    message="Pi worker ran the authorized command once.",
                    task_id=state["task_id"],
                )
                return h.tools(pi_call(state["report"]))

            report = state.get("report")
            if report and report[2] in request.tool_results:
                state["report_result"] = request.tool_results[report[2]]
                return "done report delivered"
            return None

        rig.p.on(lambda request: True, worker_response, role="worker", name="ar02-pi-worker")
        after_restart = rig.p.on(
            lambda request: (request.injected is None and request.last_role == "user"
                             and request.last_text.endswith("ar02-pi-after-restart")),
            "Pi worker is ready after restart.", role="worker", once=True, name="ar02-pi-after-restart")

        # Exercise the actual CLI, backend and attached product UI, not a mocked launcher seam.
        flags = ["--pi", self.pi, "--worker-model", rig.p.model]
        if pi_only:
            started = rig.sb.cli("start", "--data-dir", str(rig.sb.data), "--no-attach", *flags,
                                 "--manager-engine", "pi", "--manager-model", rig.p.model, timeout=180)
        else:
            started = rig.sb.start(*flags)
        self.assertEqual(started.returncode, 0, started.stdout[-1000:] + started.stderr[-1000:])
        ready = rig.sb.wait_ready()
        rig.sb.remember(ready)
        isolation = rig.sb.wait_status(
            lambda snap: snap.get('omp_isolation', {}).get('state') != 'pending',
            90, 'both engine isolation checks',
        )['omp_isolation']
        worker_check = isolation['roles']['worker']
        self.assertTrue(worker_check['ok'], {key: worker_check.get(key) for key in ('error', 'leaks')})
        self.assertEqual(worker_check['observed']['skills'], ['to-manager'])
        self.assertEqual(worker_check['observed']['model'], rig.p.model)
        rig.ui = rig.sb.ui(label="agent-runtime-pi-worker-ui")

        self.assertEqual(ready["backend"]["engines"], {"manager": manager, "worker": "pi"})
        if pi_only:
            self.assertFalse(h.omp_root(rig.sb.data).exists())
            manager_check = isolation["roles"]["manager"]
            self.assertTrue(manager_check["ok"], manager_check.get("error"))
            self.assertEqual(manager_check["observed"]["model"], rig.p.model)
            self.assertTrue(rig.ui.wait_text("MANAGER PI", 15), rig.ui.excerpt("MANAGER"))
        self.assertTrue(rig.ui.wait_text("WORKER PI", 15), rig.ui.excerpt("WORKER"))
        self.assertTrue(rig.pause()["automation"]["paused"])
        self.assertFalse(rig.resume()["automation"]["paused"])
        # Start with a non-empty composer and verify the Manager cannot clobber it.
        draft = "ar02-pi-draft"
        rig.say("worker_omp", draft, enter=False)
        rig.say("manager_omp", "ar02-pi-dispatch")
        self.assertTrue(rig.pump_until(
            lambda: "dispatch" in state and rig.result(state["dispatch"]) is not None, 60),
            {"state": list(state), "provider": rig.p.snapshot()})
        dispatched = rig.result(state["dispatch"])
        self.assertEqual(dispatched.get("status"), "dispatched", dispatched)

        self.assertTrue(rig.pump_until(lambda: "duplicate_result" in state, 60),
                        {"state": list(state), "provider": rig.p.snapshot()})
        duplicate = state["duplicate_result"]
        if duplicate != dispatched:
            self.assertEqual(duplicate.get("status"), "worker_busy", duplicate)
            self.assertEqual((duplicate.get("task") or {}).get("task_id"), dispatched.get("task_id"), duplicate)

        rig.pump(2)
        self.assertFalse(rig.injected("worker"), "Worker draft must defer automatic handoff")
        self.assertFalse((rig.sb.project / "pi-worker-once.txt").exists())
        rig.focus("worker_omp")
        self.assertTrue(rig.ui.wait_text(draft, 15), rig.ui.excerpt(draft))
        rig.ui.send(b"\x15", settle=0.4)
        rig.focus("manager_omp")
        self.assertTrue(rig.pump_until(lambda: "report_result" in state, 120),
                        {"state": list(state), "provider": rig.p.snapshot()})
        self.assertEqual(state["terminal_result"].get("status"), "exited", state["terminal_result"])
        self.assertEqual(state["terminal_result"].get("exit_code"), 0, state["terminal_result"])
        self.assertEqual(state["report_result"].get("status"), "queued", state["report_result"])
        received = rig.wait_injected(
            "manager",
            lambda message: message.get("kind") == "report"
            and message.get("task_id") == dispatched.get("task_id"),
            60,
            "Pi worker done report",
        )
        payload = received.get("payload") or {}
        self.assertEqual(payload.get("handoff"), "to_manager", payload)
        self.assertEqual(payload.get("kind"), "done", payload)
        self.assertEqual((rig.wait_task(lambda task: task.get("status") == "closed", 60, "Task closed")
                          ).get("closed_reason"), "done")
        self.assertEqual(len(state["terminal_calls"]), 1, state["terminal_calls"])
        self.assertEqual((rig.sb.project / "pi-worker-once.txt").read_text().splitlines(), ["PI_WORKER_ONCE"])
        self.assertIn("to_worker", rig.p.tool_names.get("manager", []))
        self.assertIn("terminal", rig.p.tool_names.get("worker", []))
        self.assertIn("to_manager", rig.p.tool_names.get("worker", []))

        before_restart = rig.status()
        old_worker = before_restart["panes"]["worker_omp"]["process"]
        manager_process = before_restart["panes"]["manager_omp"]["process"]
        restart = rig.p.call("manager", "restart_worker", {"reason": "AR-02 verify Pi worker restart"})
        rig.p.on(
            lambda request: (request.injected is None and request.last_role == "user"
                             and request.last_text.endswith("ar02-pi-restart")),
            h.tools(pi_call(restart) if pi_only else restart), role="manager", once=True, name="ar02-restart-worker")
        rig.say("manager_omp", "ar02-pi-restart")
        self.assertTrue(rig.pump_until(lambda: rig.result(restart) is not None, 90),
                        {"provider": rig.p.snapshot()})
        self.assertEqual(rig.result(restart).get("status"), "restarted", rig.result(restart))
        new_snapshot = rig.sb.wait_status(
            lambda snapshot: (
                bool((snapshot.get("bridge") or {}).get("worker"))
                and (snapshot.get("panes", {}).get("worker_omp", {}).get("process") or {}).get("pid")
                != old_worker.get("pid")
            ),
            90,
            "Pi worker replacement",
            pump=[rig.ui],
        )
        new_worker = new_snapshot["panes"]["worker_omp"]["process"]
        self.assertFalse(h.alive(old_worker["pid"], old_worker["start_ticks"]), old_worker)
        self.assertEqual(new_snapshot["panes"]["manager_omp"]["process"], manager_process)
        worker_requests = rig.p.count("worker")
        rig.say("worker_omp", "ar02-pi-after-restart")
        self.assertTrue(rig.pump_until(lambda: after_restart["hits"] > 0, 60), rig.p.snapshot())
        self.assertGreater(rig.p.count("worker"), worker_requests)
        self.assertEqual((rig.sb.project / "pi-worker-once.txt").read_text().splitlines(), ["PI_WORKER_ONCE"])
        self.assertEqual(len(rig.injected("worker", lambda i: i.get("kind") == "task")), 1)
        self.assertEqual(rig.p.errors, [])
        rig.report.step("handoff", h.PASS, terminal_calls=len(state["terminal_calls"]),
                        restart=True, replay=False, local_provider=True)
        self.assertNotEqual((old_worker.get("pid"), old_worker.get("start_ticks")),
                            (new_worker.get("pid"), new_worker.get("start_ticks")))
