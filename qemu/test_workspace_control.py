import concurrent.futures
import fcntl
import json
import os
from pathlib import Path
import select
import tempfile
import time
import unittest
from unittest.mock import patch

from qemu.workspace_control import ShutdownTimer, WorkspaceControl, guest_status, request


class TimerTests(unittest.TestCase):
    @patch.dict(os.environ, {}, clear=True)
    def test_activity_and_reconnect(self):
        timer = ShutdownTimer()
        self.assertIsNone(timer.update(70, True, 'unknown'))
        self.assertEqual(timer.update(100, False, 'idle'), 300)
        self.assertEqual(timer.update(399, False, 'idle'), 1)
        self.assertEqual(timer.update(400, False, 'active'), 6900)
        self.assertEqual(timer.update(500, False, 'idle'), 300)
        self.assertIsNone(timer.update(501, True, 'idle'))
        self.assertEqual(timer.update(8000, False, 'idle'), 300)
        self.assertEqual(timer.update(8300, False, 'idle'), 0)

    @patch.dict(os.environ, SANDBOX_OMNIGENT_GRACE='4', SANDBOX_OMNIGENT_MAX_UNATTENDED='20')
    def test_activity_never_extends_hard_limit(self):
        timer = ShutdownTimer()
        self.assertEqual(timer.update(10, False, 'unknown'), 20)
        self.assertEqual(timer.update(28, False, 'idle'), 2)
        self.assertEqual(timer.update(30, False, 'active'), 0)

    @patch.dict(os.environ, SANDBOX_OMNIGENT_GRACE='0')
    def test_immediate(self):
        self.assertEqual(ShutdownTimer().update(100, False, 'active'), 0)

    @patch.dict(os.environ, SANDBOX_OMNIGENT_GRACE='-1')
    def test_invalid(self):
        with self.assertRaisesRegex(ValueError, 'SANDBOX_OMNIGENT_GRACE'):
            ShutdownTimer()


class ControlTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.run = Path(tmp.name)/('x' * 110)
        self.run.mkdir(mode=0o700)
        self.report = self.run/'report'
        self.report.mkdir()
        self.path = self.report/'omnigent-status.json'
        self.lock = self.run/'clients.lock'
        self.guard = self.lock.open('a')
        self.addCleanup(self.guard.close)
        with patch.dict(os.environ, {}, clear=True):
            self.control = WorkspaceControl(self.run, self.guard.fileno(), self.report, ShutdownTimer())
        self.addCleanup(self.control.close)

    def publish(self, **kwargs):
        data = dict(timestamp=time.time(), connection='online', activity='idle', tasks=0,
                    login='verified', harnesses=['pi'], server='https://example.org')
        data.update(kwargs)
        self.path.write_text(json.dumps(data))

    def call(self, *args):
        with concurrent.futures.ThreadPoolExecutor() as pool:
            reply = pool.submit(request, self.run, *args)
            self.assertTrue(select.select([self.control.listener], [], [], 1)[0])
            self.control.poll()
            return reply.result()

    def test_status_is_read_only_and_stop_excludes_new_clients(self):
        self.publish()
        self.assertFalse(self.control.poll())
        deadline = self.control.timer.idle_until
        status = self.call()
        self.assertEqual(status['clients'], 0)
        self.assertEqual(status['connection'], 'online')
        self.assertEqual(deadline, self.control.timer.idle_until)
        self.assertTrue(self.call('stop')['stopping'])
        with self.lock.open('a') as client, self.assertRaises(BlockingIOError):
            fcntl.flock(client, fcntl.LOCK_SH | fcntl.LOCK_NB)

    def test_local_clients_prevent_shutdown(self):
        self.publish()
        with self.lock.open('a') as a, self.lock.open('a') as b:
            for client in (a, b):
                fcntl.flock(client, fcntl.LOCK_SH | fcntl.LOCK_NB)
            status = self.call()
            self.assertEqual(status['clients'], 2)
            self.assertIsNone(status['remaining'])
            with self.assertRaisesRegex(RuntimeError, 'terminals'):
                self.call('stop')
            self.assertTrue(self.call('stop', True)['stopping'])
            with (self.run/'start.lock').open('a') as lock, self.assertRaises(BlockingIOError):
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_arriving_client_at_expiry(self):
        self.publish()
        self.control.poll()
        self.control.timer.idle_until = time.monotonic() - 1
        with self.lock.open('a') as client:
            with (self.run/'start.lock').open('a') as start:
                fcntl.flock(start, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.assertFalse(self.control.poll())
                fcntl.flock(client, fcntl.LOCK_SH | fcntl.LOCK_NB)
            self.assertFalse(self.control.poll())
            self.assertIsNone(self.control.timer.limit)
        self.assertFalse(self.control.poll())
        self.assertGreater(self.control.timer.idle_until, time.monotonic())

    def test_remote_activity_rechecked_at_expiry(self):
        self.publish()
        self.control.poll()
        self.control.timer.idle_until = time.monotonic() - 1
        self.publish(tasks=1, activity='active')
        self.assertFalse(self.control.poll())
        with self.assertRaisesRegex(RuntimeError, 'active'):
            self.call('stop')
        self.publish(timestamp=0)
        with self.assertRaisesRegex(RuntimeError, 'unknown'):
            self.call('stop')
        self.control.timer.limit = time.monotonic() - 1
        self.assertTrue(self.control.poll())

    def test_bad_guest_reports_are_unknown(self):
        for raw in ('{}', '[]', '{', '[' * 10000, '{"timestamp":NaN}'):
            self.path.write_text(raw)
            self.assertEqual(guest_status(self.report)['activity'], 'unknown')
        self.publish()
        target = self.path.rename(self.run/'secret')
        os.mkfifo(self.path)
        self.assertEqual(guest_status(self.report)['activity'], 'unknown')
        self.path.unlink()
        self.path.symlink_to(target)
        self.assertEqual(guest_status(self.report)['activity'], 'unknown')
