"""OpenSandbox 内的受信文件交接。仅任务进程使用 agent UID。"""

from contextlib import contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import resource
import shutil
import signal
import stat
import subprocess
import sys
import time

WORK = Path('/work')
STAGE = WORK / '.aiws-stage'
SNAPSHOT = WORK / '.aiws-snapshot'
AGENT = 10001
KERNEL = WORK / '.aiws-kernel'
KERNEL_PID = WORK / '.aiws-kernel.pid'


def kernel_pid():
    return int(KERNEL_PID.read_text()) if KERNEL_PID.is_file() else None


def reset_processes(*, keep_kernel=True):
    kernel = kernel_pid() if keep_kernel else None
    if kernel:
        try:
            os.kill(kernel, signal.SIGSTOP)
        except ProcessLookupError:
            kernel = None
    deadline = time.monotonic() + 3
    while True:
        active = []
        for path in Path('/proc').iterdir():
            if not path.name.isdecimal():
                continue
            try:
                value = (path / 'status').read_text()
                uid = re.search(r'^Uid:\s+(\d+)', value, re.M)
                if not uid or int(uid[1]) != AGENT or re.search(r'^State:\s+[ZX]', value, re.M):
                    continue
                if int(path.name) == kernel:
                    if not re.search(r'^State:\s+[Tt]', value, re.M):
                        active.append(path.name)
                    continue
                os.kill(int(path.name), signal.SIGKILL)
                active.append(path.name)
            except (FileNotFoundError, ProcessLookupError):
                continue
        if not active:
            return
        if time.monotonic() > deadline:
            raise RuntimeError('上一步骤的隔离进程未退出')
        time.sleep(0.03)


def reset(*, keep_workspace=False):
    reset_processes()
    for name in ('in', 'out', 'workspace', 'skill', STAGE.name, SNAPSHOT.name, '.aiws-browser'):
        if keep_workspace and name == 'workspace':
            continue
        path = WORK / name
        if path.is_symlink():
            raise ValueError('受信目录发生变化')
        if path.exists():
            shutil.rmtree(path)
    os.mkdir(STAGE, 0o700)
    os.mkdir(SNAPSHOT, 0o700)
    os.mkdir(WORK / 'out', 0o755)
    os.chown(WORK / 'out', AGENT, AGENT)
    os.mkdir(WORK / '.aiws-browser', 0o700)
    os.chown(WORK / '.aiws-browser', AGENT, AGENT)


def stage():
    for name in ('in', 'skill', 'workspace'):
        source = STAGE / name
        if name == 'workspace' and (WORK / name).exists():
            sync_workspace(source, WORK / name)
            continue
        source.mkdir(mode=0o755, exist_ok=True)
        if name == 'workspace':
            for root, dirs, files in os.walk(source):
                os.chown(root, AGENT, AGENT)
                for item in files:
                    os.chown(Path(root) / item, AGENT, AGENT)
        source.rename(WORK / name)
    for name in ('task.py', 'limits.json', 'session-command.json'):
        (STAGE / name).replace(WORK / name)
    # 同一个项目输入同时保留只读原件和可写工作副本。


def sync_workspace(source, target):
    for name in json.loads((STAGE / 'removed.json').read_text()):
        path = target / name
        path.unlink()
        for directory in path.parents:
            if directory == target or any(directory.iterdir()):
                break
            directory.rmdir()
    if not source.exists():
        return
    for root, dirs, files in os.walk(source):
        relative = Path(root).relative_to(source)
        for name in dirs:
            path = target / relative / name
            path.mkdir(exist_ok=True)
            os.chown(path, AGENT, AGENT)
        for name in files:
            path = target / relative / name
            if path.is_dir():
                shutil.rmtree(path)
            (Path(root) / name).replace(path)
            os.chown(path, AGENT, AGENT)


def ensure_kernel():
    pid = kernel_pid()
    if pid:
        try:
            os.kill(pid, 0)
            if stat.S_ISSOCK((KERNEL / 'kernel.sock').lstat().st_mode) and not re.search(
                    r'^State:\s+[ZX]', (Path('/proc') / str(pid) / 'status').read_text(), re.M):
                print('reused')
                os.kill(pid, signal.SIGCONT)
                return
        except (FileNotFoundError, ProcessLookupError):
            pass
    reset_processes(keep_kernel=False)
    if KERNEL.exists():
        shutil.rmtree(KERNEL)
    os.mkdir(KERNEL, 0o700)
    os.chown(KERNEL, AGENT, AGENT)
    command = [sys.executable, '-I', '/work/.aiws-kernel.py', 'serve']
    process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               user=AGENT, group=AGENT, extra_groups=[], start_new_session=True)
    KERNEL_PID.write_text(str(process.pid))
    deadline = time.monotonic() + 4
    while not (KERNEL / 'kernel.sock').is_socket():
        if process.poll() is not None or time.monotonic() > deadline:
            raise RuntimeError('Python Kernel 未就绪')
        time.sleep(0.05)
    print('created')


def restart_kernel():
    reset_processes(keep_kernel=False)
    KERNEL_PID.unlink(missing_ok=True)
    (WORK / 'out/.stdout').touch()


def execute():
    limits = json.loads((WORK / 'limits.json').read_text())
    resource.setrlimit(resource.RLIMIT_FSIZE, (limits['artifact_bytes'], limits['artifact_bytes']))
    command = json.loads((WORK / 'session-command.json').read_text())
    argv = command['argv']
    os.chdir(WORK / 'workspace' if command['task_workspace'] else WORK)
    with (WORK / 'out/.stdout').open('wb') as out:
        os.dup2(out.fileno(), 1)
        os.dup2(out.fileno(), 2)
        os.execv(argv[0], argv)


@contextmanager
def regular(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as handle:
        if not stat.S_ISREG(os.fstat(fd).st_mode) or os.fstat(fd).st_nlink != 1:
            raise ValueError('只允许独立的普通文件')
        yield handle


def collect():
    reset_processes()
    limits = json.loads((WORK / 'limits.json').read_text())
    marker = WORK / '.aiws-input-manifest'
    baseline = json.loads(marker.read_text()) if marker.is_file() else {}
    manifest = {}
    for group, budget, count in (('workspace', limits['input_bytes'], 256), ('out', limits['artifact_bytes'], 16)):
        files = []
        root = WORK / group
        for directory, dirs, names in os.walk(root, followlinks=False):
            for child in dirs:
                if (Path(directory) / child).is_symlink():
                    raise ValueError('工作区不接受软链接目录')
            if group == 'out' and dirs:
                raise ValueError('交付文件须位于 /work/out 根目录')
            for name in sorted(names):
                source = Path(directory) / name
                if source == WORK / 'out/.stdout':
                    continue
                if len(files) >= count:
                    raise ValueError('文件数量超过限额')
                with regular(source) as handle:
                    size = os.fstat(handle.fileno()).st_size
                    if size > budget:
                        raise ValueError('文件字节数超过限额')
                    digest = sha256()
                    prior = baseline.get(source.relative_to(root).as_posix()) if group == 'workspace' else None
                    if prior:
                        for chunk in iter(lambda: handle.read(64 * 1024), b''):
                            digest.update(chunk)
                        handle.seek(0)
                    if not prior or digest.hexdigest() != prior:
                        digest = sha256()
                        with (SNAPSHOT / f'{group}-{len(files)}').open('wb') as out:
                            for chunk in iter(lambda: handle.read(64 * 1024), b''):
                                out.write(chunk)
                                digest.update(chunk)
                budget -= size
                files.append({'name': source.relative_to(root).as_posix(), 'size': size, 'digest': digest.hexdigest()})
        manifest[group] = files
    with regular(WORK / 'out/.stdout') as handle:
        log = handle.read(limits['output_bytes'] + 1)
    if len(log) > limits['output_bytes']:
        raise ValueError('终端输出超出预算')
    (SNAPSHOT / 'stdout').write_bytes(log)
    (SNAPSHOT / 'manifest.json').write_text(json.dumps(manifest, ensure_ascii=False))


if __name__ == '__main__':
    {'reset': reset, 'reset-keep': lambda: reset(keep_workspace=True), 'stage': stage, 'execute': execute, 'collect': collect,
     'kernel': ensure_kernel, 'kernel-restart': restart_kernel}[sys.argv[1]]()
