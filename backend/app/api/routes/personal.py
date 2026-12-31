"""本人历史、续聊、授权及已审核说明的撤回。"""

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import StreamingResponse
from sqlalchemy import func, select

from app.api.personal_access import DB, Owner
from app.models.personal import PersonalEvent, PersonalGrant, PersonalHandoff, PersonalInbox, PersonalRun, PersonalTask
from app.services import personal_threads
from app.services.personal_tasks import changed, legacy_history, now, owned
from app.services.tools.public_research import public_url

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
    from app.services.branch_service import enabled
    from app.services.team_budget import available
    last = db.scalar(select(func.max(PersonalEvent.id)).where(PersonalEvent.user_id == uid))
    return dict(enabled=True, legacy_execution=False, parallel_analysis=enabled(uid), team_mode=available(uid), last_event_id=last or 0)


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


def _visible_task(uid):
    return (PersonalTask.user_id == uid) & legacy_history(uid) & personal_threads.owned_project(uid) & (
        PersonalTask.thread_id.is_(None) | PersonalTask.thread_id.in_(personal_threads.visible_threads(uid)))


def _task(db, uid, key):
    task = db.scalar(select(PersonalTask).where(PersonalTask.id == key, _visible_task(uid)))
    if task is None:
        raise HTTPException(404, "任务不存在")
    return task


@router.get("/personal-tasks")
def tasks(db: DB, uid: Owner):
    query = select(PersonalTask).filter_by(user_id=uid, thread_id=None, scheduler="legacy").where(personal_threads.owned_project(uid))
    return [public(t) for t in db.scalars(query.order_by(PersonalTask.created_at.desc()))]


def receipt(call):
    result = call.get("result") if isinstance(call, dict) else None
    if (not isinstance(result, dict) or not isinstance(result.get("status"), str)
            or not all(isinstance(call.get(key), str) for key in ("group", "action"))):
        return dict(group="unknown", action="unknown", status="unavailable", data={})
    raw = result["data"] if isinstance(result.get("data"), dict) else {}
    keys = ("revision_id", "file_id", "job_id", "content_hash")
    data = {k: raw[k] for k in keys if isinstance(raw.get(k), str)}
    if isinstance(raw.get("unchanged"), bool):
        data["unchanged"] = raw["unchanged"]
    if isinstance(raw.get("download_url"), str) and raw["download_url"].startswith("/api/"):
        data["download_url"] = raw["download_url"].split("?", 1)[0].split("#", 1)[0]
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
        if call["action"] == "fetch" and isinstance(raw.get("url"), str):
            url = raw["url"].split("?", 1)[0].split("#", 1)[0]
            if public_url(url):
                data["url"] = url
    return dict(group=call["group"], action=call["action"], status=result["status"],
                **{k: data[k] for k in ("revision_id", "job_id", "unchanged") if k in data}, data=data)


@router.get("/personal-tasks/{task_id}")
def detail(task_id: str, db: DB, uid: Owner):
    task = _task(db, uid, task_id)
    runs = db.scalars(select(PersonalRun).filter_by(user_id=uid, task_id=task.id)
                      .order_by(PersonalRun.created_at.desc()).limit(100))
    data = public(task)
    if task.scheduler == "workspace":
        data["progress"] = db.scalar(select(PersonalHandoff.original_progress).filter_by(task_id=task.id, user_id=uid))
    return dict(**data, handoff=task.scheduler == "workspace", runs=[dict(id=r.id, status=r.status, summary=r.summary, error=r.error,
                scheduled_at=r.scheduled_at, created_at=r.created_at, usage=r.usage,
                receipts=[receipt(c) for c in r.calls.values()] if isinstance(r.calls, dict) else []) for r in runs])


@router.get("/permission-grants")
def grants(db: DB, uid: Owner):
    query = select(PersonalGrant).join(PersonalTask).where(PersonalGrant.user_id == uid,
        PersonalGrant.action != "report.replace", _visible_task(uid))
    return [public(g) for g in db.scalars(query.order_by(PersonalGrant.created_at.desc()))]


@router.post("/permission-grants/{key}/revoke")
def revoke(key: str, db: DB, uid: Owner):
    item = owned(db, PersonalGrant, uid, key)
    if item.action == "report.replace":
        raise HTTPException(404, "授权不存在")
    _task(db, uid, item.task_id)
    item.revoked_at = item.revoked_at or now()
    return save(db, item)


def _inbox(uid, project_id):
    query = select(PersonalInbox, PersonalTask.project_id, PersonalTask.thread_id).select_from(PersonalInbox).join(
        PersonalTask, PersonalTask.id == PersonalInbox.task_id).join(
        PersonalRun, PersonalRun.id == PersonalInbox.run_id).where(
        _visible_task(uid), PersonalRun.user_id == uid, PersonalInbox.user_id == uid,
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


@router.post("/inbox/{key}/revoke")
def revoke_guide(key: str, db: DB, uid: Owner):
    row = db.execute(_inbox(uid, None).where(PersonalInbox.id == key).with_for_update(of=PersonalInbox)).one_or_none()
    if not row:
        raise HTTPException(404, "收件箱记录不存在")
    item = row[0]
    if item.kind != "skill" or item.status != "approved":
        raise HTTPException(409, "只能撤回已审核的说明")
    item.status = "revoked"
    return save(db, item)
