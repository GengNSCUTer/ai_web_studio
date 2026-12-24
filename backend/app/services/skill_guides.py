"""从旧收件箱读取本人批准的说明。保留单一撤回状态，不复制操作权限。"""

import hashlib

from sqlalchemy import select

from app.models.personal import PersonalInbox, PersonalRun, PersonalTask
from app.services.personal_tasks import legacy_history, owner_id
from app.services.personal_threads import owned_project, safe_summary, visible_threads


def approved_guides(db, user_id, project_id, *, key=None, titles_only=False):
    if not user_id or user_id != owner_id():
        return []
    inbox, task, run = PersonalInbox, PersonalTask, PersonalRun
    query = (select(inbox.id, inbox.run_id, inbox.title, inbox.body)
        .join(task, task.id == inbox.task_id).join(run, run.id == inbox.run_id)
        .where(inbox.user_id == user_id, task.user_id == user_id, run.user_id == user_id,
               run.task_id == task.id, task.project_id == project_id, legacy_history(user_id),
               owned_project(user_id), task.thread_id.is_(None) | task.thread_id.in_(visible_threads(user_id)),
               inbox.kind == "skill", inbox.status == "approved"))
    if key is not None:
        query = query.where(inbox.id == key.removeprefix("guide."))
    if titles_only:
        return [(f"guide.{row.id}", safe_summary(row.title)) for row in db.execute(
            query.with_only_columns(inbox.id, inbox.title).order_by(inbox.created_at.desc(), inbox.id.desc()).limit(101))]
    records = []
    for item in db.execute(query.order_by(inbox.created_at.desc(), inbox.id.desc()).limit(100)):
        digest = hashlib.sha256(f"{item.id}|{item.run_id}|{project_id}|{item.title}|{item.body}".encode()).hexdigest()
        records.append(dict(skill_key=f"guide.{item.id}", display_name=safe_summary(item.title)[:160],
            version=digest[:12], description="本人批准的历史说明，仅提供方法参考，不授予工具权限。",
            instructions=[safe_summary(item.body)[:8000]], output_contract=[], source_kind="personal_guide",
            source_publisher="本人", source_inbox_id=item.id, source_run_id=item.run_id, signature_status="user_approved",
            security_review_status="personal_only", risk_declaration="instructions_only", durable_eligible=False,
            requires_project=project_id is not None, requires_tool_execution=False, required_tool_keys=[],
            optional_tool_keys=[], is_installed=True, is_enabled=True, is_ready=True, installed_version=digest[:12],
            installed_manifest_digest=digest, manifest_digest=digest))
    return records
