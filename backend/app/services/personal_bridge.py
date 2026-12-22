"""网关回调只解析受信会话，所有权限和参数由服务端判定。"""

import json
import os
import re

from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import select

from app.models.personal import PersonalInbox, PersonalRun, PersonalTask
from app.schemas.personal import Task
from app.services.personal_tasks import change, consume, create, inbox, now, owned, utc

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
        query = select(PersonalTask).filter_by(user_id=uid, thread_id=None)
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
        target = owned(db, PersonalTask, uid, args["task_id"])
        if task and target.project_id != task.project_id:
            return reply("denied", "项目不匹配")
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
    from app.services.personal_tools import execute_tool

    action, args = record["action"], record["arguments"]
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


def sources_ready(task, run, args):
    files, urls = {}, set()
    for entry in run.calls.values():
        if entry["result"]["status"] != "ok" or entry["result"]["data"].get("truncated"):
            continue
        if (entry["group"], entry["action"]) == ("studio_project", "read_file"):
            files[entry["arguments"]["file_id"]] = entry["result"]["data"].get("revision_id")
        if (entry["group"], entry["action"]) == ("studio_web", "fetch"):
            urls.add(entry["arguments"]["url"])
    return (task.report_file_id in files and files[task.report_file_id] == args.get("expected_revision_id")
            and set(task.file_ids) <= files.keys() and set(task.urls) <= urls)


def compare_source(db, task, run, group, action, args, result):
    if result["status"] != "ok" or (group, action) not in (
            ("studio_project", "read_file"), ("studio_web", "fetch")):
        return
    previous = db.scalar(select(PersonalRun).filter_by(task_id=task.id, user_id=task.user_id,
        status="succeeded").where(PersonalRun.created_at < run.created_at)
        .order_by(PersonalRun.created_at.desc()).limit(1))
    if previous:
        for entry in reversed(list(previous.calls.values())):
            if (entry["group"] == group and entry["action"] == action and entry["arguments"] == args
                    and entry["result"]["status"] == "ok"):
                result["data"]["unchanged"] = (result["data"].get("content")
                                                == entry["result"]["data"].get("content"))
                break


def dispatch(db, uid, group, call):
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
    if name == "report.write" and not sources_ready(task, run, args):
        return reply("denied", "请先成功读取全部指定来源与当前报告版本")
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
            body = json.dumps({"resource": resource, "arguments": args}, ensure_ascii=False, indent=2)
            inbox(db, run, "approval", name + " · " + task.title, body, call_id=cid)
            task.progress = "等待本人审批"
            return remember(run, cid, record, reply("waiting", "等待本人审批，请结束本轮"))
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
    task = owned(db, PersonalTask, uid, task_id)
    item = owned(db, PersonalInbox, uid, key)
    if item.kind == "skill" and item.status == "approved" and action == "revoke":
        item.status = "revoked"
        return item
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
            remember(run, run.pending, run.calls[run.pending], reply("denied", "本人拒绝了该请求"))
    else:
        raise HTTPException(409, "运行已结束")
    return item
