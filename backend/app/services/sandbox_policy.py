"""沙箱审批与隔离产物共用的数据约束。"""

import os
import re
from dataclasses import dataclass
from pathlib import PurePosixPath
from urllib.parse import urlsplit


class SandboxPolicyError(ValueError):
    pass


@dataclass(frozen=True)
class SandboxSessionLimits:
    workers: int
    per_user: int
    per_user_sessions: int
    global_sessions: int
    idle_seconds: int
    lifetime_seconds: int

    @classmethod
    def configured(cls):
        settings = cls(*(int(os.getenv(name, str(default))) for name, default in (
            ("AIWS_SANDBOX_CONCURRENCY", 2), ("AIWS_SANDBOX_USER_CONCURRENCY", 1),
            ("AIWS_SANDBOX_USER_SESSIONS", 3), ("AIWS_SANDBOX_GLOBAL_SESSIONS", 12), ("AIWS_SANDBOX_IDLE_SECONDS", 300),
            ("AIWS_SANDBOX_SESSION_SECONDS", 3600),
        )))
        if not (1 <= settings.per_user <= settings.workers <= 16 and 1 <= settings.per_user_sessions <= min(16, settings.global_sessions)
                and settings.workers <= settings.global_sessions <= 128
                and 30 <= settings.idle_seconds <= settings.lifetime_seconds <= 86400):
            raise SandboxPolicyError("沙箱会话资源设置无效。")
        return settings


@dataclass(frozen=True)
class SandboxSubmissionLimits:
    sessions_per_hour: int
    approvals_per_hour: int
    commands_per_hour: int

    @classmethod
    def from_policy(cls, policy):
        values = policy.get("submission_limits")
        if values is None:
            values = {
                "sessions_per_hour": int(os.getenv("AIWS_SANDBOX_SESSIONS_PER_HOUR", "6")),
                "approvals_per_hour": int(os.getenv("AIWS_SANDBOX_APPROVALS_PER_HOUR", "20")),
                "commands_per_hour": int(os.getenv("AIWS_SANDBOX_COMMANDS_PER_HOUR", "120")),
            }
        limits = cls(**values)
        if min(limits.sessions_per_hour, limits.approvals_per_hour, limits.commands_per_hour) <= 0:
            raise SandboxPolicyError("沙箱提交配额必须为正数。")
        return limits


def workspace_path(value):
    if (not isinstance(value, str) or not 1 <= len(value) <= 240 or "\\" in value
            or any(not part or part.startswith(".") or not re.fullmatch(r"[\w .()-]{1,100}", part)
                   for part in value.split("/"))):
        raise SandboxPolicyError("沙箱工作区需要可见文件的相对路径。")
    return value


def runtime_command(runtime, program, arguments):
    allowed = {"python": "/usr/local/bin/python"}
    if runtime == "coding":
        allowed.update(node="/usr/local/bin/node", go="/usr/local/go/bin/go", git="/usr/bin/git")
    if program not in allowed or not isinstance(arguments, list) or len(arguments) > 32 or any(
            not isinstance(item, str) or len(item) > 2048 or "\x00" in item for item in arguments):
        raise SandboxPolicyError("当前镜像不支持该命令或参数格式。")
    return [allowed[program], *arguments]


def browser_url(url, hosts):
    if not isinstance(url, str) or len(url) > 4000 or any(ord(char) < 33 or char == "\\" for char in url):
        raise SandboxPolicyError("浏览器仅允许白名单内的 HTTPS URL。")
    parsed = urlsplit(url)
    if parsed.scheme != "https" or parsed.netloc != parsed.hostname or parsed.hostname not in hosts:
        raise SandboxPolicyError("浏览器仅允许白名单内的 HTTPS URL。")
    return url


@dataclass(frozen=True)
class SandboxLimits:
    cpus: str
    memory: str
    seconds: int
    input_bytes: int
    artifact_bytes: int
    output_bytes: int
    disk_bytes: int

    @classmethod
    def configured(cls):
        mib = 1024 * 1024
        values = cls(os.getenv("AIWS_SANDBOX_CPU", "2"), os.getenv("AIWS_SANDBOX_MEMORY", "2Gi"),
                     int(os.getenv("AIWS_SANDBOX_SECONDS", "120")),
                     int(os.getenv("AIWS_SANDBOX_INPUT_BYTES", str(32 * mib))),
                     int(os.getenv("AIWS_SANDBOX_ARTIFACT_BYTES", str(32 * mib))),
                     int(os.getenv("AIWS_SANDBOX_OUTPUT_BYTES", str(64 * 1024))),
                     int(os.getenv("AIWS_SANDBOX_DISK_BYTES", str(256 * mib))))
        if not re.fullmatch(r"[1-9][0-9]*m?", values.cpus) or not re.fullmatch(r"[1-9][0-9]*(?:Mi|Gi)", values.memory):
            raise SandboxPolicyError("沙箱 CPU 或内存配置无效。")
        if min(values.seconds, values.input_bytes, values.artifact_bytes, values.output_bytes, values.disk_bytes) <= 0:
            raise SandboxPolicyError("沙箱资源限额必须为正数。")
        if values.disk_bytes < values.input_bytes + values.artifact_bytes + values.output_bytes:
            raise SandboxPolicyError("沙箱磁盘限额无法容纳配置的输入和输出。")
        return values


MIME_TYPES = {
    ".md": "text/markdown", ".txt": "text/plain", ".json": "application/json", ".csv": "text/csv",
    ".pdf": "application/pdf", ".png": "image/png",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
}


def artifact_name(value):
    if (not isinstance(value, str) or not re.fullmatch(r"[^/\\\x00-\x1f\x7f]{1,160}", value)
            or value.startswith(".") or PurePosixPath(value).suffix.lower() not in MIME_TYPES):
        raise SandboxPolicyError("隔离产物的文件名或类型不受支持。")
    return value


def validate_code(value: str) -> str:
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        raise SandboxPolicyError("Python 代码不能为空或包含空字符。")
    try:
        size = len(value.encode("utf-8"))
    except UnicodeError as exc:
        raise SandboxPolicyError("代码必须为有效 UTF-8 文本。") from exc
    if size > 65536:
        raise SandboxPolicyError("Python 代码超过 64 KiB，请拆分或使用审核脚本。")
    return value
