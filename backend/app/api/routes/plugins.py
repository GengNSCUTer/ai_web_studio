"""审核插件中心与沙箱授权接口；不提供用户自助发布或执行审核按钮。"""

from base64 import b64decode
from urllib.parse import quote
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Response, UploadFile, File, Form
from fastapi.responses import FileResponse
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.api.deps import get_current_user, get_db
from app.models.plugin import PluginSubmission, SandboxJob
from app.models.user import User
from app.schemas.plugins import GithubSkillImport, PluginManifestCreate, PluginReviewUpdate, PluginInstallConfirm, ProjectPluginUpdate, SandboxConfirm, SandboxCodePreviewCreate, SandboxSessionOperation, SandboxWorkspaceConfirm, SubmissionCreate
from app.services.plugin_market import PluginMarket, PluginMarketError
from app.services.plugin_service import PluginError, PluginService
from app.services.skill_catalog import SkillCatalogError
from app.services.skill_bundle import MAX_BUNDLE_BYTES, SkillBundleError
from app.services.sandbox_policy import SandboxPolicyError
from app.services.sandbox_service import SandboxService, sandbox_availability
from app.services.document_delivery_service import DocumentDeliveryError
from app.services.file_parser_service import DocumentParseError, DocumentParseLimitExceeded
from app.services.workspace_artifact_delivery import read_utf8_file, store_workspace_artifact
from app.core.config import settings

router = APIRouter(prefix="/plugins", tags=["plugins"])


def guarded(db, action):
    try:
        return action()
    except DocumentParseLimitExceeded as exc:
        db.rollback()
        raise HTTPException(413, str(exc)) from exc
    except (PluginError, PluginMarketError, SandboxPolicyError, DocumentDeliveryError, DocumentParseError,
            SkillCatalogError, SkillBundleError) as exc:
        db.rollback()
        raise HTTPException(400, str(exc)) from exc
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(409, "状态被另一请求修改，请刷新后重试。") from exc


@router.get("")
def list_plugins(project_id: str | None = None, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    return guarded(db, lambda: {"plugins": PluginService(db).list(user.id, project_id), "sandbox": sandbox_status(db, user)})


@router.post("/submissions", status_code=201)
def submit_plugin(payload: SubmissionCreate, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    # 来源只登记，不抓取、不安装、不信任客户端声明的审核/签名。
    item = PluginSubmission(user_id=user.id, **payload.model_dump(), status="pending_review")
    db.add(item)
    db.commit()
    return {"id": item.id, "status": item.status, "notice": "来源已登记，需管理员在仓库完成审核后发布；当前不可安装执行。"}


@router.get("/submissions")
def submissions(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    return [{"id": x.id, "name": x.name, "kind": x.kind, "source_url": x.source_url, "status": x.status}
            for x in db.scalars(select(PluginSubmission).where(PluginSubmission.user_id == user.id).limit(100))]


@router.get("/market/submissions")
def market_submissions(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    return guarded(db, lambda: PluginMarket(db).submissions(user.id))


@router.post("/market/submissions", status_code=201)
def market_submit(payload: PluginManifestCreate, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    return guarded(db, lambda: PluginMarket(db).submit(user.id, payload))


@router.post("/market/skills/import", status_code=201)
def import_skill(bundle: UploadFile = File(...), version: str = Form(...), visibility: str = Form(...),
                 db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    data = bundle.file.read(MAX_BUNDLE_BYTES + 1)
    return guarded(db, lambda: PluginMarket(db).submit_bundle(user.id, bundle.filename, data,
                                                               version=version, visibility=visibility))


@router.post("/market/skills/github", status_code=201)
async def import_github_skill(payload: GithubSkillImport, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    from app.core.database import SessionLocal
    from app.services.skill_github import fetch_github_skill

    user_id = user.id
    db.rollback()
    try:
        data, source = await fetch_github_skill(payload.repository, payload.directory, payload.ref)
    except SkillBundleError as exc:
        raise HTTPException(400, str(exc)) from exc
    def submit():
        with SessionLocal() as session:
            return guarded(session, lambda: PluginMarket(session).submit_bundle(user_id, "SKILL.zip", data, version=payload.version,
                visibility=payload.visibility, source=source))

    return await run_in_threadpool(submit)


@router.get("/market/submissions/{release_id}/resource")
def read_review_resource(release_id: str, path: str, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    value = guarded(db, lambda: PluginMarket(db).review_resource(user.id, release_id, path))
    if isinstance(value, str):
        return {"content": value}
    return Response(b64decode(value["base64"], validate=True), media_type="application/octet-stream",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(path.rsplit('/', 1)[-1])}",
                 "X-Content-Type-Options": "nosniff"})


@router.post("/market/submissions/{release_id}/review")
def market_review(release_id: str, payload: PluginReviewUpdate, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    return guarded(db, lambda: PluginMarket(db).review(user.id, release_id, payload))


@router.get("/sandbox/status")
def sandbox_status(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    return {key: value for key, value in sandbox_availability(db).items() if key != "policy"}


@router.post('/sandbox/{job_id}/cancel')
def cancel_sandbox(job_id: str, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    return guarded(db, lambda: SandboxService(db).cancel(user.id, job_id))


@router.post('/sandbox/python/preview', status_code=201)
def sandbox_python_preview(payload: SandboxCodePreviewCreate, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    return guarded(db, lambda: SandboxService(db).submit_execution(user.id, payload.execution_request()))


@router.post("/sandbox/{job_id}/confirm")
def sandbox_confirm(job_id: str, payload: SandboxConfirm, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    return guarded(db, lambda: SandboxService(db).confirm(user.id, job_id))


@router.get("/sandbox/jobs")
def sandbox_jobs(project_id: str, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    service = SandboxService(db)
    return guarded(db, lambda: _jobs(service, user.id, project_id))


@router.get("/sandbox/metrics")
def sandbox_metrics(project_id: str, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    return guarded(db, lambda: SandboxService(db).metrics(user.id, project_id))


@router.get("/sandbox/sessions/{session_id}/changes")
def sandbox_changes(session_id: str, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    workspace = SandboxService(db).workspace
    return guarded(db, lambda: workspace.preview(workspace.lock(user.id, session_id, revoked=True)))


@router.post("/sandbox/sessions/{session_id}/commit")
def sandbox_workspace_commit(session_id: str, payload: SandboxWorkspaceConfirm,
                             db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    workspace = SandboxService(db).workspace
    return guarded(db, lambda: workspace.commit(workspace.lock(user.id, session_id, revoked=True), payload.version))


@router.delete("/sandbox/sessions/{session_id}")
def sandbox_revoke(session_id: str, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    workspace = SandboxService(db).workspace
    return guarded(db, lambda: workspace.revoke(workspace.lock(user.id, session_id, historical=True, revoked=True)))


@router.post("/sandbox/sessions/files")
def sandbox_workspace_edit(payload: SandboxSessionOperation, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    workspace = SandboxService(db).workspace

    def edit():
        result = workspace.apply_operation(workspace.lock(user.id, payload.session_id), payload)
        db.commit()
        return result

    return guarded(db, edit)


def _jobs(service, user_id, project_id):
    service.plugins.check_project(user_id, project_id)
    return [service.public(row) for row in service.db.scalars(select(SandboxJob).where(
        SandboxJob.user_id == user_id, SandboxJob.project_id == project_id).order_by(SandboxJob.created_at.desc()).limit(30))]


@router.get("/sandbox/jobs/{job_id}")
def sandbox_job(job_id: str, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    service = SandboxService(db)
    return guarded(db, lambda: service.public(service.get(user.id, job_id)))


@router.get("/sandbox/jobs/{job_id}/artifacts/{artifact_index}")
def download_sandbox_artifact(job_id: str, artifact_index: int, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    service = SandboxService(db)
    name, mime, data = guarded(db, lambda: service.artifact(service.get(user.id, job_id), artifact_index))
    headers = {"X-Content-Type-Options": "nosniff"}
    if isinstance(data, Path):
        return FileResponse(data, media_type=mime, filename=name, headers=headers)
    return Response(data, media_type=mime, headers={**headers, "Content-Disposition": f"attachment; filename*=UTF-8''{quote(name)}"})


@router.post("/sandbox/jobs/{job_id}/artifacts/{artifact_index}/save", status_code=201)
def save_artifact(job_id: str, artifact_index: int, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    def save():
        service = SandboxService(db)
        row = service.get(user.id, job_id, lock=True)
        service._project_policy(user.id, row.project_id)
        name, mime, data = service.artifact(row, artifact_index)
        exported = store_workspace_artifact(db, upload_dir=settings.upload_dir, user_id=user.id,
            project_id=row.project_id, delivery_id=f"sandbox:{row.id}:{artifact_index}", file_name=name,
            mime_type=mime, text=(read_utf8_file(data) if isinstance(data, Path) else data.decode("utf-8"))
            if mime.startswith("text/") else None, data=data)
        db.commit()
        return {"file_id": exported.id, "file_name": exported.file_name}
    return guarded(db, save)


@router.get("/{plugin_key}/preflight")
def preflight(plugin_key: str, project_id: str | None = None, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    return guarded(db, lambda: PluginService(db).preflight(user.id, plugin_key, project_id))


@router.post("/{plugin_key}/install")
def install(plugin_key: str, payload: PluginInstallConfirm, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    return guarded(db, lambda: _confirmed_install(PluginService(db), user.id, plugin_key, payload.expected_revision))


@router.post("/{plugin_key}/upgrade")
def upgrade(plugin_key: str, payload: PluginInstallConfirm, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    service = PluginService(db)
    def change():
        if not service.installation(user.id, plugin_key):
            raise PluginError("插件尚未安装。")
        return _confirmed_install(service, user.id, plugin_key, payload.expected_revision)
    return guarded(db, change)


@router.post("/{plugin_key}/rollback")
def rollback(plugin_key: str, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    return guarded(db, lambda: _change(PluginService(db), "rollback", user.id, plugin_key))


@router.delete("/{plugin_key}")
def uninstall(plugin_key: str, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    return guarded(db, lambda: _change(PluginService(db), "uninstall", user.id, plugin_key))


@router.put("/{plugin_key}/project")
def enable(plugin_key: str, payload: ProjectPluginUpdate, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    service = PluginService(db)
    def update():
        installation, _ = service.installed_release(user.id, plugin_key)
        if installation.release_id != payload.expected_release_id:
            raise PluginError("插件安装版本已变化，请刷新并重新查看权限。")
        return _change(service, "enable", user.id, plugin_key, payload.project_id, payload.enabled)
    return guarded(db, update)


def _confirmed_install(service, user_id, plugin_key, revision):
    service.install(user_id, plugin_key, revision)
    return {"ok": True}


def _change(service, action, *args):
    getattr(service, action)(*args)
    return {"ok": True}
