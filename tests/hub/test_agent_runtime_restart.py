"""AR-01 runtime probe with real backend, host processes and Hub, plus fake model peers.

PLAN.md §3 and CS-D01/CS-D11 require separate Task cancel and command exit states.
Processes and HOME/XDG belong to ProjectSandbox. No real credentials or provider requests.
"""
from __future__ import annotations

from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_inbox_flow_cancel import LiveCancelCase
from test_project_control import alive, kill_exact, start_ticks, wait_until


class BackendRestartCancelTests(LiveCancelCase):
    def test_cancel_after_crash_keeps_a_live_previous_command_visible_and_the_request_open(self):
        root, project_id, (rid,), ui = self.hub_with_web('Preserve the old command after restart')
        task_id, command_pid = self.running_command(
            ui, root, rid, '716.1', command="trap '' HUP; exec sleep 716.1")
        command_ticks = start_ticks(command_pid)
        old_command = self.view(root, rid)['command']['command_id']
        delivered = len(self.worker_tasks())
        pid, ticks, _record = self.box.backend_ref(root)
        self.assertTrue(kill_exact(pid, ticks))
        self.assertTrue(wait_until(lambda: not alive(pid, ticks), 10))
        ui.close()
        self.assertTrue(alive(command_pid, command_ticks), 'the test command survived the crash')

        self.box.power_on(root, project_id)
        ui = self.box.attach(root)
        self.wait_linked(project_id)
        self.until(lambda: (self.view(root, rid).get('command') or {}).get('state') == 'survivor', 30,
                   'the Hub sees the previous command separately from the Task')
        self.assertEqual(len(self.worker_tasks()), delivered, 'restart never replays the Task')
        self.assertEqual(self.view(root, rid)['command']['label'], "trap '' HUP; exec sleep 716.1")
        self.assertTrue(alive(command_pid, command_ticks))
        status = self.box.status(root)
        self.assertEqual(status['startup']['classification'], 'same_boot_crash')
        self.assertEqual(status['task']['held_reason'], 'backend_restarted')

        blocked = self.tool(ui, 'to_worker', {
            'kind': 'work', 'message': 'observe another task', 'spec': {'goal': 'observe', 'paths': []}})
        self.assertEqual((blocked['status'], blocked['task_id']), ('worker_busy', task_id), blocked)
        self.assertEqual(len(self.worker_tasks()), delivered)

        first = self.rest().tool('inbox_cancel', request_id=rid)
        self.assertEqual(first['status'], 'confirm_required', first)
        self.assertEqual(first['impact']['command']['command_id'], old_command)
        answer = self.rest().tool('inbox_cancel', request_id=rid, confirm_token=first['confirm_token'])
        self.assertEqual(answer['status'], 'cancel_requested', answer)
        self.assertIsNone(answer['stop'], 'previous commands never enter current-command stop')
        refusals = [line for path in (root / '.wb').rglob('*.jsonl') for line in path.read_text().splitlines()
                    if 'command_stop_refused' in line and old_command in line]
        self.assertEqual(refusals, [], 'cancel must not call stop with a previous command id')
        self.assertTrue(alive(command_pid, command_ticks), 'cancel sends no signal to a previous incarnation')
        self.until(lambda: self.view(root, rid).get('closed') is True, 30, 'Task cancel is observed')
        self.assertEqual(self.row(root, rid)['state'], 'RUNNING', 'the live command keeps the request open')
        self.assertEqual(self.view(root, rid)['command']['state'], 'survivor')
        stopped = self.tool(ui, 'stop_command', {'command_id': old_command, 'reason': 'previous command'})
        self.assertEqual((stopped['status'], stopped['reason']), ('refused', 'previous_backend_command'))
        self.assertTrue(alive(command_pid, command_ticks))
        self.assertEqual(self.stop_records(root), [], 'no current-command stop signals were requested')
        next_task = self.tool(ui, 'to_worker', {
            'kind': 'work', 'message': 'observe current status', 'spec': {'goal': 'observe', 'paths': []}})
        self.assertEqual(next_task['status'], 'dispatched', next_task)
        self.assertNotEqual(next_task['task_id'], task_id)
        status = self.tool(ui, 'workbench_status', {})
        survivors = status['backend']['survivors']
        target = next((item for item in survivors if item['pid'] == command_pid), None)
        if target is not None and target['stoppable']:
            stopped = self.tool(ui, 'stop_survivor', {
                'survivor_id': target['survivor_id'], 'reason': 'finish the verified previous test command'})
            self.assertEqual(stopped['status'], 'stopped', stopped)
        else:
            self.assertTrue(kill_exact(command_pid, command_ticks), 'the test cleans up its own known process')
        self.until(lambda: not alive(command_pid, command_ticks), 10, 'the old process ended')
        self.until(lambda: self.row(root, rid)['state'] == 'CLOSED', 30, 'the original request closes after exit')

    def test_a_command_that_ended_before_restart_is_not_replayed_or_reported_as_a_survivor(self):
        root, project_id, (rid,), ui = self.hub_with_web('Record the completed command before restart')
        task_id, command_pid = self.running_command(ui, root, rid, '3.1')
        command_ticks = start_ticks(command_pid)
        self.until(lambda: not alive(command_pid, command_ticks), 15, 'the command ended before the crash')
        self.until(lambda: self.view(root, rid).get('command') is None, 30, 'the command exit was persisted')
        delivered = len(self.worker_tasks())
        pid, ticks, _record = self.box.backend_ref(root)
        self.assertTrue(kill_exact(pid, ticks))
        self.assertTrue(wait_until(lambda: not alive(pid, ticks), 10))
        ui.close()
        self.box.power_on(root, project_id)
        self.box.attach(root)
        self.wait_linked(project_id)
        self.assertEqual(len(self.worker_tasks()), delivered)
        first = self.rest().tool('inbox_cancel', request_id=rid)
        self.assertEqual(first['impact']['task_id'], task_id)
        self.assertIsNone(first['impact']['command'])
        answer = self.rest().tool('inbox_cancel', request_id=rid, confirm_token=first['confirm_token'])
        self.assertEqual(answer['status'], 'cancel_requested', answer)
        self.until(lambda: self.row(root, rid)['state'] == 'CLOSED', 30, 'the request closes with no live command')
        self.assertEqual(self.row(root, rid)['outcome'], 'cancelled')
        self.assertEqual(self.stop_records(root), [])
