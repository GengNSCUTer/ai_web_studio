"""任务日历、授权和收件箱共用的事务操作。"""

import os
from datetime import UTC, datetime

from fastapi import HTTPException
from sqlalchemy import select

from app.models.personal import ACTIVE, PersonalGrant, PersonalInbox, PersonalRun, PersonalTask
from app.models.user import User
from app.services.schedule_calendar import occurrence


def legacy_execution() -> bool:
    """旧执行链只在未设置或显式开启时可用，绑定本人仍可使用工作区。"""
    return os.getenv("AIWS_LEGACY_EXECUTION", "1") == "1"


def require_legacy_execution():
    if not legacy_execution():
        raise HTTPException(404, "旧执行服务已停用")


def owner_id():
    return os.getenv("AIWS_PERSONAL_USER_ID", "").strip()


def now():
    return datetime.now(UTC)


def utc(value):
    return value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)


def lock_owner(db, uid):
    # 同一账号的创建请求串行检查幂等键，避免并发重试重复建任务。
    if not db.scalar(select(User.id).where(User.id == uid).with_for_update()):
        raise HTTPException(404, "账号不存在")


def legacy_history(uid):
    """已移交计划只开放原有回执，不给新建的工作区计划增加旧入口。"""
    from app.models.personal import PersonalHandoff
    transferred = select(PersonalHandoff.task_id).where(PersonalHandoff.user_id == uid,
        PersonalHandoff.task_id == PersonalTask.id, PersonalHandoff.returned_at.is_(None)).exists()
    return (PersonalTask.scheduler == "legacy") | ((PersonalTask.scheduler == "workspace") & transferred)


def owned(db, model, uid, key, *, lock=True):
    query = select(model).where(model.user_id == uid, model.id == key)
    if model is PersonalTask:
        query = query.where(PersonalTask.scheduler == "legacy")
    obj = db.scalar(query.with_for_update() if lock else query)
    if not obj:
        raise HTTPException(404, "记录不存在")
    return obj


def validate(db, uid, payload):
    from app.services.personal_tools import validate_resources

    try:
        validate_resources(db, user_id=uid, project_id=payload.project_id, file_ids=payload.file_ids,
                           urls=payload.urls, report_file_id=payload.report_file_id)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None


def create(db, uid, payload, *, thread=None, source="task"):
    require_legacy_execution()
    lock_owner(db, uid)
    key = source + ":" + payload.idempotency_key
    old = db.scalar(select(PersonalTask).filter_by(user_id=uid, key=key))
    if old:
        if old.scheduler != "legacy":
            raise HTTPException(409, "计划已交接到工作区")
        return old
    validate(db, uid, payload)
    stamp = now()
    task = PersonalTask(**payload.model_dump(exclude={"idempotency_key"}), key=key,
                        user_id=uid, thread_id=thread, created_at=stamp, updated_at=stamp)
    task.next_run_at = occurrence(task, stamp, 1)
    if source in ("feishu", "agent"):
        task.status = "draft"
        task.next_run_at = None
    db.add(task)
    db.flush()
    if thread:
        enqueue(db, task)
    return task


def active(db, task):
    return db.scalar(select(PersonalRun).where(PersonalRun.task_id == task.id,
                     PersonalRun.status.in_(ACTIVE)).with_for_update())


def enqueue(db, task, scheduled=None):
    require_legacy_execution()
    if task.scheduler != "legacy" or task.status != "active" or active(db, task):
        raise HTTPException(409, "任务不可运行或已有执行中的任务")
    task.progress = "已排队"
    task.updated_at = now()
    run = PersonalRun(task_id=task.id, user_id=task.user_id, created_at=now(), scheduled_at=scheduled)
    db.add(run)
    db.flush()
    return run


def schedule_due(db, uid, stamp):
    if not legacy_execution():
        return
    tasks = db.scalars(select(PersonalTask).where(PersonalTask.user_id == uid,
        PersonalTask.scheduler == "legacy", PersonalTask.status == "active", PersonalTask.next_run_at <= stamp)
        .order_by(PersonalTask.next_run_at).limit(100).with_for_update(skip_locked=True))
    for task in tasks:
        if active(db, task):
            continue
        enqueue(db, task, occurrence(task, stamp, -1))
        changed(db, uid)
        task.next_run_at = None if task.schedule == "once" else occurrence(task, stamp, 1)


def consume(db, task, action, resource):
    if not resource:
        return False
    grant = db.scalar(select(PersonalGrant).filter_by(user_id=task.user_id, task_id=task.id,
        action=action, resource_id=resource, revoked_at=None).where(
        PersonalGrant.expires_at > now(), PersonalGrant.used < PersonalGrant.max_uses)
        .order_by(PersonalGrant.expires_at).limit(1).with_for_update())
    if grant and action == "feishu.notify" and grant.recipient != os.getenv("AIWS_FEISHU_OPEN_ID", "").strip():
        return None
    if grant:
        grant.used += 1
    return grant


def inbox(db, run, kind, title, body, status="pending", call_id=None):
    item = PersonalInbox(user_id=run.user_id, task_id=run.task_id, run_id=run.id,
                         kind=kind, title=title, body=body, status=status,
                         created_at=now(), call_id=call_id)
    db.add(item)
    return item


def finish(db, task, run, *, summary="", error=""):
    run.status = "failed" if error else "succeeded"
    run.summary, run.error = summary, error
    run.lease = run.lease_until = None
    task.progress = error or "已完成"
    task.updated_at = now()
    item = inbox(db, run, "error" if error else "result", task.title, error or summary, "ready")
    if task.notify_feishu:
        item.recipient = os.getenv("AIWS_FEISHU_OPEN_ID", "").strip()
        grant = consume(db, task, "feishu.notify", "self")
        if grant and item.recipient and grant.recipient == item.recipient:
            item.grant_id = grant.id
            item.deliver_at = now()
            item.status = "queued"
        elif not item.recipient:
            item.status = "unconfigured"
        else:
            inbox(db, run, "approval", "发送到本人飞书 · " + task.title, item.body,
                  call_id="notify")


def cancel_preview(db, run):
    from app.models.plugin import SandboxJob

    record = run.calls.get(run.pending, {})
    preview = record.get("preview")
    if not preview:
        return
    row = db.scalar(select(SandboxJob).filter_by(id=preview["job_id"], user_id=run.user_id,
                    status="awaiting_approval").with_for_update())
    if row:
        from app.services.sandbox_service import SandboxService
        SandboxService.personal_preview(row, run.id, run.pending)
        row.status = "cancelled"
        row.error = "审批已拒绝、取消或失效。"


def change(db, task, action):
    require_legacy_execution()
    if task.scheduler != "legacy" or task.thread_id or task.status == "cancelled":
        raise HTTPException(409, "任务已结束或不可操作")
    if task.status == "draft" and action != "cancel":
        raise HTTPException(409, "请先确认草稿")
    task.updated_at = now()
    if action == "run":
        enqueue(db, task)
    elif action == "pause":
        task.status = "paused"
    elif action == "resume":
        if task.status != "paused":
            raise HTTPException(409, "任务未暂停")
        task.status = "active"
    elif action == "cancel":
        task.status = "cancelled"
        task.next_run_at = None
        run = active(db, task)
        if run:
            cancel_preview(db, run)
            run.status = "cancelled"
            run.lease = run.lease_until = None
            task.progress = "已取消"
        for item in db.scalars(select(PersonalInbox).filter_by(task_id=task.id)
                               .where(PersonalInbox.status.in_(("pending", "queued"))).with_for_update()):
            item.status = "cancelled"
            item.deliver_at = None
        for grant in db.scalars(select(PersonalGrant).filter_by(task_id=task.id, revoked_at=None).with_for_update()):
            grant.revoked_at = now()
        return run.id if run else None
    else:
        raise HTTPException(404)


def changed(db, uid):
    from app.models.personal import PersonalEvent
    db.add(PersonalEvent(user_id=uid, created_at=now()))
