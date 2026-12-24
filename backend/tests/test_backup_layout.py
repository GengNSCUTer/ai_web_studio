"""备份归档的边界检查，防止路径穿越和覆盖在线数据目录。"""

import io
import json
import tarfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from subprocess import CompletedProcess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from deploy import data_backup
from deploy.data_backup import _validate_archive, quiesce


class BackupArchiveTest(unittest.TestCase):
    def test_quiesce_detects_workers_before_and_after_supervisor_cutover(self):
        for roles in (("chat-worker", "durable-worker"), ("agent-worker",)):
            with self.subTest(roles=roles):
                running = ("backend", *roles)
                status = "\n".join(f"{role} RUNNING pid 123" for role in running)
                status += "\npersonal-agent-worker STOPPED\nopenclaw-gateway STOPPED"
                commands = []

                def supervisor(command, **kwargs):
                    action = command[3:]
                    commands.append(action)
                    return CompletedProcess(command, 0, stdout=status if action == ["status"] else "", stderr="")

                with patch("deploy.data_backup.subprocess.run", side_effect=supervisor), quiesce():
                    self.assertEqual({tuple(action) for action in commands[1:]}, {("stop", role) for role in running})
                self.assertEqual({tuple(action) for action in commands if action[0] == "start"},
                                 {("start", role) for role in running})

    def test_quiesce_never_restarts_retired_roles(self):
        for role in ("openclaw-gateway", "personal-agent-worker"):
            for state in ("RUNNING", "STARTING", "STOPPING", "BACKOFF", "FATAL", "UNKNOWN", ""):
                status = f"backend RUNNING pid 1\n{role} {state}"
                result = CompletedProcess("ctl", 3, stdout=status)
                with self.subTest(role=role, state=state), patch.object(data_backup, "ctl", return_value=result) as ctl:
                    with self.assertRaises(RuntimeError), quiesce():
                        self.fail("旧角色未停，不应开始备份")
                    ctl.assert_called_once_with("status")

    def test_rejects_path_traversal_and_symlink(self):
        with TemporaryDirectory() as root:
            archive = Path(root) / "bad.tar.gz"
            with tarfile.open(archive, "w:gz") as output:
                info = tarfile.TarInfo("data/../../.env")
                info.size = 1
                output.addfile(info, io.BytesIO(b"x"))
            with self.assertRaises(ValueError):
                _validate_archive(archive)

            symlink = Path(root) / "link.tar.gz"
            with tarfile.open(symlink, "w:gz") as output:
                info = tarfile.TarInfo("data/link")
                info.type = tarfile.SYMTYPE
                info.linkname = "/etc/passwd"
                output.addfile(info)
            with self.assertRaises(ValueError):
                _validate_archive(symlink)


class StoppedBackupTest(unittest.TestCase):
    base = ('backend', 'frontend', 'knowledge-worker', 'memory-worker', 'summary-worker')
    optional = ('openclaw-gateway', 'personal-agent-worker', 'sandbox-worker')

    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.destination = root / 'backup'
        for name in ('uploads', 'indexes'):
            (root / name).mkdir()
            (root / name / 'sample').write_text('synthetic')
        self.enterContext(patch.object(data_backup, 'settings', SimpleNamespace(
            sqlalchemy_database_uri='postgresql://localhost/synthetic',
            upload_dir=root / 'uploads', knowledge_index_dir=root / 'indexes')))
        self.ctl = self.enterContext(patch('deploy.data_backup.subprocess.run'))

        def fake_dump(binary, args, url):
            Path(args[-1]).write_bytes(b'synthetic')

        self.dump = self.enterContext(patch.object(data_backup, 'run_pg', side_effect=fake_dump))

    def invoke(self, action='backup', *extra):
        argv = ['data_backup.py', action, str(self.destination), '--require-stopped', *extra]
        with patch('sys.argv', argv), redirect_stdout(io.StringIO()):
            data_backup.main()

    def status(self, *workers, code=3):
        rows = [f'{name} STOPPED Not started' for name in (*self.base, *workers)]
        return CompletedProcess('ctl', code, stdout='\n'.join(rows), stderr='')

    def test_check_only_before_dump_and_after_archive(self):
        for code, workers in [(0, ('agent-worker',)), (3, ('chat-worker', 'durable-worker', *self.optional))]:
            with self.subTest(workers=workers):
                self.destination = self.destination.with_name(f'backup-{code}')
                self.dump.reset_mock()
                self.ctl.reset_mock()

                def supervisor(command, **kwargs):
                    self.assertEqual(command[2:], ['ctl', 'status'])
                    if self.dump.called:
                        self.assertTrue((self.destination / 'indexes.tar.gz').is_file())
                        self.assertFalse((self.destination / 'manifest.json').exists())
                    else:
                        self.assertFalse(self.destination.exists())
                    result = self.status(*workers, code=code)
                    result.stdout += f'\nredis RUNNING pid 12, uptime 0:00:0{self.ctl.call_count}'
                    return result

                self.ctl.side_effect = supervisor
                self.invoke()
                self.assertEqual(self.ctl.call_count, 2)
                self.dump.assert_called_once()
                self.assertTrue(json.loads((self.destination / 'manifest.json').read_text())['complete'])

    def test_refuse_unconfirmed_or_incomplete_status_before_dump(self):
        good = self.status('agent-worker').stdout
        invalid = ['', ' ', good + '\nbackend STOPPED', good + '\nsandbox-worker',
                   self.status('chat-worker').stdout, self.status('durable-worker').stdout]
        invalid.extend(good.replace(f'{role} STOPPED Not started', '') for role in (*self.base, 'agent-worker'))
        invalid.extend(good + f'\n{role} RUNNING pid 1' for role in self.optional)
        invalid.extend(good.replace('backend STOPPED', f'backend {state}')
                       for state in ('STARTING', 'STOPPING', 'BACKOFF', 'EXITED', 'FATAL', 'UNKNOWN', 'RUNNING'))
        for code, stdout in [(1, good), (4, good), *((3, row) for row in invalid)]:
            with self.subTest(code=code, stdout=stdout):
                self.ctl.return_value = CompletedProcess('ctl', code, stdout=stdout, stderr='')
                with self.assertRaises(RuntimeError):
                    self.invoke()
                self.dump.assert_not_called()
                self.assertFalse(self.destination.exists())

    def test_failed_recheck_does_not_leave_a_backup(self):
        before = self.status('agent-worker', 'openclaw-gateway')
        for after in (self.status('agent-worker'), self.status('agent-worker', 'openclaw-gateway', code=1),
                      CompletedProcess('ctl', 3, stdout=before.stdout.replace('backend STOPPED', 'backend RUNNING')),
                      CompletedProcess('ctl', 3, stdout=before.stdout.replace('Not started', 'Dec 24 10:00 AM', 1))):
            with self.subTest(after=after):
                self.ctl.side_effect = [before, after]
                self.dump.reset_mock()
                with self.assertRaises(RuntimeError):
                    self.invoke()
                self.dump.assert_called_once()
                self.assertFalse(self.destination.exists())

    def test_existing_directory_survives(self):
        self.ctl.return_value = self.status('agent-worker')
        self.destination.mkdir()
        sentinel = self.destination / 'manifest.json'
        sentinel.write_text('previous backup')
        with self.assertRaises(FileExistsError):
            self.invoke()
        self.assertEqual(sentinel.read_text(), 'previous backup')
        self.dump.assert_not_called()

    def test_restore_rejects_require_stopped(self):
        with (patch.object(data_backup, 'restore') as restore, redirect_stderr(io.StringIO()),
              self.assertRaises(SystemExit) as exc):
            self.invoke('restore', '--target-db', 'target', '--uploads', 'uploads', '--indexes', 'indexes')
        self.assertEqual(exc.exception.code, 2)
        self.ctl.assert_not_called()
        restore.assert_not_called()
