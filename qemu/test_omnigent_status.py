import json
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch

from qemu import omnigent_status as status
from qemu.sandbox_guest import project_folder


SERVER = 'https://alice:password@omni.example:443/private?token=secret'


def daemon(*sessions, **changes):
    row = dict(process='online', host_status='online', server_url=SERVER, sessions=list(sessions))
    row.update(changes)
    return row


class OmnigentStatusTests(unittest.TestCase):
    def test_active_tasks_and_private_fields(self):
        rows = [daemon(dict(status='running', title='personal'),
                       dict(status='idle', background_work_running=True),
                       dict(status='running', pending_elicitations_count=1),
                       dict(status='running', blocked_on='permission'),
                       dict(status='waiting'), dict(status='failed'))]
        report = status.summarize({'daemons': rows}, SERVER)
        self.assertEqual(report, dict(server='https://omni.example:443', login='verified',
                                      activity='active', connection='online', tasks=2))

    def test_idle_including_local_mode(self):
        local = daemon(dict(status='waiting'), target='local')
        for rows in ([], [local], [daemon(process='offline', error='old record')]):
            report = status.summarize({'daemons': rows}, '')
            self.assertEqual(report['connection'], 'local')
            self.assertEqual(report['activity'], 'idle')

    def test_unknown_activity(self):
        for payload in ({}, [], {'daemons': [daemon(host_status='offline')]},
                        {'daemons': [daemon(sessions=None)]},
                        {'daemons': [daemon(dict(status='unexpected'))]},
                        {'daemons': [daemon(error='could not list sessions')]}):
            self.assertEqual(status.summarize(payload, SERVER)['activity'], 'unknown')

    def test_login_after_a_local_launch_needs_a_remote_host(self):
        local = daemon(target='local')
        report = status.summarize({'daemons': [local]}, SERVER)
        self.assertEqual(report['connection'], 'offline')
        self.assertEqual(report['activity'], 'idle')

    def test_outage_and_login(self):
        row = daemon(host_status=None, error='host status failed (401): details')
        report = status.summarize({'daemons': [row]}, SERVER)
        self.assertEqual(report['login'], 'required')
        self.assertEqual(report['activity'], 'unknown')
        self.assertNotIn('details', str(report))

    def test_monitor_in_shell_and_when_host_is_already_running(self):
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder)
            env = {'HOME': folder, 'PATH': folder}
            mounts = [{'target': str(home/'.pi')}]
            for server, rows, start in [('', [], False), (SERVER, [], True),
                                        (SERVER, [daemon()], False)]:
                stop = threading.Event()
                clock = [0]

                def wait(seconds):
                    clock[0] += seconds
                    if clock[0] > 15:
                        stop.set()

                with (patch.object(status, 'configured_server', return_value=server),
                      patch.object(status.time, 'monotonic', side_effect=lambda: clock[0]),
                      patch.object(status.shutil, 'which', return_value='pi'),
                      patch.object(stop, 'wait', side_effect=wait),
                      patch.object(subprocess, 'check_output', return_value=json.dumps({'daemons': rows})),
                      patch.object(subprocess, 'run') as launch):
                    status.monitor(env, mounts, stop, home)
                self.assertEqual(launch.call_count, int(start))
                if start:
                    self.assertIn('--non-interactive', launch.call_args.args[0])
                    self.assertIn('--background', launch.call_args.args[0])
                report = json.loads((home/'omnigent-status.json').read_text())
                self.assertEqual(report['harnesses'], ['pi'])
                self.assertEqual(report['activity'], 'idle')
                self.assertNotIn('secret', str(report))

    def test_once_subfolder(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            (root/'some code').mkdir()
            (root/'outside').symlink_to(root.parent)
            self.assertEqual(project_folder(root, 'some code'), root/'some code')
            for invalid in ('..', 'some code/..', '/', 'outside'):
                with self.assertRaises(ValueError):
                    project_folder(root, invalid)
