"""私有文件产物下载，权限来自业务存储中的用户与工作区。"""

from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Response, Query
from pydantic import BaseModel, ConfigDict, Field

from app.schemas.agent_runtime import FileEditProposalResponse
from app.services.agent_runtime_service import AgentRuntimeError
from app.services.agent_artifact_store import AgentArtifactStore
from app.services.artifact_projection import authorized_body, read_page
from app.services.artifact_receipts import deliveries, message_ids
from app.services.artifact_edit import prepare_replace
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


@router.get("/message-ids")
def artifact_messages(conversation_id: str, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    return message_ids(db, user.id, conversation_id)


@router.get("/deliveries")
def artifact_deliveries(run_id: str | None = None, assistant_message_id: str | None = None,
                        db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    if bool(run_id) == bool(assistant_message_id):
        raise HTTPException(422, "请选择一条消息或任务。")
    return deliveries(db, user.id, run_id=run_id, assistant_message_id=assistant_message_id)


@router.get("/{artifact_id}/read")
def read_artifact(artifact_id: str, response: Response, offset: int = Query(0, ge=0),
                  max_chars: int = Query(6000, ge=1, le=12000), db: Session = Depends(get_db),
                  user: User = Depends(get_current_user)):
    response.headers["Cache-Control"] = "private, no-store"
    store = AgentArtifactStore(db)
    artifact = store.get(user.id, artifact_id)
    body = None
    if artifact and artifact.artifact_type == "chat_large_read":
        body = authorized_body(db, store.owner(artifact), artifact)
    elif artifact and artifact.artifact_type == "rendered_file":
        artifact = private_artifact(db, user.id, artifact_id)
        if artifact:
            try:
                payload, _, data = artifact_payload(artifact)
                body = data.decode() if payload["format"] in {"text", "markdown"} else payload["text"]
            except (ValueError, KeyError, TypeError, OSError) as exc:
                raise HTTPException(409, "附件无法校验。") from exc
    if not isinstance(body, str):
        raise HTTPException(404, "产物不可用。")
    try:
        content, page = read_page(body, offset, max_chars)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    return {"artifact_id": artifact.id, "run_id": artifact.chat_run_id, "artifact_type": artifact.artifact_type,
            "content": content, **page}


class Target(BaseModel):
    model_config = ConfigDict(extra="forbid")
    target_file_id: str = Field(min_length=1, max_length=36)


class Replacement(Target):
    expected_revision_id: str = Field(min_length=1, max_length=36)


def _prepare(db, user, artifact_id, target):
    try:
        return prepare_replace(db, user.id, artifact_id, target.target_file_id,
                               target.expected_revision_id if isinstance(target, Replacement) else None)
    except (ArtifactDeliveryError, AgentRuntimeError) as exc:
        db.rollback()
        raise HTTPException(409, str(exc)) from exc


@router.post("/{artifact_id}/workspace-target")
def workspace_target(artifact_id: str, target: Target, db: Session = Depends(get_db),
                     user: User = Depends(get_current_user)):
    return _prepare(db, user, artifact_id, target)


@router.post("/{artifact_id}/workspace-replace", response_model=FileEditProposalResponse)
def workspace_replace(artifact_id: str, target: Replacement, db: Session = Depends(get_db),
                      user: User = Depends(get_current_user)):
    return FileEditProposalResponse(**_prepare(db, user, artifact_id, target).__dict__)
