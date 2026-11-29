"""备份归档的边界检查，防止路径穿越和覆盖在线数据目录。"""

import io
from pathlib import Path
from tempfile import TemporaryDirectory
import tarfile
import unittest
from subprocess import CompletedProcess
from unittest.mock import patch

from deploy.data_backup import _validate_archive, quiesce


class BackupArchiveTest(unittest.TestCase):
    def test_quiesce_detects_workers_before_and_after_supervisor_cutover(self):
        for roles in (("chat-worker", "durable-worker"), ("agent-worker",)):
            with self.subTest(roles=roles):
                running = ("backend", *roles)
                status = "\n".join(f"{role} RUNNING pid 123" for role in running)
                commands = []

                def supervisor(command, **kwargs):
                    action = command[3:]
                    commands.append(action)
                    return CompletedProcess(command, 0, stdout=status if action == ["status"] else "", stderr="")

                with patch("deploy.data_backup.subprocess.run", side_effect=supervisor), quiesce():
                    self.assertEqual({tuple(action) for action in commands[1:]}, {("stop", role) for role in running})
                self.assertEqual({tuple(action) for action in commands if action[0] == "start"},
                                 {("start", role) for role in running})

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
