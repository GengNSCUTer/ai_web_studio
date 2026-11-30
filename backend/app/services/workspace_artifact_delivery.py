"""将已授权的文件产物交付为独立的工作区文件。"""

import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
from uuid import NAMESPACE_URL, uuid5

from app.models.project_file import ProjectFile


def store_workspace_artifact(db, *, upload_dir, delivery_id, user_id, project_id, file_name, mime_type, text, data):
    file_id = str(uuid5(NAMESPACE_URL, delivery_id))
    existing = db.get(ProjectFile, file_id)
    if existing:
        if (existing.user_id, existing.project_id) != (user_id, project_id):
            raise ValueError("文件交付记录归属不一致。")
        return existing
    key = write_private_file(upload_dir, (user_id, "project_documents", project_id), file_id, file_name, data)
    item = ProjectFile(id=file_id, project_id=project_id, user_id=user_id, kind="generated_document",
        file_name=file_name, mime_type=mime_type, file_size=len(data), parsed_text=text,
        storage_key=key)
    db.add(item)
    db.flush()
    return item


def write_private_file(upload_dir, parts, file_id, file_name, data):
    root = Path(upload_dir).resolve()
    root.mkdir(parents=True, exist_ok=True)
    directory = root
    for part in parts:
        if not re.fullmatch(r"[a-zA-Z0-9_-]+", part):
            raise ValueError("文件归属标识非法。")
        directory = directory / part
        if directory.is_symlink():
            raise ValueError("交付目录包含符号链接。")
        directory.mkdir(exist_ok=True)
    suffix = Path(file_name).suffix.lower()
    if not re.fullmatch(r"\.[a-z0-9]+", suffix):
        raise ValueError("文件扩展名无效。")
    target = directory / f"artifact-{file_id}{suffix}"
    if target.is_symlink():
        raise ValueError("交付路径包含符号链接。")
    # 逻辑文件ID及路径稳定。进程在文件落地后退出时，下次批准仍使用同一文件名和字节。
    with NamedTemporaryFile(dir=directory, prefix=".artifact.", delete=False) as tmp:
        temp = Path(tmp.name)
        try:
            tmp.write(data)
            tmp.flush()
            os.fsync(tmp.fileno())
            os.replace(temp, target)
        finally:
            temp.unlink(missing_ok=True)
    return target.relative_to(root).as_posix()


def read_private_export(upload_dir, user_id, chat_id, storage_key):
    key = Path(storage_key)
    if key.parts[:3] != (user_id, "chat_exports", chat_id) or len(key.parts) != 4:
        raise ValueError("文件存储范围已变化。")
    root = Path(upload_dir).resolve()
    path = root.joinpath(key)
    if path.resolve() != path:
        raise ValueError("文件路径已变化。")
    with path.open("rb") as handle:
        data = handle.read(5 * 1024 * 1024 + 1)
    if len(data) > 5 * 1024 * 1024:
        raise ValueError("文件产物超过读取上限。")
    return data
