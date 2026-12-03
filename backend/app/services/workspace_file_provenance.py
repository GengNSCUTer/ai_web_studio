from __future__ import annotations

import hashlib
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.agent_runtime import FileRevision
from app.models.project_file import ProjectFile
from app.services.workspace_artifact_delivery import binary_fingerprint, publish_private_file


def content_hash(value: str) -> str:
    """生成项目文件内容的稳定摘要，不将正文写入来源元数据。"""

    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def ensure_current_revision(*, db: Session, project_file: ProjectFile) -> FileRevision:
    """返回当前文件内容对应的可审计版本，必要时只补建基线快照。

    ProjectFile 是当前可读内容，FileRevision 是用于审批 CAS、来源绑定和恢复的
    不可变快照。这里不修改文件正文；仅当正文与最新快照不一致时创建新基线。
    调用方仍负责自己的事务提交或回滚。
    """

    current = project_file.parsed_text or ""
    current_hash = content_hash(current)
    latest = db.scalars(
        select(FileRevision)
        .where(FileRevision.project_file_id == project_file.id)
        .order_by(FileRevision.revision_number.desc())
        .limit(1)
    ).first()
    if latest and latest.content_hash == current_hash:
        return latest

    revision = FileRevision(
        project_file_id=project_file.id,
        revision_number=(latest.revision_number + 1) if latest else 1,
        content_hash=current_hash,
        parsed_text=current,
        created_by="baseline_sync" if latest else "baseline",
    )
    db.add(revision)
    db.flush()
    return revision


def current_file_provenance(*, db: Session, project_file: ProjectFile) -> dict[str, str | int]:
    """返回可供 Source/Result Binding 使用的最小版本身份，不暴露用户或项目 ID。"""

    revision = ensure_current_revision(db=db, project_file=project_file)
    return {
        "file_id": project_file.id,
        "revision_id": revision.id,
        "revision_number": revision.revision_number,
        "content_hash": revision.content_hash,
        # 这不是 ACL 授权凭据；实际授权始终由 Provider 的 scoped SQL 重新检查。
        "access_scope": "current_user_current_project",
    }


def record_file_revision(db, project_file, updated, *, created_by, base=None, binary_digest=None,
                         binary_storage_key=None, binary_size=None, source_run_id=None, source_step_id=None):
    base = base or ensure_current_revision(db=db, project_file=project_file)
    project_file.parsed_text = updated
    revision = FileRevision(project_file_id=project_file.id, revision_number=base.revision_number + 1,
        content_hash=content_hash(updated or ""), parsed_text=updated or "", created_by=created_by,
        binary_digest=binary_digest, binary_storage_key=binary_storage_key, binary_size=binary_size,
        source_run_id=source_run_id, source_step_id=source_step_id)
    db.add(revision)
    return revision


def is_versioned_binary(file_name):
    return Path(file_name).suffix.lower() in {".docx", ".pptx", ".xlsx", ".pdf", ".png"}


def retain_binary_revision(db, file, revision, *, fingerprint=None, upload_dir=None):
    root = Path(upload_dir or settings.upload_dir).resolve()
    source = root / file.storage_key
    parts = (file.user_id, "project_documents", file.project_id)
    if source.resolve() != source or source.parent not in {root / file.user_id, root.joinpath(*parts)}:
        raise ValueError("正式文件存储范围已变化。")
    size, digest = fingerprint or binary_fingerprint(source)
    if revision.binary_digest and revision.binary_digest != digest:
        raise ValueError("正式文件与当前二进制版本不一致。")
    if revision.binary_storage_key is None:
        revision.binary_storage_key = file.storage_key if source.parent == root.joinpath(*parts) else publish_private_file(
            db, root, parts, file.file_name, source)
        revision.binary_digest, revision.binary_size = digest, size


def verify_binary_revision(file, revision):
    if not revision.binary_storage_key or not revision.binary_digest or revision.binary_size is None:
        raise ValueError("该历史版本没有可恢复的原件。")
    root = Path(settings.upload_dir).resolve()
    path = root / revision.binary_storage_key
    if (revision.project_file_id != file.id or path.resolve() != path
            or path.parent != root / file.user_id / "project_documents" / file.project_id
            or not path.is_file()
            or binary_fingerprint(path) != (revision.binary_size, revision.binary_digest)):
        raise ValueError("历史版本原件不存在或内容校验失败。")
