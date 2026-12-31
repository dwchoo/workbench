from base64 import b64encode
from types import SimpleNamespace

from test_command_stop_authority import BackendStopFixture

from workbench.contracts.v1 import ActorRole, PaneId
from workbench.backend.ui_server import Held
from workbench.contracts import ui_v1


class ShellExecutorAllTests(BackendStopFixture):
    def tabs(self):
        return {row["shell_id"]: row for row in self.backend.shell_tabs.views()}

    def select_all(self, executor, rows):
        targets = [{key: row[key] for key in ("shell_id", "generation", "epoch")}
                   for row in rows if row["state"] != "closed"]
        header = dict(v=1, type="shell_tab", id="select", op="executor_all",
                      executor=executor, targets=targets)
        message = ui_v1.parse_client_frame(ui_v1.Frame(header, b""), 1)
        return self.backend.shell_tab(message.fields)

    def test_all_live_tabs_switch_together_and_worker_return_revokes_manager(self):
        self.backend.shell_tab({"op": "new_local"})
        before = self.tabs()
        self.select_all("manager", before.values())
        shared = self.tabs()
        self.assertEqual(2, len(shared))
        for key, row in shared.items():
            self.assertEqual("manager", row["executor"])
            self.assertNotEqual(before[key]["epoch"], row["epoch"])
        self.select_all("worker", shared.values())
        for key, row in self.tabs().items():
            self.assertEqual("worker", row["executor"])
            self.assertNotIn(row["epoch"], (before[key]["epoch"], shared[key]["epoch"]))

    def test_restart_of_only_shared_host_prevents_manager_sharing_on_new_tab(self):
        self.select_all("manager", self.tabs().values())
        self.backend.kill_pane(PaneId.HOST_SHELL)
        self.backend.restart_pane(PaneId.HOST_SHELL)
        self.assertEqual("worker", self.tabs()["main"]["executor"])
        key = self.backend.shell_tab({"op": "new_local"})["shell_id"]
        self.assertEqual("worker", self.tabs()[key]["executor"])

    def test_only_explicit_all_selection_sets_the_default_for_future_tabs(self):
        self.select_all("manager", self.tabs().values())
        main = self.tabs()["main"]
        self.backend.shell_tab(dict(op="executor", shell_id="main", generation=main["generation"],
                                    executor="worker", epoch=main["epoch"]))
        key = self.backend.shell_tab({"op": "new_local"})["shell_id"]
        rows = self.tabs()
        self.assertEqual("worker", rows["main"]["executor"])
        self.assertEqual("worker", rows[key]["executor"])
        self.backend.shell_tab(dict(op="executor", shell_id="main", generation=main["generation"],
                                    executor="manager", epoch=rows["main"]["epoch"]))
        legacy_key = self.backend.shell_tab({"op": "new_local"})["shell_id"]
        self.assertEqual("worker", self.tabs()[legacy_key]["executor"])
        self.select_all("manager", self.tabs().values())
        inherited = self.backend.shell_tab({"op": "new_local"})["shell_id"]
        self.assertEqual("manager", self.tabs()[inherited]["executor"])
        self.select_all("worker", self.tabs().values())
        next_key = self.backend.shell_tab({"op": "new_local"})["shell_id"]
        self.assertEqual("worker", self.tabs()[next_key]["executor"])

    def test_close_removes_only_the_extra_tab_and_reports_stale_or_unsupported_target(self):
        key = self.backend.shell_tab({"op": "new_local"})["shell_id"]
        rows = self.tabs()
        close = dict(op="close", shell_id=key, generation=rows[key]["generation"])
        self.assertEqual({"shell_id": key}, self.backend.shell_tab(close))
        self.assertEqual({"main"}, set(self.tabs()))
        with self.assertRaisesRegex(Held, "shell_target_changed"):
            self.backend.shell_tab(close)
        with self.assertRaisesRegex(Held, "unsupported_shell_action"):
            self.backend.shell_tab(dict(op="close", shell_id="main", generation=rows["main"]["generation"]))
        self.assertEqual({"main"}, set(self.tabs()))

    def test_stale_membership_generation_or_epoch_refuses_the_whole_selection(self):
        old = self.tabs()
        key = self.backend.shell_tab({"op": "new_local"})["shell_id"]
        rows = self.tabs()
        for targets in (old.values(), [rows["main"], dict(rows[key], epoch="expired")],
                        [rows["main"], dict(rows[key], generation=rows[key]["generation"] + 1)]):
            with self.subTest(targets=targets), self.assertRaisesRegex(Held, "shell_target_changed"):
                self.select_all("manager", targets)
            for target, current in self.tabs().items():
                self.assertEqual("worker", current["executor"])
                self.assertEqual(rows[target]["epoch"], current["epoch"])
        created = self.backend.shell_tab({"op": "new_local"})
        self.assertEqual("worker", self.tabs()[created["shell_id"]]["executor"])

    def test_return_to_worker_ends_manual_sharing_but_keeps_command_owner_and_stop_authority(self):
        self.backend.ui.attached = SimpleNamespace(closing=True)
        started = self.run_command("sleep 30")
        self.select_all("manager", self.tabs().values())
        self.backend.shell_tab({"op": "new_local"})

        def observe():
            args = dict(command=None, stop=None, observe=True, cursor=None, epoch=None,
                        commands=None, shell_id="main")
            return self.call(ActorRole.MANAGER, "terminal", args)[0]

        self.assertTrue(observe()["manual_shared"])
        self.assertEqual("worker", self.tabs()["main"]["owner"])
        self.select_all("worker", self.tabs().values())
        self.assertFalse(observe()["manual_shared"])
        self.assertEqual(started["command_id"], self.tabs()["main"]["command_id"])
        self.assertEqual("worker", self.tabs()["main"]["owner"])
        stopped = self.manager_stop(started["command_id"])
        self.assertEqual("exited", stopped["status"], stopped)
        self.assertEqual("manager", stopped["requested_by"])

    def test_after_main_restart_only_live_manager_tabs_sustain_sharing(self):
        extra = self.backend.shell_tab({"op": "new_local"})
        self.select_all("manager", self.tabs().values())
        self.backend.kill_pane(PaneId.HOST_SHELL)
        self.backend.restart_pane(PaneId.HOST_SHELL)
        inherited = self.backend.shell_tab({"op": "new_local"})
        key = inherited["shell_id"]
        self.assertEqual("manager", self.tabs()[key]["executor"])
        self.backend.shell_tab(dict(op="close", **extra))
        self.wait(lambda: self.tabs()[key]["state"] == "ready", "shared shell prompt")
        self.backend.shell_tab(dict(op="input", data_b64=b64encode(b"exit\r").decode(), **inherited))
        self.wait(lambda: self.tabs()[key]["state"] == "closed", "last shared shell exits")
        fresh = self.backend.shell_tab({"op": "new_local"})
        self.assertEqual("worker", self.tabs()[fresh["shell_id"]]["executor"])
