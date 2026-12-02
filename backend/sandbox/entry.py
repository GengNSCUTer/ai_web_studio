"""镜像中的固定入口，以不同 UID 分开用户输出与导出暂存区。"""

import json
import os
from pathlib import Path
import resource
import stat
import sys

WORK = Path('/work')


def execute():
    limits = json.loads((WORK / 'limits.json').read_text())
    resource.setrlimit(resource.RLIMIT_FSIZE, (limits['artifact_bytes'], limits['artifact_bytes']))
    os.chdir(WORK)
    with (WORK / 'out/.stdout').open('wb') as out:
        os.dup2(out.fileno(), 1)
        os.dup2(out.fileno(), 2)
        os.execv(sys.executable, [sys.executable, '-I', '-B', '/work/task.py'])


def collect():
    limits = json.loads((WORK / 'limits.json').read_text())
    target_dir = WORK / 'export'
    manifest = []
    remaining = limits['artifact_bytes']
    for source in (WORK / 'out').iterdir():
        if source.name == '.stdout':
            continue
        if len(manifest) >= 16:
            raise ValueError('产物数超过上限')
        with safe_read(source) as handle:
            if os.fstat(handle.fileno()).st_size > remaining:
                raise ValueError('产物超出预算')
            data = handle.read(remaining + 1)
        remaining -= len(data)
        if remaining < 0:
            raise ValueError('产物超出预算')
        (target_dir / str(len(manifest))).write_bytes(data)
        manifest.append({'name': source.name, 'size': len(data)})
    with safe_read(WORK / 'out/.stdout') as handle:
        data = handle.read(limits['output_bytes'] + 1)
    if len(data) > limits['output_bytes']:
        raise ValueError('终端输出超出预算')
    (target_dir / 'stdout').write_bytes(data)
    (target_dir / 'manifest.json').write_text(json.dumps(manifest, ensure_ascii=False))


def safe_read(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise ValueError('产物必须是普通文件')
    return os.fdopen(fd, 'rb')


if __name__ == '__main__':
    if sys.argv[1] == 'execute':
        execute()
    elif sys.argv[1] == 'collect':
        collect()
