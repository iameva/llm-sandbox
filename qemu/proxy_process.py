"""Start and stop the per-run enforcing HTTPS proxy."""
from pathlib import Path
import socket
import subprocess
import sys
import time


class Processes:
    def __init__(self, base, allow_file, mode="enforce", idle_timeout=0, preexec_fn=None):
        self.base = base
        # A workspace VM supervisor passes die_with_parent, so a killed
        # supervisor leaves no proxy behind.
        self.preexec_fn = preexec_fn
        self.mode = mode
        self.idle_timeout = idle_timeout
        self.ports = {}
        self.children = {}
        self.logs = []
        self.allow = base/'process-allowlist.txt'
        self.allow.write_text(allow_file.read_text())

    def start(self, key):
        if key not in self.ports:
            with socket.socket() as reservation:
                reservation.bind(('127.0.0.1', 0))
                self.ports[key] = reservation.getsockname()[1]
        log = (self.base/f'{key}.process-console.log').open('a')
        self.logs.append(log)
        proxy_script = Path(__file__).with_name('egress-proxy.py')
        if not proxy_script.is_file():
            proxy_script = Path(__file__).resolve().parents[1]/'egress-proxy.py'
        child = subprocess.Popen([
            sys.executable, str(proxy_script),
            '--mode', self.mode, '--allow-file', str(self.allow),
            '--idle-timeout', str(self.idle_timeout),
            '--listen', f'127.0.0.1:{self.ports[key]}',
            '--log', str(self.base/f'{key}.process-decisions.jsonl'),
        ], stdin=subprocess.DEVNULL, stdout=log, stderr=log, preexec_fn=self.preexec_fn)
        self.children[key] = child
        # A port collision makes the child exit; do not accept another
        # listener as a successful startup.
        time.sleep(.3)
        for _ in range(50):
            if child.poll() is not None:
                raise RuntimeError('production proxy exited during startup; inspect logs')
            try:
                with socket.create_connection(('127.0.0.1', self.ports[key]), timeout=.2):
                    return
            except OSError:
                time.sleep(.1)
        raise RuntimeError('production proxy did not become ready')

    def close(self):
        for child in self.children.values():
            if child.poll() is None:
                child.kill()
                child.wait(timeout=5)
        for log in self.logs:
            log.close()
