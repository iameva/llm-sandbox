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

    def explicit(self, payloads, results=(), full_access='active'):
        """Run the explicit monitor over one payload per poll; return host starts and reports."""
        clock, reports, starts = [0], [], []
        stop, attempted = threading.Event(), threading.Event()
        payloads, results = list(payloads), list(results)

        def poll(command, **kwargs):
            # One request per old session would exceed the time limit.
            self.assertNotIn('--sessions', command)
            clock[0] += 1
            payload = payloads.pop(0)
            if not payloads:
                stop.set()
            if payload is None:
                raise subprocess.TimeoutExpired('omnigent', 12)
            return json.dumps({'daemons': payload})

        def launch(command, **kwargs):
            starts.append(clock[0])
            result = results.pop(0) if results else (0, b'')
            if isinstance(result, Exception):
                raise result
            return subprocess.CompletedProcess(command, *result)

        def wait(seconds):
            self.assertTrue(attempted.is_set())
            clock[0] += seconds

        with (tempfile.TemporaryDirectory() as folder,
              patch.object(status, 'configured_server', return_value=SERVER),
              patch.object(status.time, 'monotonic', side_effect=lambda: clock[0]),
              patch.object(stop, 'wait', side_effect=wait),
              patch.object(status, 'publish', side_effect=lambda folder, report: reports.append(report)),
              patch.object(subprocess, 'check_output', side_effect=poll),
              patch.object(subprocess, 'run', side_effect=launch)):
            status.monitor({'HOME': folder, 'PATH': folder}, [], stop, Path(folder), True, full_access, attempted)
        return starts, reports

    def test_explicit_host_starts_at_once_and_retries_every_ten_seconds(self):
        starts, reports = self.explicit([[]] * 8)
        self.assertEqual(starts[0], 1)
        self.assertTrue(all(10 <= later - earlier < 16 for earlier, later in zip(starts, starts[1:])), starts)
        self.assertGreater(len(starts), 1)
        self.assertEqual(reports[0]['full_access'], 'active')
        self.assertEqual((reports[0]['activity'], reports[0]['tasks']), ('unknown', None))

    def test_explicit_never_adds_a_daemon_beside_a_live_or_unknown_one(self):
        for rows in ([daemon()], [daemon(host_status='offline')], [daemon(host_status=None, error='x')], None):
            self.assertEqual(self.explicit([rows] * 6)[0], [])

    def test_explicit_adds_a_daemon_when_the_live_one_serves_another_server(self):
        self.assertTrue(self.explicit([[daemon(server_url='https://old.example')]] * 3)[0])
        for same in ('https://omni.example', 'http://omni.example:8080/path', '', None, 'not a url'):
            self.assertEqual(self.explicit([[daemon(server_url=same)]] * 3)[0], [], same)
        both = [daemon(server_url='https://old.example'), daemon(host_status='offline')]
        self.assertEqual(self.explicit([both] * 3)[0], [])

    def test_explicit_replaces_local_only_startup_after_login(self):
        self.assertTrue(self.explicit([[daemon(dict(status='running'), target='local')]] * 3)[0])

    def test_explicit_reports_login_until_online(self):
        failed = (1, b'Error: run `omnigent login https://omni.example` and retry')
        _, reports = self.explicit([[], [], [daemon()], []], [failed])
        self.assertEqual([report['login'] for report in reports], ['unknown', 'required', 'verified', 'unknown'])

    def test_no_host_when_full_access_failed(self):
        starts, reports = self.explicit([[]] * 4, full_access='failed')
        self.assertEqual(starts, [])
        self.assertEqual(reports[-1]['full_access'], 'failed')

    def test_explicit_stop_ends_retries_before_stopping_omnigent(self):
        events = []

        def monitor(environment, mounts, stop, folder, attempted=None, **kwargs):
            attempted.set()
            stop.wait(10)
            events.append('retries ended')

        def run(command, **kwargs):
            events.append(command)
            self.assertEqual(kwargs['timeout'], 20)
            raise subprocess.TimeoutExpired(command, 20)

        with (patch.object(status, 'monitor', side_effect=monitor), patch.object(subprocess, 'run', side_effect=run),
              patch('builtins.print')):
            status.start_explicit({}, [], 'active')()
        self.assertEqual(events, ['retries ended', ['omnigent', 'stop']])

    def test_once_subfolder(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            (root/'some code').mkdir()
            (root/'outside').symlink_to(root.parent)
            self.assertEqual(project_folder(root, 'some code'), root/'some code')
            for invalid in ('..', 'some code/..', '/', 'outside'):
                with self.assertRaises(ValueError):
                    project_folder(root, invalid)
