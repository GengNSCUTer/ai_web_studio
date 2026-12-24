"""已交付的历史文档及产物下载。"""

import base64
import json
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.deps import get_current_user, get_db
from app.api.routes.artifacts import download_response
from app.models.agent_runtime import AgentRun
from app.models.user import User
from app.services.workspace_runs import agent_scope
from app.services.document_task_service import DocumentTaskService, DocumentTaskError, KIND
from app.services.agent_artifact_store import AgentArtifactStore, ArtifactStoreError

router = APIRouter(prefix="/document-tasks", tags=["document-tasks"])


def guarded(action):
    try:
        return action()
    except DocumentTaskError as exc:
        raise HTTPException(404, str(exc)) from exc


@router.get("")
def list_tasks(db: Session = Depends(get_db), user: User = Depends(get_current_user),
               project_id: Annotated[str | None, Query(min_length=1, max_length=36, pattern=r"^[^\x00]+$")] = None):
    service = DocumentTaskService(db)
    ids = list(db.scalars(select(AgentRun.id).where(AgentRun.project_id.is_not(None),
        agent_scope(user.id, project_id), AgentRun.runtime_kind == KIND)
        .order_by(AgentRun.created_at.desc(), AgentRun.id.desc()).limit(50)))
    return guarded(lambda: [service.snapshot(user.id, run_id) for run_id in ids])


@router.get("/{run_id}")
def get_task(run_id: str, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    return guarded(lambda: DocumentTaskService(db).snapshot(user.id, run_id))


def artifact_for_user(db, user_id, run_id, artifact_id):
    run = DocumentTaskService(db).get(user_id, run_id)
    item = AgentArtifactStore(db).get(user_id, artifact_id, project_id=run.project_id)
    if not item or item.run_id != run.id:
        raise DocumentTaskError("产物不存在或无权访问。")
    try:
        AgentArtifactStore.verify_content(item)
    except ArtifactStoreError as exc:
        raise DocumentTaskError(str(exc)) from exc
    return item, json.loads(item.content_json)


@router.get("/{run_id}/artifacts/{artifact_id}")
def read_artifact(run_id: str, artifact_id: str, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    def read():
        item, payload = artifact_for_user(db, user.id, run_id, artifact_id)
        return {"id": item.id, "type": item.artifact_type, "content": {k: v for k, v in payload.items() if k != "data_base64"}}
    return guarded(read)


@router.get("/{run_id}/artifacts/{artifact_id}/download")
def download_artifact(run_id: str, artifact_id: str, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    def download():
        item, payload = artifact_for_user(db, user.id, run_id, artifact_id)
        if item.artifact_type != "document_export":
            raise DocumentTaskError("该阶段不是可下载文档。")
        data = base64.b64decode(payload["data_base64"], validate=True)
        return download_response(data, mime_type=payload["mime_type"], file_name=payload["file_name"])
    return guarded(download)
