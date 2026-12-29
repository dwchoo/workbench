"""AR-01 previous command confirmation stays outside current command stop authority."""
from unittest import mock
from test_task_flow import FlowFixture


class PreviousCommandCancelTests(FlowFixture):
    def test_user_confirms_a_previous_command_without_entering_current_command_stop(self):
        work = self.running_work()
        task_id = work['task_id']
        self.flow.host_commands = lambda _task: []
        self.flow.previous_host_command = lambda _task: {
            'command_id': 'previous-command', 'owner': 'worker', 'label': 'previous job', 'state': 'survivor'}
        with mock.patch.object(self.flow, '_start_user_stop') as stop:
            answer = self.flow.cancel_by_user(task_id, 'cancel only the Task',
                                             {'status': self.flow.task_status(task_id),
                                              'command_id': 'previous-command'})
        self.assertEqual(answer['status'], 'accepted', answer)
        self.assertIsNone(answer['stop'])
        stop.assert_not_called()

    def test_manager_cancel_describes_survivor_recovery_without_offering_current_command_stop(self):
        work = self.running_work()
        task_id = work['task_id']
        self.flow.host_commands = lambda _task: []
        previous = {'command_id': 'previous-command', 'owner': 'worker',
                    'label': 'previous job', 'state': 'survivor'}
        self.flow.previous_host_command = lambda _task: previous
        answer = self.to_worker({'kind': 'work', 'message': 'cancel only the Task',
                                 'task_id': task_id, 'cancel': True})
        self.assertEqual(answer['status'], 'cancelled', answer)
        self.assertEqual(answer['host_commands'], [])
        self.assertNotIn('host_command_note', answer)
        self.assertEqual(answer['previous_host_command'], previous)
        self.assertIn('stop_survivor', answer['previous_host_command_note'])
