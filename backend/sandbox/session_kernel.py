"""只在当前隔离容器保留 Python 变量，通过本地 Unix socket 收发代码。"""

from contextlib import redirect_stderr, redirect_stdout
import json
import os
from pathlib import Path
import socket
import sys
import traceback

ROOT = Path('/work/.aiws-kernel')
PATH = ROOT / 'kernel.sock'


class Output:
    def __init__(self, target, limit):
        self.target, self.limit = target, limit

    def write(self, value):
        encoded = value.encode('utf-8', errors='replace')
        size = min(len(encoded), self.limit)
        self.target.write(encoded[:size])
        self.limit -= size
        return len(value)

    def flush(self):
        self.target.flush()


def serve():
    namespace = {'__name__': '__main__'}
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
        server.bind(str(PATH))
        server.listen(1)
        while True:
            connection, _ = server.accept()
            with connection:
                try:
                    if not connection.recv(1):
                        continue
                    with (Path('/work/out') / '.stdout').open('wb') as target:
                        result = evaluate(namespace, Output(target, json.loads(Path('/work/limits.json').read_text())['output_bytes']))
                    connection.sendall(result)
                except OSError:
                    continue


def evaluate(namespace, output):
    os.chdir('/work/workspace')
    with redirect_stdout(output), redirect_stderr(output):
        try:
            source = Path('/work/task.py').read_text()
            exec(compile(source, '<aiws-kernel>', 'exec'), namespace)
            return b'1'
        except BaseException:
            traceback.print_exc()
            return b'0'


def invoke():
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.connect(str(PATH))
        client.sendall(b'E')
        if client.recv(1) != b'1':
            raise SystemExit(1)
    # 常驻 Kernel 仍通过本地 IPC 执行，调用进程将输出交给 execd 日志接口。
    fd = os.open('/work/out/.stdout', os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as log:
        limit = json.loads(Path('/work/limits.json').read_text())['output_bytes']
        sys.stdout.buffer.write(log.read(limit + 1))


if __name__ == '__main__':
    {'serve': serve, 'invoke': invoke}[sys.argv[1]]()
