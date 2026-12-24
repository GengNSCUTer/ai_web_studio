"""工作区公开研究开关与单计划限定授权。"""

from datetime import timedelta

from fastapi import HTTPException
from sqlalchemy import select

from app.models.personal import PersonalGrant
from app.models.project import Project
from app.models.tool_config import WorkspaceAgentPolicy
from app.services.artifact_edit import may_replace
from app.services.personal_tasks import now, utc
from app.services.schedule_service import check_scope, get
from app.services.tools.catalog import ToolCatalog
from app.services.tools.file_edit_intent import needs_confirmation
from app.services.tools.schemas import tool_execution_snapshot


def policy(db, uid, project_id, payload=None):
    query = select(Project.id).where(Project.id == project_id, Project.user_id == uid)
    if not db.scalar(query.with_for_update() if payload else query):
        raise HTTPException(404, '工作区不存在')
    value = db.get(WorkspaceAgentPolicy, project_id, populate_existing=True)
    if payload:
        if not value:
            value = WorkspaceAgentPolicy(project_id=project_id)
            db.add(value)
        value.public_research_enabled = payload.public_research_enabled
        db.commit()
    return dict(project_id=project_id, public_research_enabled=bool(value and value.public_research_enabled))


def describe(grant):
    return dict(id=grant.id, task_id=grant.task_id, action=grant.action, resource_id=grant.resource_id,
                recipient=grant.recipient, used=grant.used, max_uses=grant.max_uses,
                expires_at=utc(grant.expires_at), revoked_at=utc(grant.revoked_at) if grant.revoked_at else None)


def _query(task):
    return select(PersonalGrant).where(PersonalGrant.user_id == task.user_id, PersonalGrant.task_id == task.id,
        PersonalGrant.project_id == task.project_id, PersonalGrant.action == 'report.replace',
        PersonalGrant.recipient == 'self', PersonalGrant.resource_id == task.report_file_id)


def _snapshot(task, db):
    definition = ToolCatalog(db=db, user_id=task.user_id, project_id=task.project_id).get('workspace.files.apply_edit')
    return tool_execution_snapshot(definition) if definition.enabled_by_default else None


def grants(db, uid, key, *, payload=None, revoke=None):
    task = get(db, uid, key, lock=bool(payload or revoke))
    query = _query(task).order_by(PersonalGrant.created_at.desc())
    if not payload and not revoke:
        return [describe(grant) for grant in db.scalars(query)]
    if revoke:
        grant = db.scalar(query.where(PersonalGrant.id == revoke).with_for_update())
        if not grant:
            raise HTTPException(404, '授权不存在')
        grant.revoked_at = grant.revoked_at or now()
    else:
        check_scope(db, task)
        stamp = now()
        if (task.delivery != 'report' or task.status != 'active' or payload.resource_id != task.report_file_id
                or not stamp < payload.expires_at <= stamp + timedelta(days=365)
                or not may_replace(db, task.project_id) or not (snapshot := _snapshot(task, db))):
            raise HTTPException(409, '只能授权已确认计划的指定原件，有效期最长一年。')
        if needs_confirmation(task.goal):
            raise HTTPException(409, '计划要求确认，不能预授权自动写回。')
        if db.scalar(query.where(PersonalGrant.revoked_at.is_(None), PersonalGrant.expires_at > stamp,
                                 PersonalGrant.used < PersonalGrant.max_uses)):
            raise HTTPException(409, '已存在生效的同一授权，请先撤销。')
        grant = PersonalGrant(user_id=uid, task_id=key, project_id=task.project_id, created_at=stamp,
                              tool_snapshot=snapshot, **payload.model_dump())
        db.add(grant)
    db.commit()
    return describe(grant)


def consume_grant(db, task, run):
    if needs_confirmation(task.goal):
        return None
    query = _query(task).where(PersonalGrant.revoked_at.is_(None), PersonalGrant.expires_at > now(),
        PersonalGrant.created_at <= run.created_at, PersonalGrant.used < PersonalGrant.max_uses).with_for_update()
    grant = db.scalar(query.execution_options(populate_existing=True))
    if grant and grant.tool_snapshot and grant.tool_snapshot == _snapshot(task, db):
        grant.used += 1
        return grant.id
    return None
