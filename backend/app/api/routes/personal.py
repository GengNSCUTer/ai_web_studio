"""个人助手的用户入口和独立认证的本机工具回调。"""

import asyncio
import hmac
import os
from datetime import timedelta
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from sqlalchemy import func, select

from app.api.personal_access import DB, Owner
from app.models.personal import (PersonalGrant, PersonalHandoff, PersonalInbox, PersonalRun, PersonalTask,
                                 PersonalWorkerState, PersonalEvent, PersonalThreadLink)
from app.schemas.personal import Grant, Message, Task, ToolCall
from app.services import personal_threads
from app.services.personal_bridge import PREFIX, SCRIPT, decide, dispatch
from app.services.personal_tasks import legacy_execution, legacy_history, require_legacy_execution
from app.services.personal_tasks import change, create, now, owned, owner_id, utc, validate, occurrence, changed, lock_owner

router = APIRouter(tags=["personal"])


def public(obj):
    return {col.name: getattr(obj, col.name) for col in obj.__table__.columns
            if col.name not in ("user_id", "key", "call_id", "delivery_id", "grant_id", "recipient")}


def save(db, obj):
    changed(db, obj.user_id)
    db.flush()
    data = public(obj)
    db.commit()
    return data


@router.get("/assistant/status")
def status(db: DB, uid: Owner):
    from app.services.personal_gateway import gateway_configured, feishu_configured
    from app.services.branch_service import enabled
    legacy = legacy_execution()
    state = db.get(PersonalWorkerState, uid) if legacy else None
    last = db.scalar(select(func.max(PersonalEvent.id)).where(PersonalEvent.user_id == uid))
    return dict(enabled=True, legacy_execution=legacy, parallel_analysis=enabled(uid),
                gateway_configured=gateway_configured(), feishu_configured=feishu_configured(),
                last_event_id=last or 0, worker_online=bool(state and utc(state.heartbeat) > now() - timedelta(seconds=45)))


@router.post("/assistant/messages")
def post_message(payload: Message, db: DB, uid: Owner):
    require_legacy_execution()
    lock_owner(db, uid)
    project = payload.project_id
    if payload.thread_id:
        first = db.scalar(select(PersonalTask).filter_by(user_id=uid, thread_id=payload.thread_id))
        if first:
            if not db.scalar(personal_threads.visible_threads(uid, payload.thread_id)):
                raise HTTPException(404, "旧对话不存在")
            if project and project != first.project_id:
                raise HTTPException(409, "不能跨项目续聊")
            project = first.project_id
        if db.get(PersonalThreadLink, (uid, payload.thread_id)):
            raise HTTPException(409, "旧对话已转为只读，请前往续聊会话")
    task = create(db, uid, Task(title=payload.content[:80], goal=payload.content, project_id=project, file_ids=payload.file_ids,
                  idempotency_key=payload.idempotency_key), thread=payload.thread_id or str(uuid4()), source="chat")
    _task(db, uid, task.id, lock=False)
    rid = db.scalar(select(PersonalRun.id).filter_by(task_id=task.id, user_id=uid))
    result = dict(task_id=task.id, thread_id=task.thread_id, run_id=rid)
    changed(db, uid)
    db.commit()
    return result


@router.get("/assistant/messages")
def history(db: DB, uid: Owner, thread_id: str | None = None):
    query = select(PersonalTask.id, PersonalTask.thread_id, PersonalTask.goal, PersonalTask.project_id,
        PersonalTask.file_ids, PersonalTask.created_at, PersonalTask.updated_at, PersonalRun.id.label("run_id"),
        PersonalRun.status, PersonalRun.summary, PersonalRun.error).join(PersonalRun).where(
        PersonalTask.user_id == uid, PersonalRun.user_id == uid,
        PersonalTask.thread_id.in_(personal_threads.visible_threads(uid, thread_id)))
    result = []
    for task in db.execute(query.order_by(PersonalTask.created_at)):
        common = dict(thread_id=task.thread_id, run_id=task.run_id, project_id=task.project_id, file_ids=task.file_ids, run_status=task.status)
        result.append(dict(**common, id=task.id, role="user", content=task.goal, created_at=task.created_at))
        if task.summary or task.error:
            result.append(dict(**common, id=task.run_id, role="assistant", content=task.error or task.summary,
                               created_at=task.updated_at))
    return result


@router.get("/assistant/threads")
def list_threads(db: DB, uid: Owner, project_id: str | None = None,
                 cursor: str | None = Query(None, max_length=512), limit: int = Query(20, ge=1, le=100)):
    return personal_threads.threads(db, uid, project_id, cursor, limit)


@router.get("/assistant/thread-messages")
@router.get("/assistant/threads/{thread_id}/messages")
def thread_messages(thread_id: str, db: DB, uid: Owner,
                    cursor: str | None = Query(None, max_length=512), limit: int = Query(20, ge=1, le=100)):
    return personal_threads.messages(db, uid, thread_id, cursor, limit)


@router.post("/assistant/thread-continue")
@router.post("/assistant/threads/{thread_id}/continue")
def continue_thread(thread_id: str, db: DB, uid: Owner):
    return personal_threads.continue_thread(db, uid, thread_id)


@router.get("/assistant/events")
def events(uid: Owner, db: DB, after: int = 0, before: int | None = None):
    # 有限页面只发送刷新标识，连接关闭后客户端按最后标识重新鉴权。
    query = select(PersonalEvent.id).where(PersonalEvent.user_id == uid, PersonalEvent.id > after)
    if before is not None:
        query = query.where(PersonalEvent.id < before)
    ids = db.scalars(query.order_by(PersonalEvent.id).limit(100)).all()
    db.rollback()
    page = ["retry: 3000\n\n", *(f"id: {key}\ndata: {{}}\n\n" for key in ids)]
    return StreamingResponse(iter(page), media_type="text/event-stream",
                             headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})


def _visible_task(uid, *, history=False):
    scope = legacy_history(uid) if history else PersonalTask.scheduler == "legacy"
    return (PersonalTask.user_id == uid) & scope & personal_threads.owned_project(uid) & (
        PersonalTask.thread_id.is_(None) | PersonalTask.thread_id.in_(personal_threads.visible_threads(uid)))


def _task(db, uid, key, *, lock=True, history=False):
    query = select(PersonalTask).where(PersonalTask.id == key, _visible_task(uid, history=history))
    task = db.scalar(query.with_for_update() if lock else query)
    if task is None:
        raise HTTPException(404, "任务不存在")
    return task


@router.post("/personal-tasks")
def new_task(payload: Task, db: DB, uid: Owner):
    require_legacy_execution()
    task = create(db, uid, payload)
    return save(db, _task(db, uid, task.id, lock=False))


@router.get("/personal-tasks")
def tasks(db: DB, uid: Owner):
    query = select(PersonalTask).filter_by(user_id=uid, thread_id=None, scheduler="legacy").where(personal_threads.owned_project(uid))
    return [public(t) for t in db.scalars(query.order_by(PersonalTask.created_at.desc()))]


def receipt(call):
    result = call["result"]
    keys = ("revision_id", "file_id", "job_id", "download_url", "content_hash", "unchanged")
    raw = result["data"]
    data = {k: raw[k] for k in keys if k in raw}
    if call["action"] in ("read_file", "fetch") and result["status"] == "ok":
        truncated = raw.get("truncated")
        data["truncated"] = truncated if isinstance(truncated, bool) else None
        if truncated is True or raw.get("coverage") == "excerpt":
            data["coverage"] = "excerpt"
        elif raw.get("coverage") == "complete" and truncated is False:
            data["coverage"] = "complete"
        else:
            data["coverage"] = "unknown"
        if data["coverage"] != "complete":
            data.pop("unchanged", None)  # 旧回执可能只比较过节选。
        if isinstance(raw.get("visible_changed"), bool):
            data["visible_changed"] = raw["visible_changed"]
        if call["action"] == "fetch" and raw.get("url"):
            data["url"] = raw["url"].split("?", 1)[0].split("#", 1)[0]
    return dict(group=call["group"], action=call["action"], status=result["status"],
                **{k: data[k] for k in ("revision_id", "job_id", "unchanged") if k in data}, data=data)


@router.get("/personal-tasks/{task_id}")
def detail(task_id: str, db: DB, uid: Owner):
    task = _task(db, uid, task_id, lock=False, history=True)
    runs = db.scalars(select(PersonalRun).filter_by(user_id=uid, task_id=task.id)
                      .order_by(PersonalRun.created_at.desc()).limit(100))
    data = public(task)
    if task.scheduler == "workspace":
        data["progress"] = db.scalar(select(PersonalHandoff.original_progress).filter_by(task_id=task.id, user_id=uid))
    return dict(**data, handoff=task.scheduler == "workspace", runs=[dict(id=r.id, status=r.status, summary=r.summary, error=r.error,
                scheduled_at=r.scheduled_at, created_at=r.created_at, usage=r.usage,
                receipts=[receipt(c) for c in r.calls.values()]) for r in runs])


@router.post("/personal-tasks/{task_id}/confirm")
def confirm(task_id: str, payload: Task, db: DB, uid: Owner):
    require_legacy_execution()
    task = _task(db, uid, task_id)
    if task.status != "draft":
        raise HTTPException(409, "任务不是草稿")
    validate(db, uid, payload)
    for key, value in payload.model_dump(exclude={"idempotency_key"}).items():
        setattr(task, key, value)
    task.status = "active"
    task.updated_at = now()
    task.next_run_at = occurrence(task, task.updated_at, 1)
    return save(db, task)


@router.post("/personal-tasks/{task_id}/{action}")
def control(task_id: str, action: str, db: DB, uid: Owner):
    require_legacy_execution()
    task = _task(db, uid, task_id)
    abort = change(db, task, action)
    result = save(db, task)
    if abort:
        from app.services.personal_gateway import abort_agent
        try:
            asyncio.run(asyncio.wait_for(abort_agent(session_key=PREFIX + abort), timeout=5))
        except Exception:
            # 本地租约已作废，即使网关离线也拒绝后续工具回调和完成回执。
            result["abort_unconfirmed"] = True
    return result


@router.get("/permission-grants")
def grants(db: DB, uid: Owner):
    query = select(PersonalGrant).join(PersonalTask).where(PersonalGrant.user_id == uid,
        PersonalGrant.action != "report.replace", _visible_task(uid, history=True))
    return [public(g) for g in db.scalars(query.order_by(PersonalGrant.created_at.desc()))]


@router.post("/permission-grants")
def grant(payload: Grant, db: DB, uid: Owner):
    require_legacy_execution()
    task = _task(db, uid, payload.task_id)
    valid = {"report.write": payload.resource_id == task.report_file_id,
             "feishu.notify": task.notify_feishu and payload.resource_id == "self",
             "sandbox.script": bool(task.project_id and SCRIPT.fullmatch(payload.resource_id))}
    if not valid[payload.action] or payload.expires_at <= now() or task.status == "cancelled":
        raise HTTPException(422, "授权范围或有效期无效")
    item = PersonalGrant(**payload.model_dump(), user_id=uid, created_at=now())
    if task.status == "draft":
        raise HTTPException(409, "请先确认任务")
    if payload.action == "sandbox.script":
        from app.services.sandbox_service import SandboxService
        from app.services.tools.sandbox_keys import SANDBOX_EXECUTE

        skill, version = payload.resource_id.split("@", 1)
        release, path = version.split(":", 1)
        sandbox = SandboxService(db)
        try:
            sandbox.check_execution_policy(uid, task.project_id, SANDBOX_EXECUTE, "script")
            current, *_ = sandbox._script(uid, task.project_id, skill, path)
        except ValueError:
            raise HTTPException(422, "工作区未启用该脚本或脚本不可用") from None
        if current != release:
            raise HTTPException(422, "脚本版本不匹配")
    if payload.action == "feishu.notify":
        item.recipient = os.getenv("AIWS_FEISHU_OPEN_ID", "").strip()
        if not item.recipient:
            raise HTTPException(422, "未配置飞书接收人")
    db.add(item)
    return save(db, item)


@router.post("/permission-grants/{key}/revoke")
def revoke(key: str, db: DB, uid: Owner):
    item = owned(db, PersonalGrant, uid, key)
    if item.action == "report.replace":
        raise HTTPException(404, "授权不存在")
    _task(db, uid, item.task_id, lock=False, history=True)
    item.revoked_at = item.revoked_at or now()
    return save(db, item)


def _inbox(uid, project_id):
    query = select(PersonalInbox, PersonalTask.project_id, PersonalTask.thread_id).select_from(PersonalInbox).join(
        PersonalTask, PersonalTask.id == PersonalInbox.task_id).join(
        PersonalRun, PersonalRun.id == PersonalInbox.run_id).where(
        _visible_task(uid, history=True), PersonalRun.user_id == uid, PersonalInbox.user_id == uid,
        PersonalRun.task_id == PersonalTask.id)
    if project_id:
        query = query.where(PersonalTask.project_id == (None if project_id == "none" else project_id))
    return query


@router.get("/inbox")
def inbox(db: DB, uid: Owner, project_id: str | None = None):
    query = _inbox(uid, project_id).order_by(PersonalInbox.created_at.desc())
    return [dict(**public(item), project_id=pid, thread_id=tid) for item, pid, tid in db.execute(query)]


@router.get("/inbox/{key}")
def inbox_item(key: str, db: DB, uid: Owner, project_id: str | None = None):
    row = db.execute(_inbox(uid, project_id).where(PersonalInbox.id == key)).one_or_none()
    if not row:
        raise HTTPException(404, "收件箱记录不存在")
    return dict(**public(row[0]), project_id=row.project_id, thread_id=row.thread_id)


@router.post("/inbox/{key}/{action}")
def decision(key: str, action: str, db: DB, uid: Owner):
    if action != "revoke":
        require_legacy_execution()
    if not db.scalar(_inbox(uid, None).with_only_columns(PersonalInbox.id).where(PersonalInbox.id == key)):
        raise HTTPException(404, "收件箱记录不存在")
    return save(db, decide(db, uid, key, action))


@router.post("/internal/assistant/tools/{group}", include_in_schema=False)
def tools(group: str, payload: ToolCall, request: Request, db: DB):
    require_legacy_execution()
    token = os.getenv("AIWS_STUDIO_BRIDGE_TOKEN", "").strip()
    gateway = os.getenv("AIWS_OPENCLAW_TOKEN", "").strip()
    if (not owner_id() or not token or not gateway or token == gateway
            or not request.client or request.client.host not in ("127.0.0.1", "::1")
            or any(k in request.headers for k in ("origin", "forwarded", "x-forwarded-for", "cookie"))
            or not hmac.compare_digest(request.headers.get("authorization", "").encode(), ("Bearer " + token).encode())):
        raise HTTPException(403)
    result = dispatch(db, owner_id(), group, payload)
    changed(db, owner_id())
    db.commit()
    return result
