"""私有文件产物下载，权限来自业务存储中的用户与工作区。"""

from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Response
from sqlalchemy.orm import Session

from app.api.deps import get_current_user, get_db
from app.models.user import User
from app.services.artifact_delivery_service import (
    ArtifactDeliveryError, ArtifactDeliveryService, artifact_payload, private_artifact,
)


router = APIRouter(prefix="/artifacts", tags=["artifacts"])


def download_response(data, *, file_name, mime_type):
    return Response(data, media_type=mime_type, headers={
        "Content-Disposition": f"attachment; filename*=UTF-8''{quote(file_name, safe='')}",
        "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff",
    })


@router.get("/{artifact_id}/download")
def download_artifact(artifact_id: str, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    artifact = private_artifact(db, user.id, artifact_id)
    if artifact is None:
        raise HTTPException(404, "产物不存在")
    try:
        payload, mime, data = artifact_payload(artifact)
        return download_response(data, file_name=payload["file_name"], mime_type=mime)
    except (ValueError, KeyError, TypeError, OSError) as exc:
        raise HTTPException(409, "产物无法校验") from exc


@router.post("/{artifact_id}/workspace-save")
def prepare_workspace_save(artifact_id: str, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    try:
        return ArtifactDeliveryService(db).prepare(user.id, artifact_id)
    except ArtifactDeliveryError as exc:
        db.rollback()
        raise HTTPException(409, str(exc)) from exc
