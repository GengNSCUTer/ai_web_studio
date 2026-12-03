import mimetypes
from functools import partial
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

import anyio
from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile, status
from fastapi.responses import FileResponse

from app.api.deps import get_current_user
from app.api.resource_limits import upload_capacity
from app.services.resource_quota_service import ResourceQuotaService
from app.core.config import settings
from app.models.user import User
from app.services.file_parser_service import DocumentParseError, DocumentParseLimitExceeded, FileParserService
from app.schemas.upload import UploadItemResponse

router = APIRouter(prefix="/uploads", tags=["uploads"])
MAX_IMAGE_BYTES = 10 * 1024 * 1024
MAX_FILE_BYTES = 20 * 1024 * 1024
MAX_UPLOAD_FILES = 10
MAX_BATCH_BYTES = 50 * 1024 * 1024
UPLOAD_READ_CHUNK_BYTES = 1024 * 1024
# 单独限制解析并发，不挤满普通同步路由使用的线程额度。
UPLOAD_PARSE_LIMITER = anyio.CapacityLimiter(2)
SUPPORTED_IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
SUPPORTED_TEXT_MIME_TYPES = {
    "application/pdf",
    "text/plain",
    "text/markdown",
    "text/x-markdown",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
}


@dataclass(frozen=True)
class PendingUpload:
    id: str
    original_name: str
    stored_name: str
    target_path: Path
    content: bytes
    mime_type: str
    kind: str


async def _read_upload_limited(file: UploadFile, *, max_bytes: int) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while chunk := await file.read(UPLOAD_READ_CHUNK_BYTES):
        total += len(chunk)
        if total > max_bytes:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"单文件不能超过 {max_bytes // (1024 * 1024)}MB",
            )
        chunks.append(chunk)
    return b"".join(chunks)


def _classify_upload(*, original_name: str, mime_type: str) -> str | None:
    suffix = Path(original_name).suffix.lower()
    if mime_type.startswith("image/") or suffix in SUPPORTED_IMAGE_EXTENSIONS:
        return "image"
    if suffix in FileParserService.SUPPORTED_EXTENSIONS or mime_type in SUPPORTED_TEXT_MIME_TYPES:
        return "file"
    return None


@router.post("", response_model=list[UploadItemResponse])
async def upload_files(
    files: list[UploadFile] = File(...),
    current_user: User = Depends(get_current_user),
    capacity_token: str = Depends(upload_capacity, scope="request"),
) -> list[UploadItemResponse]:
    if len(files) > MAX_UPLOAD_FILES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"单次最多上传 {MAX_UPLOAD_FILES} 个文件",
        )
    user_dir = Path(settings.upload_dir) / current_user.id
    pending_uploads: list[PendingUpload] = []
    batch_bytes = 0

    for file in files:
        original_name = Path(file.filename or "upload.bin").name
        suffix = Path(original_name).suffix
        generated_id = str(uuid4())
        stored_name = f"{generated_id}{suffix}"
        target_path = user_dir / stored_name
        mime_type = file.content_type or mimetypes.guess_type(original_name)[0] or "application/octet-stream"
        kind = _classify_upload(original_name=original_name, mime_type=mime_type)
        if not kind:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="当前仅支持图片（png/jpg/jpeg/webp/gif）以及 txt、md、pdf、docx、pptx、xlsx 文档上传",
            )
        max_bytes = MAX_IMAGE_BYTES if kind == "image" else MAX_FILE_BYTES
        content = await _read_upload_limited(file, max_bytes=max_bytes)
        batch_bytes += len(content)
        if batch_bytes > MAX_BATCH_BYTES:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"单批上传总大小不能超过 {MAX_BATCH_BYTES // (1024 * 1024)}MB",
            )
        pending_uploads.append(
            PendingUpload(
                id=generated_id,
                original_name=original_name,
                stored_name=stored_name,
                target_path=target_path,
                content=content,
                mime_type=mime_type,
                kind=kind,
            )
        )

    if isinstance(capacity_token, str):
        # 读取和校验完本批实际大小后再预留；失败不会创建目标文件。
        await anyio.to_thread.run_sync(ResourceQuotaService().reserve_upload, capacity_token, batch_bytes)
    return await anyio.to_thread.run_sync(
        partial(_persist_upload_batch, pending_uploads, user_id=current_user.id),
        limiter=UPLOAD_PARSE_LIMITER,
    )


def _persist_upload_batch(pending_uploads: list[PendingUpload], *, user_id: str) -> list[UploadItemResponse]:
    """在线程中完成落盘、解析和失败清理，不在事件循环中运行同步解析器。"""
    uploaded_items: list[UploadItemResponse] = []
    parser = FileParserService()
    written_paths: list[Path] = []
    try:
        for item in pending_uploads:
            item.target_path.parent.mkdir(parents=True, exist_ok=True)
            # 先登记再写，写入一半失败时也清除残留文件。
            written_paths.append(item.target_path)
            item.target_path.write_bytes(item.content)

            try:
                parsed_text = parser.parse_file(item.target_path) if item.kind == "file" else None
            except DocumentParseLimitExceeded as exc:
                raise HTTPException(status_code=413, detail=str(exc)) from exc
            except DocumentParseError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            if item.kind == "file" and not parsed_text:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"文档解析失败：{item.original_name} 未提取到有效文本，请检查文件内容后重试",
                )
            uploaded_items.append(
                UploadItemResponse(
                    id=item.id,
                    file_name=item.original_name,
                    mime_type=item.mime_type,
                    file_size=len(item.content),
                    kind=item.kind,
                    storage_key=f"{user_id}/{item.stored_name}",
                    parsed_text=parsed_text[:parser.PREVIEW_CHARS] if parsed_text else None,
                )
            )
    except Exception:
        for path in written_paths:
            path.unlink(missing_ok=True)
        raise

    return uploaded_items


@router.get("/file")
def get_uploaded_file(
    storage_key: str = Query(..., min_length=1),
    current_user: User = Depends(get_current_user),
) -> FileResponse:
    normalized_key = storage_key.strip().replace("\\", "/")
    if not normalized_key.startswith(f"{current_user.id}/"):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="File not found")

    _, _, relative_name = normalized_key.partition("/")
    user_dir = (Path(settings.upload_dir) / current_user.id).resolve()
    file_path = (user_dir / relative_name).resolve()
    if user_dir not in file_path.parents:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="File not found")
    if not file_path.exists() or not file_path.is_file():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="File not found")

    media_type = mimetypes.guess_type(file_path.name)[0] or "application/octet-stream"
    return FileResponse(
        path=file_path,
        media_type=media_type,
        filename=file_path.name,
    )
