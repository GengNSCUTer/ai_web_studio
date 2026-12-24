"""网关回调只解析受信会话，所有权限和参数由服务端判定。"""

import json
import os
import re

from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import select

from app.models.personal import PersonalInbox, PersonalRun, PersonalTask
from app.schemas.personal import Task
from app.services.personal_tasks import require_legacy_execution, cancel_preview, change, consume, create, inbox, now, owned, utc, validate

PREFIX = "agent:studio:aiws:"
SCRIPT = re.compile(r"[\w.-]+@[\w.-]+:[\w./-]+")
WRITES = {
    ("studio_document", "update_report"): "report.write",
    ("studio_sandbox", "run_script"): "sandbox.script",
    ("studio_sandbox", "run_code"): "sandbox.code",
}


def reply(status="ok", message="", /, **data):
    return {"status": status, "message": message, "data": data}


def task_action(db, uid, call, task=None):
    args = call.arguments
    if task is None:
        sender = os.getenv("AIWS_FEISHU_OPEN_ID", "").strip()
        if not (sender and sender == call.open_id and call.message_id
                and call.session_key == "agent:studio:feishu:direct:" + sender.lower()):
            raise HTTPException(403)
    if call.action == "progress" and task:
        task.progress = str(args.get("summary", ""))[:2000]
        task.updated_at = now()
        return reply()
    if call.action == "list":
        query = select(PersonalTask).filter_by(user_id=uid, thread_id=None, scheduler="legacy")
        if task:
            query = query.filter_by(project_id=task.project_id)
        return reply(tasks=[dict(id=t.id, title=t.title, status=t.status)
                            for t in db.scalars(query.order_by(PersonalTask.created_at.desc()).limit(100))])
    if call.action == "create":
        project = args.get("project_id")
        if task and project != task.project_id:
            return reply("denied", "项目不匹配")
        key = (call.session_key[len(PREFIX):] + ":" + call.call_id) if task else call.message_id
        try:
            payload = Task.model_validate({**args, "idempotency_key": key})
        except ValidationError:
            return reply("denied", "任务参数无效")
        target = create(db, uid, payload, source="agent" if task else "feishu")
        return reply("ok", "", task_id=target.id, status=target.status)
    if call.action == "pause" and isinstance(args.get("task_id"), str):
        if task is not None and args["task_id"] != task.id:
            return reply("denied", "运行中的助手只能暂停当前任务")
        target = owned(db, PersonalTask, uid, args["task_id"])
        change(db, target, "pause")
        return reply("ok", "", task_id=target.id, status=target.status)
    return reply("denied", "未开放此操作")


def permission(task, name, args):
    if name == "report.write":
        return task.report_file_id
    if name == "sandbox.script":
        fields = [args.get(key) for key in ("skill_key", "release", "script_path")]
        if all(isinstance(v, str) for v in fields):
            value = "{}@{}:{}".format(*fields)
            if SCRIPT.fullmatch(value) and not any("@" in v or ":" in v for v in fields):
                return value
    return None


def invoke(db, task, run, cid, record, *, poll=False):
    require_legacy_execution()
    from app.services.personal_tools import execute_tool

    action, args = record["action"], record["arguments"]
    if (record["group"], action) == ("studio_document", "update_report") and not sources_ready(task, run, args, db=db):
        return reply("denied", "来源覆盖不完整或版本已变化，请重新完整读取指定来源和当前报告")
    if poll:
        action, args = "status", {"job_id": record["result"]["data"]["job_id"]}
    try:
        with db.begin_nested():
            return execute_tool(db, task=task, run=run, group=record["group"],
                                action=action, arguments=args, call_id=cid)
    except Exception:
        return reply("error", "工具结果未确认，请核对执行记录后再操作")


def remember(run, cid, record, result):
    run.calls = {**run.calls, cid: {**record, "result": result}}
    if result["status"] == "waiting":
        run.pending = cid
        run.status = "tool" if result["data"].get("job_id") else "approval"
        run.lease_until = None
    return result


def source_coverage(run):
    """每个来源最后一次读取的完整性，失败或不完整的重读使本轮旧结果失效。"""
    files, urls = {}, {}
    for entry in run.calls.values():
        data = entry["result"]["data"]
        complete = (entry["result"]["status"] == "ok" and data.get("coverage") == "complete"
                    and data.get("truncated") is False)
        if (entry["group"], entry["action"]) == ("studio_project", "read_file"):
            fid = entry["arguments"].get("file_id")
            if isinstance(fid, str):
                files[fid] = data if complete and data.get("file_id") == fid else None
        if (entry["group"], entry["action"]) == ("studio_web", "fetch"):
            url = entry["arguments"].get("url")
            if isinstance(url, str):
                urls[url] = complete and data.get("url") == url
    return files, urls


def sources_ready(task, run, args, *, db):
    from app.models.project_file import ProjectFile
    from app.services.personal_tools import matches_original
    from app.services.workspace_file_provenance import ensure_current_revision

    files, urls = source_coverage(run)
    ids = set(task.file_ids) | {task.report_file_id}
    if not all(urls.get(url) for url in task.urls) or not all(files.get(fid) for fid in ids):
        return False
    if files[task.report_file_id].get("revision_id") != args.get("expected_revision_id"):
        return False
    # 等待批准期间，任一来源的当前版本或原件都可能变化。按固定顺序锁定后复核。
    query = select(ProjectFile).filter_by(user_id=task.user_id, project_id=task.project_id).where(
        ProjectFile.id.in_(ids)).order_by(ProjectFile.id).with_for_update().execution_options(populate_existing=True)
    rows = list(db.scalars(query))
    return len(rows) == len(ids) and all(
        files[file.id].get("content") == (file.parsed_text or "")
        and files[file.id].get("revision_id") == ensure_current_revision(db=db, project_file=file).id
        and matches_original(db, task, file, file.parsed_text or "") for file in rows)


def compare_source(db, task, run, group, action, args, result):
    if result["status"] != "ok" or (group, action) not in (
            ("studio_project", "read_file"), ("studio_web", "fetch")):
        return
    data = result["data"]
    complete = data.get("coverage") == "complete" and data.get("truncated") is False
    history = select(PersonalRun.calls).filter_by(task_id=task.id, user_id=task.user_id,
        status="succeeded").where(PersonalRun.created_at < run.created_at).order_by(
        PersonalRun.created_at.desc()).limit(10).execution_options(yield_per=2)
    # 可见部分对照最近一次读取，全文对照最近一次完整读取，二者基线可能不同。
    for calls in db.scalars(history):
        for entry in reversed(list(calls.values())):
            if (entry["group"] == group and entry["action"] == action and entry["arguments"] == args
                    and entry["result"]["status"] == "ok"):
                old = entry["result"]["data"]
                changed = data.get("content") != old.get("content")
                data.setdefault("visible_changed", changed)
                if not complete:
                    return
                if old.get("coverage") == "complete" and old.get("truncated") is False:
                    data["unchanged"] = not changed
                    return


def request_approval(db, task, run, cid, record):
    name = WRITES[record["group"], record["action"]]
    args = record["arguments"]
    body = {"resource": permission(task, name, args), "arguments": args}
    if record["group"] == "studio_sandbox":
        from app.services.personal_tools import sandbox
        try:
            with db.begin_nested():
                validate(db, task.user_id, task)
                preview = sandbox(db, task, run, record["action"], args, call_id=cid, preview_only=True)
        except (ValueError, OSError, HTTPException):
            return remember(run, cid, record, reply("denied", "无法生成沙箱预览，请核对输入、发行版和运行配置后重新申请"))
        body["preview"] = preview
        record = {**record, "preview": preview}
    inbox(db, run, "approval", name + " · " + task.title,
          json.dumps(body, ensure_ascii=False, indent=2), call_id=cid)
    task.progress = "等待本人审批"
    return remember(run, cid, record, reply("waiting", "等待本人审批，请结束本轮"))


def approve_sandbox(db, task, run, item):
    from app.services.sandbox_service import SandboxService

    if task.status != "active":
        raise HTTPException(409, "请先恢复任务再批准执行")
    cid = item.call_id
    record = run.calls[cid]
    preview = record.get("preview")
    try:
        with db.begin_nested():
            if (not preview or preview.get("project_id") != task.project_id
                    or json.loads(item.body).get("preview") != preview):
                raise ValueError("缺少原始预览")
            validate(db, task.user_id, task)
            if any(f["id"] not in task.file_ids for f in preview["files"]):
                raise ValueError("输入授权范围变化")
            SandboxService(db).confirm(task.user_id, preview["job_id"], flush_only=True,
                                       personal_approval=(run.id, cid, preview))
    except (ValueError, OSError, HTTPException):
        cancel_preview(db, run)
        item.status = "expired"
        task.progress = "沙箱预览失效，请核对后重新申请"
        request_approval(db, task, run, cid, record)
        return
    task.progress = "等待工具完成"
    remember(run, cid, record, reply("waiting", job_id=preview["job_id"]))


def dispatch(db, uid, group, call):
    require_legacy_execution()
    if not call.session_key.startswith(PREFIX):
        if group != "studio_task":
            raise HTTPException(403)
        return task_action(db, uid, call)
    rid = call.session_key[len(PREFIX):]
    task_id = db.scalar(select(PersonalRun.task_id).filter_by(id=rid, user_id=uid))
    task = owned(db, PersonalTask, uid, task_id)
    run = owned(db, PersonalRun, uid, rid)
    if (run.status != "running" or not run.lease_until or utc(run.lease_until) <= now()
            or task.status != "active"):
        raise HTTPException(409, "会话不在执行中")
    cid, action, args = call.call_id, call.action, call.arguments
    record = dict(group=group, action=action, arguments=args)
    if cid in run.calls:
        previous = run.calls[cid]
        if any(previous[k] != v for k, v in record.items()):
            return reply("denied", "调用标识冲突")
        return previous["result"]
    if len(run.calls) >= 128 or len(json.dumps(args, ensure_ascii=False)) > 100000:
        return reply("denied", "已达到调用限制")
    name = WRITES.get((group, action))
    if name == "report.write" and not sources_ready(task, run, args, db=db):
        return reply("denied", "来源覆盖不完整或版本已变化，请重新完整读取指定来源和当前报告")
    if name:
        # 恢复会话可能生成不同的调用标识，文件只写一次，沙箱按动作参数去重。
        for old in run.calls.values():
            if old["group"] == group and old["action"] == action:
                if old["arguments"] == args:
                    return old["result"]
                if name == "report.write":
                    return reply("denied", "本次执行已有报告写入请求")
        resource = permission(task, name, args)
        if not resource and name != "sandbox.code":
            return reply("denied", "资源不在范围内")
        if not consume(db, task, name, resource):
            return request_approval(db, task, run, cid, record)
    if group == "studio_task":
        result = task_action(db, uid, call, task)
    elif (group, action) == ("studio_memory", "suggest_skill"):
        title, body = args.get("title"), args.get("instructions")
        if not (isinstance(title, str) and isinstance(body, str)
                and 0 < len(title) <= 200 and 0 < len(body) <= 8000):
            return reply("denied", "技能参数无效")
        inbox(db, run, "skill", title, body, call_id=cid)
        result = reply("ok", "已送交本人审核")
    else:
        result = invoke(db, task, run, cid, record)
        compare_source(db, task, run, group, action, args, result)
    if result["status"] == "waiting":
        task.progress = "等待工具完成"
    return remember(run, cid, record, result)


def decide(db, uid, key, action):
    task_id = db.scalar(select(PersonalInbox.task_id).filter_by(id=key, user_id=uid))
    if action == "revoke":
        from app.services.personal_tasks import legacy_history
        from app.services.personal_threads import owned_project, visible_threads
        task = db.scalar(select(PersonalTask).where(PersonalTask.id == task_id, PersonalTask.user_id == uid,
            legacy_history(uid), owned_project(uid), PersonalTask.thread_id.is_(None) |
            PersonalTask.thread_id.in_(visible_threads(uid))).with_for_update())
        if not task:
            raise HTTPException(404, "记录不存在")
    else:
        task = owned(db, PersonalTask, uid, task_id)
    item = owned(db, PersonalInbox, uid, key)
    if item.kind == "skill" and item.status == "approved" and action == "revoke":
        item.status = "revoked"
        return item
    require_legacy_execution()
    if item.status != "pending" or action not in ("approve", "reject"):
        raise HTTPException(409, "审批已处理或无效")
    item.status = "approved" if action == "approve" else "rejected"
    if item.kind == "skill":
        return item
    run = owned(db, PersonalRun, uid, item.run_id)
    if item.call_id == "notify" and run.status in ("succeeded", "failed"):
        if action == "approve":
            result = db.scalar(select(PersonalInbox).filter_by(run_id=run.id, status="ready")
                               .where(PersonalInbox.kind.in_(("result", "error"))).with_for_update())
            if not result or result.recipient != os.getenv("AIWS_FEISHU_OPEN_ID", "").strip():
                raise HTTPException(409, "接收人已变化")
            result.deliver_at = now()
            result.status = "queued"
    elif run.status == "approval" and run.pending == item.call_id:
        run.status = "queued"
        run.attempts = 0
        task.progress = "已处理审批，等待继续"
        if action == "reject":
            cancel_preview(db, run)
            remember(run, run.pending, run.calls[run.pending], reply("denied", "本人拒绝了该请求"))
        elif run.calls[run.pending]["group"] == "studio_sandbox":
            approve_sandbox(db, task, run, item)
    else:
        raise HTTPException(409, "运行已结束")
    return item
