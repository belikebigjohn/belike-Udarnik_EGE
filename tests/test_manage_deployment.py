"""Portable checks of embedded deployment Python; no real service or secrets used."""
from contextlib import closing, redirect_stdout, redirect_stderr
import hashlib
import io
import json
import os
from pathlib import Path
import re
import signal
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import types
import unittest
from unittest.mock import patch

import server

SCRIPT = (Path(__file__).resolve().parents[1] / 'manage.sh').read_text(encoding='utf-8')
BLOCKS = re.findall(r"<<'PYTHON'\n(.*?)\nPYTHON", SCRIPT, flags=re.S)


class DeploymentTests(unittest.TestCase):
    def test_all_embedded_python_compiles(self):
        self.assertEqual(len(BLOCKS), 3)
        for block in BLOCKS:
            compile(block, 'manage.sh embedded Python', 'exec')

    def run_internal(self, root, mode, run=None):
        stdout, stderr = io.StringIO(), io.StringIO()
        # Windows cannot exercise flock; Unix uses the real implementation.
        modules = {}
        if os.name == 'nt':
            modules['fcntl'] = types.SimpleNamespace(LOCK_EX=2, flock=lambda *_: None)
        old_path = sys.path[:]
        old_hook = threading.excepthook
        old_term = signal.getsignal(signal.SIGTERM)
        try:
            with patch.dict(sys.modules, modules), patch.object(sys, 'argv', ['-', str(root), mode]), \
                    redirect_stdout(stdout), redirect_stderr(stderr):
                if run:
                    with patch.object(server, 'run', run), patch.object(os, 'geteuid', return_value=1000, create=True):
                        exec(compile(BLOCKS[0], 'manage-runner', 'exec'), {})
                else:
                    exec(compile(BLOCKS[0], 'manage-runner', 'exec'), {})
        finally:
            sys.path[:] = old_path
            threading.excepthook = old_hook
            signal.signal(signal.SIGTERM, old_term)
        return stdout.getvalue(), stderr.getvalue()

    def make_root(self, root):
        (root / '.env').write_text('BOT_TOKEN=not-a-real-secret\nAPP_URL=https://example.com\n', encoding='utf-8')
        database = root / 'data/progress.sqlite3'
        database.parent.mkdir()
        return database

    def test_backup_captures_committed_wal_and_hash(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            database = self.make_root(root)
            with closing(sqlite3.connect(database)) as conn:
                conn.execute('PRAGMA journal_mode=WAL')
                for table in ('users', 'progress', 'rounds'):
                    conn.execute(f'CREATE TABLE {table} (value TEXT)')
                conn.execute("INSERT INTO progress VALUES ('latest committed answer')")
                conn.commit()
                # Keep the connection open: the backup must include uncheckpointed WAL.
                output, errors = self.run_internal(root, '__backup')
                self.assertEqual(errors, '')
                self.assertIn('Backup:', output)
                files = list((root / 'backups').glob('*.sqlite3'))
                self.assertEqual(len(files), 1)
                with closing(sqlite3.connect(files[0])) as backup:
                    self.assertEqual(backup.execute('SELECT value FROM progress').fetchone()[0], 'latest committed answer')
                    self.assertEqual(backup.execute('PRAGMA integrity_check').fetchone()[0], 'ok')
                info = json.loads(files[0].with_suffix('.json').read_text())
                self.assertEqual(info['sha256'], hashlib.sha256(files[0].read_bytes()).hexdigest())

    def test_corrupt_database_fails_backup(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.make_root(root).write_bytes(b'broken sqlite database')
            with self.assertRaises(SystemExit) as result:
                self.run_internal(root, '__backup')
            self.assertEqual(result.exception.code, 1)
            self.assertEqual(list((root / 'backups').glob('*.sqlite3')), [])

    def test_no_database_allowed_only_for_poststop(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.make_root(root)
            output, errors = self.run_internal(root, '__poststop')
            self.assertIn('nothing to back up', output)
            self.assertEqual(errors, '')
            with self.assertRaises(SystemExit):
                self.run_internal(root, '__backup')

    def test_worker_failure_requests_termination_without_printing_secret(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.make_root(root)
            def fake_run(cfg):
                self.assertEqual(cfg.root, root)
                threading.excepthook(types.SimpleNamespace(exc_value=RuntimeError('not-a-real-secret')))
            with patch.object(os, 'kill') as kill:
                output, errors = self.run_internal(root, '__run', fake_run)
                kill.assert_called_once_with(os.getpid(), signal.SIGTERM)
            self.assertIn('requesting service restart', output)
            self.assertNotIn('not-a-real-secret', output + errors)

    def test_units_use_quoted_paths_restart_policy_and_persistent_timer(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            root = (folder / 'app with % and $').as_posix()
            # Only redirect /etc output, preserving actual generation and escaping.
            block = BLOCKS[2].replace("Path('/etc/systemd/system', name)", 'Path(output_dir, name)')
            with patch.object(sys, 'argv', ['-', root, 'deployuser']), patch('subprocess.run') as run:
                exec(compile(block, 'unit-generator', 'exec'), {'output_dir': folder})
                self.assertEqual(run.call_args.args[0][:2], ['systemd-analyze', 'verify'])
                self.assertTrue(run.call_args.kwargs['check'])
            unit = (folder / 'udarnik-efir.service').read_text()
            self.assertIn('Restart=always', unit)
            self.assertIn('StartLimitIntervalSec=0', unit)
            self.assertIn('ExecStopPost=/bin/bash "', unit)
            self.assertIn('%% and $$', unit)
            self.assertIn('WorkingDirectory="' + root.replace('%', '%%') + '"', unit)
            self.assertIn('User=deployuser', unit)
            timer = (folder / 'udarnik-efir-backup.timer').read_text()
            self.assertIn('Persistent=true', timer)
            self.assertIn('OnCalendar=daily', timer)

    def test_shell_stop_failure_blocks_start_and_success_orders_backup(self):
        bash = shutil.which('bash')
        if not bash and Path('C:/Program Files/Git/bin/bash.exe').exists():
            bash = 'C:/Program Files/Git/bin/bash.exe'
        if not bash:
            self.skipTest('Bash is unavailable')
        function = re.search(r'^stop_bot\(\) \{\n.*?^\}', SCRIPT, flags=re.M | re.S).group()
        for state, result, backup_rc, expected, starts in [
                ('active', 'success', 0, 0, True),
                ('active', 'exit-code', 0, 1, False),
                ('inactive', 'success', 1, 1, False),
                ('inactive', 'success', 0, 0, True)]:
            with self.subTest(state=state, result=result, backup_rc=backup_rc):
                harness = f'''set -Eeuo pipefail
UNIT=udarnik-efir.service
SELF=manage.sh
fail() {{ echo "$*" >&2; exit 1; }}
control() {{
    case "$*" in
        *ActiveState*) echo {state} ;;
        *Result*) echo {result} ;;
        stop*) echo stopped ;;
        start*) echo started ;;
    esac
}}
as_owner() {{ echo final-backup; return {backup_rc}; }}
{function}
stop_bot
control start "$UNIT"
'''
                proc = subprocess.run([bash, '-c', harness], capture_output=True, text=True)
                self.assertEqual(proc.returncode, expected, proc.stderr)
                self.assertEqual('started' in proc.stdout, starts)


if __name__ == '__main__':
    unittest.main()
