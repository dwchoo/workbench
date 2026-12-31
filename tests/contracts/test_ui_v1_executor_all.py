import unittest

from workbench.contracts import ui_v1


class ShellExecutorAllContractTests(unittest.TestCase):
    def test_executor_all_requires_an_explicit_snapshot_of_distinct_targets(self):
        main = dict(shell_id="main", generation=1, epoch="first")
        extra = dict(shell_id="local", generation=2, epoch="next")
        fields = dict(op="executor_all", executor="manager", targets=[main, extra])

        def parse(**changes):
            header = {"v": 1, "type": "shell_tab", "id": "select", **fields, **changes}
            return ui_v1.parse_client_frame(ui_v1.Frame(header, b""), 1).fields

        self.assertEqual(fields, parse())
        for targets in (None, [], [main, main], [main, dict(main, epoch="another")],
                        [dict(main, generation=True)], [dict(main, epoch="")],
                        [dict(main, owner="manager")], [None], [extra, {}]):
            with self.subTest(targets=targets), self.assertRaises(ui_v1.ContractError):
                parse(targets=targets)
        for changes in (dict(executor="user"), dict(shell_id="main"), dict(op="executor")):
            with self.subTest(changes=changes), self.assertRaises(ui_v1.ContractError):
                parse(**changes)
