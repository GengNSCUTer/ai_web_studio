"""把文本渲染为可下载产物，供聊天工具与已完成回答的导出入口使用。"""

from io import BytesIO
from pathlib import Path

from app.services.document_delivery_service import DocumentDeliveryService


MIME_TYPES = {
    "markdown": "text/markdown; charset=utf-8",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "text": "text/plain; charset=utf-8",
}
MAX_ARTIFACT_CHARS = 500_000


def render_text_artifact(*, file_name, file_format, text, references=()):
    if not text.strip() or len(text) > MAX_ARTIFACT_CHARS:
        raise ValueError("正文为空或超过 50 万字符，请拆分后导出。")
    if (not file_name or Path(file_name).name != file_name or "\\" in file_name
            or len(file_name) > 160 or any(ord(char) < 32 or ord(char) == 127 for char in file_name)
            or file_name.strip() in {"", ".", ".."}):
        raise ValueError("文件名无效。")
    if file_format not in MIME_TYPES:
        raise ValueError("不支持该文件格式。")
    references = list(dict.fromkeys(reference for reference in references if reference))[:100]
    if file_format == "text":
        file_name = Path(file_name).with_suffix(".txt").name
        data = DocumentDeliveryService._markdown_with_sources(text, references).encode()
    else:
        file_name = DocumentDeliveryService._safe_file_name(file_name, file_format)
        if file_format == "markdown":
            data = DocumentDeliveryService._markdown_with_sources(text, references).encode()
        else:
            target = BytesIO()
            DocumentDeliveryService._render_docx(text, references, target)
            data = target.getvalue()
    return file_name, MIME_TYPES[file_format], data
