"""隔离内部的通用Python入口；权限边界由namespace/seccomp而非此帮助函数提供。"""

from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import re
import sys


class BoundedOutput(io.StringIO):
    def write(self, value):
        if self.tell() + len(value) > 65536:
            raise ValueError('标准输出超过65536字符')
        return super().write(value)


def install_offline_process_filter():
    """在 Docker 默认策略之上禁止通用 Python 启动其他程序、进程或网络。"""
    import ctypes
    import errno

    library = ctypes.CDLL("libseccomp.so.2")
    library.seccomp_init.restype = ctypes.c_void_p
    library.seccomp_init.argtypes = [ctypes.c_uint32]
    library.seccomp_syscall_resolve_name.argtypes = [ctypes.c_char_p]
    library.seccomp_rule_add.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int, ctypes.c_uint]
    library.seccomp_load.argtypes = [ctypes.c_void_p]
    library.seccomp_release.argtypes = [ctypes.c_void_p]
    context = library.seccomp_init(0x7fff0000)
    if not context:
        raise RuntimeError("通用 Python 的系统调用策略初始化失败。")
    try:
        names = ("execve", "execveat", "fork", "vfork", "clone", "clone3", "socket", "socketpair",
                 "connect", "io_uring_setup", "io_uring_enter", "io_uring_register", "unshare", "setns")
        for name in names:
            syscall = library.seccomp_syscall_resolve_name(name.encode())
            if syscall >= 0 and library.seccomp_rule_add(context, 0x00050000 | errno.EPERM, syscall, 0) != 0:
                raise RuntimeError("通用 Python 的系统调用规则安装失败。")
        if library.seccomp_load(context) != 0:
            raise RuntimeError("通用 Python 的系统调用策略加载失败。")
    finally:
        library.seccomp_release(context)


def main(*, docker=False):
    if docker:
        install_offline_process_filter()
    artifacts = []
    output = BoundedOutput()

    def emit_artifact(name, content):
        if (not isinstance(name, str) or not re.fullmatch(r'[A-Za-z0-9_-]+\.(md|txt|json|csv)', name)
                or not isinstance(content, str) or '\x00' in content or len(artifacts) >= 16):
            raise ValueError('产物名称、类型或数量不符合要求')
        artifacts.append({'name': name, 'content': content})
        if sum(len(item['content'].encode()) for item in artifacts) > 512 * 1024:
            raise ValueError('产物超过512KiB')

    # 任意Python不是Python层白名单；用户可导入标准库，真实隔离靠操作系统执行。
    source = Path('/input/program.py').read_text(encoding='utf-8')
    with redirect_stdout(output):
        exec(compile(source, '<submitted>', 'exec'), {
            '__name__': '__main__', 'emit_artifact': emit_artifact,
            'input_dir': Path('/input/files'),
        })
    print(json.dumps({'stdout': output.getvalue(), 'artifacts': artifacts}, ensure_ascii=False))


if __name__ == '__main__':
    main(docker=sys.argv[1:] == ["--docker"])
