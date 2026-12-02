"""沙箱审批与隔离产物共用的数据约束。"""

import os
import re
from dataclasses import dataclass
from pathlib import PurePosixPath


class SandboxPolicyError(ValueError):
    pass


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
