"""将已授权的文件产物交付为独立的工作区文件。"""

import os
from functools import lru_cache
from hashlib import file_digest, sha256
from pathlib import Path
import re
import shutil
from tempfile import NamedTemporaryFile
from uuid import NAMESPACE_URL, uuid4, uuid5

from sqlalchemy import create_engine, select, text

from app.models.project_file import ProjectFile


def binary_fingerprint(data):
    if isinstance(data, Path):
        with data.open("rb") as source:
            digest = file_digest(source, "sha256").hexdigest()
            return source.tell(), digest
    return len(data), sha256(data).hexdigest()


def read_utf8_file(path):
    with path.open(encoding="utf-8", newline="") as source:
        return source.read()


def store_workspace_artifact(db, *, upload_dir, delivery_id, user_id, project_id, file_name, mime_type, text, data):
    file_id = str(uuid5(NAMESPACE_URL, delivery_id))
    existing = db.get(ProjectFile, file_id)
    if existing:
        if (existing.user_id, existing.project_id) != (user_id, project_id):
            raise ValueError("文件交付记录归属不一致。")
        return existing
    key = publish_private_file(db, upload_dir, (user_id, "project_documents", project_id), file_name, data)
    item = ProjectFile(id=file_id, project_id=project_id, user_id=user_id, kind="generated_document",
        file_name=file_name, mime_type=mime_type, file_size=data.stat().st_size if isinstance(data, Path) else len(data), parsed_text=text,
        storage_key=key)
    db.add(item)
    db.flush()
    return item


def publish_private_file(db, upload_dir, parts, name, data):
    """在主事务失败或进程退出时，已有回收队列仍持有新文件的钥匙。"""
    file_id = uuid4().hex
    key = private_file_key(parts, file_id, name)
    bind = db.get_bind()
    if bind.dialect.name == "postgresql":
        with _reservation_engine(bind.engine.url).begin() as connection:
            connection.execute(text("""INSERT INTO aiws_graph.export_cleanup(storage_key,available_at)
                VALUES (:key,now()+interval '5 minutes')"""), {"key": key})
        confirm_export_cleanup_reservation(db, key)
    write_private_file(upload_dir, parts, file_id, name, data, recoverable=True)
    return key


@lru_cache(maxsize=4)
def _reservation_engine(url):
    # 原业务连接仍持有版本锁，预约独立提交且不争用业务连接池。
    return create_engine(url, pool_size=1, max_overflow=1, pool_pre_ping=True)


def private_file_key(parts, file_id, file_name):
    if not all(re.fullmatch(r"[a-zA-Z0-9_-]+", part) for part in (*parts, file_id)):
        raise ValueError("文件归属标识非法。")
    suffix = Path(file_name).suffix.lower()
    if not re.fullmatch(r"\.[a-z0-9]+", suffix):
        raise ValueError("文件扩展名无效。")
    return Path(*parts, f"artifact-{file_id}{suffix}").as_posix()


def write_private_file(upload_dir, parts, file_id, file_name, data, *, recoverable=False):
    key = Path(private_file_key(parts, file_id, file_name))
    root = Path(upload_dir).resolve()
    root.mkdir(parents=True, exist_ok=True)
    directory = root
    for part in key.parts[:-1]:
        directory /= part
        if directory.is_symlink():
            raise ValueError("交付目录包含符号链接。")
        directory.mkdir(exist_ok=True)
    target = directory / key.name
    if target.is_symlink():
        raise ValueError("交付路径包含符号链接。")
    # 可恢复导出的临时文件也用已登记的稳定名称，进程退出后能一起回收。
    if recoverable:
        temp = target.with_name(f".{target.name}.tmp")
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW
        handle = os.fdopen(os.open(temp, flags, 0o600), "wb")
    else:
        handle = NamedTemporaryFile(dir=directory, prefix=".artifact.", delete=False)
        temp = Path(handle.name)
    try:
        with handle:
            if isinstance(data, Path):
                with data.open("rb") as source:
                    shutil.copyfileobj(source, handle, length=128 * 1024)
            else:
                handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, target)
        if recoverable:
            fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
    finally:
        temp.unlink(missing_ok=True)
    return target.relative_to(root).as_posix()


def private_export_path(upload_dir, storage_key, *, legacy_temp=False):
    key = Path(storage_key)
    pattern = r"\.artifact\.[a-z0-9_]{8}" if legacy_temp else r"artifact-[a-zA-Z0-9_-]+\.[a-z0-9]+"
    if (len(key.parts) != 4 or key.parts[1] != "chat_exports"
            or not all(re.fullmatch(r"[a-zA-Z0-9_-]+", part) for part in (key.parts[0], key.parts[2]))
            or not re.fullmatch(pattern, key.name)):
        raise ValueError("私有文件路径不合法。")
    root = Path(upload_dir).resolve()
    path = root / key
    if path.resolve() != path:
        raise ValueError("文件路径已变化。")
    return path


def read_private_export(upload_dir, user_id, chat_id, storage_key):
    path = private_export_path(upload_dir, storage_key)
    if (path.parts[-4], path.parts[-2]) != (user_id, chat_id):
        raise ValueError("文件存储范围已变化。")
    with path.open("rb") as handle:
        data = handle.read(5 * 1024 * 1024 + 1)
    if len(data) > 5 * 1024 * 1024:
        raise ValueError("文件产物超过读取上限。")
    return data


def reserve_export_cleanup(db, key, *, available_at=None):
    if db.get_bind().dialect.name == "postgresql":
        db.execute(text("""INSERT INTO aiws_graph.export_cleanup(storage_key,available_at)
            VALUES (:key,coalesce(:available_at,now()+interval '5 minutes')) ON CONFLICT (storage_key) DO NOTHING"""),
            {"key": key, "available_at": available_at})


def release_staging_cleanup(db, key):
    if db.get_bind().dialect.name == "postgresql":
        db.execute(text("DELETE FROM aiws_graph.export_cleanup WHERE storage_key=:key"), {"key": key})


def confirm_export_cleanup_reservation(db, key):
    # 事务完成前回收 Worker 无法领取。异常回滚或进程退出时预约恢复可见。
    if db.get_bind().dialect.name == "postgresql":
        result = db.execute(text("DELETE FROM aiws_graph.export_cleanup WHERE storage_key=:key"), {"key": key})
        if not result.rowcount:
            raise ValueError("私有文件写入预约已失效。")


def cleanup_private_exports(db, upload_dir, *, limit=32):
    """每批回收已失去 Store 归属的私有文件，磁盘错误延迟重试。"""
    if db.get_bind().dialect.name != "postgresql":
        return 0
    rows = db.execute(text("""SELECT storage_key FROM aiws_graph.export_cleanup WHERE available_at<=now()
        ORDER BY available_at,storage_key LIMIT :limit FOR UPDATE SKIP LOCKED"""), {"limit": limit}).scalars().all()
    for key in rows:
        try:
            path = _cleanup_path(db, upload_dir, key)
        except (RuntimeError, ValueError):
            # 不触碰非法路径，只移除无效回收请求。
            path = None
        try:
            if path:
                if Path(key).parts[0] == "_sandbox_staging" and path.is_dir():
                    shutil.rmtree(path)
                else:
                    path.unlink(missing_ok=True)
                path.with_name(f".{path.name}.tmp").unlink(missing_ok=True)
                try:
                    path.parent.rmdir()
                    if Path(key).parts[0] == "_sandbox_staging":
                        path.parents[1].rmdir()
                except OSError:
                    pass
        except OSError:
            db.execute(text("""UPDATE aiws_graph.export_cleanup SET attempts=attempts+1,
                available_at=now()+make_interval(secs=>least(3600,60*power(2,least(attempts,6))))
                WHERE storage_key=:key"""), {"key": key})
        else:
            db.execute(text("DELETE FROM aiws_graph.export_cleanup WHERE storage_key=:key"), {"key": key})
    db.commit()
    return len(rows)


def _cleanup_path(db, upload_dir, key):
    from app.models.agent_runtime import FileRevision
    from app.models.knowledge import KnowledgeDocument
    from app.models.plugin import SandboxWorkspaceFile

    parts = Path(key).parts
    sandbox_copy = len(parts) == 4 and parts[0] == "_sandbox_workspace"
    staging = len(parts) == 4 and parts[0] == "_sandbox_staging"
    if sandbox_copy or staging or len(parts) == 4 and parts[1] == "project_documents":
        filename = parts[-1]
        if not re.fullmatch(r"artifact-[a-zA-Z0-9_-]+\.[a-z0-9]+", filename) or private_file_key(parts[:-1],
                Path(filename).stem.removeprefix("artifact-"), filename) != key:
            return None
        if staging:
            references = ()
        elif sandbox_copy:
            references = (select(SandboxWorkspaceFile.storage_key).where(
                SandboxWorkspaceFile.session_id == parts[2], SandboxWorkspaceFile.storage_key == key),)
        else:
            references = tuple(select(model.storage_key).where(model.user_id == parts[0], model.storage_key == key)
                               for model in (ProjectFile, KnowledgeDocument))
            references += (select(FileRevision.binary_storage_key).where(FileRevision.binary_storage_key == key),)
        if any(db.scalar(query.limit(1)) for query in references):
            return None
        root = Path(upload_dir).resolve()
        path = root / key
        return path if path.resolve() == path else None
    return private_export_path(upload_dir, key, legacy_temp=Path(key).name.startswith(".artifact."))
