"""Real Board PTYs and local wb-inbox requests. Uses only an isolated fixture account."""

import asyncio
import json
import os
import shutil
import sys
import unittest

from support.rest_hub import RestHub
from workbench.hub import rest
from workbench.hub.board.launch import BoardLauncher
from workbench.hub.board.set import BoardSet
from workbench.hub.config import BoardAgentConfig


@unittest.skipUnless(shutil.which("omp") and shutil.which("pi"), "requires both Board engines")
class MixedBoardTests(unittest.TestCase):
    def test_each_engine_can_submit_and_read_through_its_own_skill(self):
        hub = RestHub(self)
        listener = rest.InternalListener(hub.keys, hub.api, clock=lambda: hub.now[0])
        self.addCleanup(lambda: hub.run(listener.stop()))
        home = hub.base / "local"
        auth = home / ".pi/agent/auth.json"
        auth.parent.mkdir(mode=0o700, parents=True)
        auth.write_text(json.dumps({"openai": {"type": "api_key", "key": "fixture-only"}}))
        auth.chmod(0o600)
        store = home / ".omp/agent/agent.db"
        store.parent.mkdir(mode=0o700, parents=True)
        store.touch(mode=0o600)
        env = dict(PATH=os.environ["PATH"], HOME=str(home), WORKBENCH_OMP=shutil.which("omp"),
                   WORKBENCH_PI=shutil.which("pi"), SHELL="/bin/bash", LANG="C.UTF-8",
                   HTTPS_PROXY="http://127.0.0.1:1", HTTP_PROXY="http://127.0.0.1:1")
        launcher = BoardLauncher(hub.state, BoardAgentConfig(model="openai/gpt-4o"), api_keys=lambda: hub.keys,
                                 listener=listener, environment=env, clock=lambda: hub.now[0])
        launches = {}
        prepare = launcher.prepare_agent

        async def capture(spec):
            launches[spec.id] = await prepare(spec)
            return launches[spec.id]

        launcher.prepare_agent = capture
        board = BoardSet(launcher)
        hub.api.board_agents = board.agent_for_key
        self.addCleanup(lambda: hub.run(board.stop()))

        async def ready():
            for _ in range(400):
                if all(agent.state != "starting" for agent in board.agents.values()):
                    break
                await asyncio.sleep(0.1)
            for agent in board.agents.values():
                self.assertEqual(agent.state, "running", (agent.engine, agent.detail))

        async def skill(agent_id, *args):
            item = launches[agent_id]
            path = next((item.home / "skills").rglob("wb_inbox.py"))
            process = await asyncio.create_subprocess_exec(
                sys.executable, "-I", str(path), *args, env=item.env, cwd=item.cwd,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
            output, _ = await process.communicate()
            self.assertEqual(process.returncode, 0)
            return json.loads(output)

        async def exercise():
            first = next(iter(board.agents))
            await board.start(first)
            second = (await board.create_agent(engine="pi"))["id"]
            await ready()
            for agent_id in (first, second):
                title = "check " + agent_id
                made = await skill(agent_id, "submit", "--project", hub.a, "--title", title, "--body", "loopback")
                reply = await skill(agent_id, "get", made["request_id"])
                self.assertEqual(reply["request"]["title"], title)
                self.assertEqual(reply["request"]["origin"]["kind"], "board_agent")
            old = launches[second]
            previous_pid = board.agents[first].channel.pid
            await board.restart(second)
            await ready()
            self.assertNotEqual(old.env["WB_API_KEY"], launches[second].env["WB_API_KEY"])
            self.assertEqual(previous_pid, board.agents[first].channel.pid)
            await skill(second, "list")

        hub.run(exercise(), timeout=70)


if __name__ == "__main__":
    unittest.main()
