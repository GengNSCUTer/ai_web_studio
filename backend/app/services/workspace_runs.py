"""只合并已授权的运行和待办。单页按来源各取 limit + 1 条，不读取模型输入和工具正文。"""

import base64
from datetime import datetime
import json

from fastapi import HTTPException
from sqlalchemy import String, and_, case, cast, exists, func, literal, or_, select, text
from sqlalchemy.dialects.postgresql import JSON

from app.models.agent_runtime import AgentApproval, AgentRun, FileRevision
from app.models.chat_run import ChatRun
from app.models.conversation import Conversation
from app.models.message import Message
from app.models.personal import ACTIVE, PersonalInbox, PersonalRun, PersonalTask
from app.models.plugin import SandboxJob
from app.models.project import Project
from app.models.project_file import ProjectFile
from app.services.agent_artifact_store import artifact_namespace
from app.services.artifact_delivery_service import SAVE_ACTION
from app.services.langgraph_store import transaction_store
from app.services.personal_tasks import legacy_execution, now, owner_id, utc
from app.services.personal_threads import safe_summary, visible_threads
from app.services.sandbox_service import PREVIEW_TTL


REF_LIMIT = 32
STATUS = {"approval": "waiting_approval", "tool": "waiting_tool", "awaiting_approval": "waiting_approval"}


def _summary(value):
    return safe_summary(value or "")[:160] or None


def _cursor(token, kinds):
    if token is None:
        return None
    try:
        value = base64.b64decode(token, altchars=b"-_", validate=True).decode()
        stamp, kind, key = value.split("|", 2)
        if kind not in kinds or not 1 <= len(key) <= 36 or "\x00" in key:
            raise ValueError
        return utc(datetime.fromisoformat(stamp)), kind, key
    except (OverflowError, ValueError):
        raise HTTPException(422, "分页游标无效") from None


def _project_scope(uid, column, project):
    owned = exists(select(Project.id).where(Project.id == column, Project.user_id == uid))
    if project == "none":
        return column.is_(None)
    if project:
        return and_(column == project, owned)
    return or_(column.is_(None), owned)


def _linked_agent(uid):
    return and_(AgentRun.chat_run_id == ChatRun.id, AgentRun.user_id == uid,
                AgentRun.project_id.is_not_distinct_from(ChatRun.project_id),
                or_(AgentRun.conversation_id.is_(None), AgentRun.conversation_id == ChatRun.conversation_id),
                or_(AgentRun.assistant_message_id.is_(None), AgentRun.assistant_message_id == ChatRun.assistant_message_id))


def _chat_scope(uid):
    return and_(ChatRun.user_id == uid, Conversation.id == ChatRun.conversation_id, Conversation.user_id == uid,
                ChatRun.project_id.is_not_distinct_from(Conversation.project_id))


def agent_scope(uid, project):
    conversation = exists(select(Conversation.id).where(Conversation.id == AgentRun.conversation_id,
        Conversation.user_id == uid, Conversation.project_id.is_not_distinct_from(AgentRun.project_id)))
    message = exists(select(Message.id).where(Message.id == AgentRun.assistant_message_id,
        Message.conversation_id == AgentRun.conversation_id, Message.role == "assistant"))
    return and_(AgentRun.user_id == uid, _project_scope(uid, AgentRun.project_id, project),
                or_(AgentRun.conversation_id.is_(None), conversation),
                or_(AgentRun.assistant_message_id.is_(None), message))


def _personal_scope(uid, project):
    return and_(PersonalRun.user_id == uid, PersonalTask.id == PersonalRun.task_id,
                PersonalTask.user_id == uid, _project_scope(uid, PersonalTask.project_id, project),
                or_(PersonalTask.thread_id.is_(None), PersonalTask.thread_id.in_(visible_threads(uid))))


def _runs(uid, project):
    chat_time = func.coalesce(ChatRun.finished_at, ChatRun.heartbeat_at, ChatRun.created_at)
    yield "chat", select(ChatRun.id, ChatRun.project_id, ChatRun.status, ChatRun.conversation_id,
        ChatRun.execution_mode, ChatRun.source.label("run_source"), ChatRun.schedule_id, ChatRun.scheduled_at,
        ChatRun.event_sequence, ChatRun.error_code.label("reason"), Conversation.title,
        AgentRun.id.label("agent_run_id"), literal("chat").label("runtime_kind"),
        case((AgentRun.updated_at > chat_time, AgentRun.updated_at), else_=chat_time).label("updated_at")
    ).select_from(ChatRun).join(Conversation, _chat_scope(uid)).outerjoin(AgentRun, _linked_agent(uid)).where(
        _project_scope(uid, ChatRun.project_id, project))
    yield "agent", select(AgentRun.id, AgentRun.project_id, AgentRun.status, AgentRun.conversation_id,
        AgentRun.runtime_kind, AgentRun.id.label("agent_run_id"), AgentRun.updated_at,
        case((AgentRun.runtime_kind == "file_edit", "文件修改"),
             (AgentRun.runtime_kind == "document_workflow", "文档任务"), else_="后台工具任务").label("title")
    ).where(agent_scope(uid, project), AgentRun.chat_run_id.is_(None))
    if uid == owner_id():
        # 旧运行没有 updated_at。终态用本轮结果时间，历史运行不随计划编辑重新置顶。
        receipt_time = select(func.max(PersonalInbox.created_at)).where(PersonalInbox.user_id == uid,
            PersonalInbox.run_id == PersonalRun.id, PersonalInbox.task_id == PersonalRun.task_id).scalar_subquery()
        stamp = case((and_(PersonalRun.status.in_(ACTIVE), PersonalTask.updated_at > PersonalRun.created_at),
                      PersonalTask.updated_at), else_=func.coalesce(receipt_time, PersonalRun.created_at))
        yield "personal", select(PersonalRun.id, PersonalTask.project_id, PersonalTask.title, PersonalRun.status,
            PersonalRun.task_id, PersonalTask.thread_id, PersonalTask.report_file_id, literal("personal").label("runtime_kind"),
            func.substr(PersonalRun.error, 1, 240).label("reason"), stamp.label("updated_at")
        ).select_from(PersonalRun).join(PersonalTask, _personal_scope(uid, project))


def _generic_sandbox(postgres):
    # 个人助手的沙箱预览仅能从其原收件箱决定，绝不进入通用沙箱确认入口。
    plan = SandboxJob.plan_json
    if postgres:
        generic = case((func.pg_input_is_valid(plan, "json"), cast(plan, JSON)["personal"].is_(None)), else_=False)
    else:
        generic = case((func.json_valid(plan), func.json_type(plan, "$.personal").is_(None)), else_=False)
    return generic


def _pending(uid, project, postgres):
    stamp = now()
    parent = exists(select(ChatRun.id).join(Conversation, _chat_scope(uid)).where(_linked_agent(uid)))
    yield "agent_approval", select(AgentApproval.id, AgentRun.project_id, AgentApproval.status,
        AgentApproval.created_at.label("updated_at"), AgentApproval.expires_at, AgentApproval.action,
        AgentApproval.target_id, AgentApproval.arguments_hash,
        AgentRun.id.label("agent_run_id"), AgentRun.conversation_id,
        func.coalesce(AgentRun.chat_run_id, AgentRun.id).label("run_id"),
        case((AgentRun.chat_run_id.is_(None), "agent"), else_="chat").label("run_kind"),
        literal("工作区文件审批").label("title")
    ).join(AgentRun, AgentRun.id == AgentApproval.run_id).where(AgentApproval.user_id == uid,
        AgentApproval.status == "pending", AgentApproval.expires_at > stamp, agent_scope(uid, project),
        or_(AgentRun.chat_run_id.is_(None), parent))
    if uid == owner_id() and legacy_execution():
        yield "personal_inbox", select(PersonalInbox.id, PersonalTask.project_id, PersonalInbox.status,
            PersonalInbox.title, PersonalInbox.created_at.label("updated_at"), PersonalInbox.task_id,
            PersonalTask.thread_id, PersonalInbox.kind.label("action"), PersonalInbox.run_id,
            literal("personal").label("run_kind")
        ).select_from(PersonalInbox).join(PersonalRun, PersonalRun.id == PersonalInbox.run_id).join(
            PersonalTask, _personal_scope(uid, project)).where(PersonalInbox.user_id == uid,
            PersonalTask.scheduler == "legacy", PersonalInbox.task_id == PersonalRun.task_id,
            PersonalInbox.status == "pending")
    yield "sandbox_job", select(SandboxJob.id, SandboxJob.status, SandboxJob.project_id,
        SandboxJob.created_at.label("updated_at"), literal("沙箱执行审批").label("title"),
        SandboxJob.script_key.label("action")
    ).where(SandboxJob.user_id == uid, _project_scope(uid, SandboxJob.project_id, project),
        SandboxJob.status == "awaiting_approval", SandboxJob.created_at > stamp - PREVIEW_TTL, _generic_sandbox(postgres))


def _page_rows(db, sources, limit, cursor, postgres):
    # 各来源先做归属过滤和键集分页。排序使用二进制标识，避免数据库排序规则与合并顺序不同。
    sources = dict(sources)
    after = _cursor(cursor, sources)
    rows = []
    for kind, source in sources.items():
        table = source.subquery()
        stamp = table.c.updated_at
        key = table.c.id.collate("C" if postgres else "BINARY")
        query = select(table)
        if after:
            time, previous_kind, previous_id = after
            if not postgres:
                # SQLite 的 CURRENT_TIMESTAMP 只精确到秒，绑定 datetime 则会补六位小数。
                stamp = case((func.length(stamp) == 19, cast(stamp, String) + ".000000"),
                             else_=cast(stamp, String))
                time = time.replace(tzinfo=None).isoformat(" ", timespec="microseconds")
            tie = key < previous_id if kind == previous_kind else kind < previous_kind
            query = query.where(or_(stamp < time, and_(stamp == time, tie)))
        for row in db.execute(query.order_by(stamp.desc(), key.desc()).limit(limit + 1)).mappings():
            item = dict(conversation_id=None, agent_run_id=None, task_id=None, thread_id=None,
                        kind=kind, raw_status=row.status)
            item.update(row)
            item["status"] = STATUS.get(row.status, row.status)
            item["title"] = _summary(row.title) or "未命名任务"
            item["updated_at"] = utc(row.updated_at)
            rows.append(item)
    rows.sort(key=lambda row: (row["updated_at"], row["kind"], row["id"]), reverse=True)
    token = None
    if len(rows) > limit:
        last = rows[limit - 1]
        value = f'{last["updated_at"].isoformat()}|{last["kind"]}|{last["id"]}'
        token = base64.urlsafe_b64encode(value.encode()).decode()
    return rows[:limit], token


def _reference_ids(db, query, parents, field):
    # 每个运行只给出最近的引用，更多记录仍可通过原详情查看。
    refs = query.subquery()
    ranked = select(refs, func.row_number().over(partition_by=refs.c.parent,
        order_by=(refs.c.created_at.desc(), refs.c.id.desc())).label("position")).subquery()
    for parent, key in db.execute(select(ranked.c.parent, ranked.c.id).where(
            ranked.c.position <= REF_LIMIT).order_by(ranked.c.position)):
        parents[parent][field].append(key)


def _artifacts(db, uid, rows, postgres):
    owners = {(row["kind"], row["id"]): row for row in rows if row["kind"] != "personal"}
    owners.update({("agent", row["agent_run_id"]): row for row in rows if row["agent_run_id"]})
    if not owners:
        return
    # 与 AgentArtifactStore 使用相同的名称空间。仅投影已保存成果的键，不在列表取回正文。
    if postgres:
        scopes = [dict(kind=kind, run=run, prefix=".".join(artifact_namespace(uid, row["project_id"] or "global")))
                  for (kind, run), row in owners.items()]
        query = text("""SELECT p.kind, p.run, item.key
            FROM json_to_recordset(CAST(:scopes AS json)) AS p(kind text, run text, prefix text)
            CROSS JOIN LATERAL (
              SELECT key FROM aiws_graph.store s WHERE s.prefix = p.prefix
                AND s.value->>'owner_type'=p.kind AND s.value->>'owner'=p.run
                AND coalesce(s.value->>'state','stored')='stored'
                AND ((p.kind='chat' AND s.value->>'kind'='rendered_file')
                  OR (p.kind='agent' AND s.value->>'kind' IN ('document_export','document_delivery','tool_result')))
              ORDER BY created_at DESC, key DESC LIMIT :n
            ) item""")
        for kind, run, key in db.execute(query, dict(scopes=json.dumps(scopes), n=REF_LIMIT)):
            owners[kind, run]["artifact_ids"].append(key)
            if kind == "chat":
                owners[kind, run]["downloadable_ids"].append(key)
    else:
        with transaction_store(db) as store:
            for (kind, run), row in owners.items():
                namespace = artifact_namespace(uid, row["project_id"] or "global")
                types = ("rendered_file",) if kind == "chat" else ("document_export", "document_delivery", "tool_result")
                matches = [item for category in types for item in store.search(namespace, filter={
                    "owner_type": kind, "owner": run, "kind": category}, limit=REF_LIMIT)
                    if item.namespace == namespace and item.value.get("state", "stored") == "stored"]
                matches.sort(key=lambda item: (item.created_at, item.key), reverse=True)
                keys = [item.key for item in matches[:REF_LIMIT]]
                row["artifact_ids"].extend(keys)
                if kind == "chat":
                    row["downloadable_ids"] = keys


def _personal_revisions(db, uid, personal, postgres):
    reports = [run for run, row in personal.items() if row.pop("report_file_id")]
    if not reports:
        return
    # 旧个人报告没有 source_run_id。数据库只取成功回执中的修订键，按报告目标重新核验。
    calls = func.json_each(PersonalRun.calls).table_valued("key", "value", joins_implicitly=True)

    def field(*path):
        if postgres:
            return func.json_extract_path_text(calls.c.value, *path)
        return case((func.json_valid(calls.c.value), func.json_extract(calls.c.value, "$." + ".".join(path))))

    revisions = select(PersonalRun.id.label("parent"), FileRevision.id, FileRevision.created_at).select_from(
        PersonalRun, calls, FileRevision, ProjectFile, PersonalTask).where(
        PersonalRun.id.in_(reports), _personal_scope(uid, None),
        ProjectFile.user_id == uid, ProjectFile.id == PersonalTask.report_file_id,
        ProjectFile.project_id == PersonalTask.project_id, FileRevision.project_file_id == ProjectFile.id,
        field("group") == "studio_document", field("action") == "update_report", field("result", "status") == "ok",
        field("result", "data", "file_id") == ProjectFile.id, field("result", "data", "revision_id") == FileRevision.id)
    _reference_ids(db, revisions.distinct(), personal, "revision_ids")


def _waiting_refs(db, uid, waiting, postgres):
    # 等待信息只提取业务引用。事件和工具参数留在原详情，引用不能代替当前归属。
    raw = ChatRun.agent_wait_json
    if postgres:
        value = case((func.pg_input_is_valid(raw, "json"), cast(raw, JSON)["refs"]))
        refs = func.json_array_elements(case((func.json_typeof(value) == "array", value))).table_valued(
            "value", joins_implicitly=True)
        kind = func.json_extract_path_text(refs.c.value, "kind")
        key = func.json_extract_path_text(refs.c.value, "id")
    else:
        refs = func.json_each(case((func.json_valid(raw), raw)), "$.refs").table_valued("value", joins_implicitly=True)
        kind = case((func.json_valid(refs.c.value), func.json_extract(refs.c.value, "$.kind")))
        key = case((func.json_valid(refs.c.value), func.json_extract(refs.c.value, "$.id")))
    stamp = now()
    approval = exists(select(AgentApproval.id).join(AgentRun, AgentRun.id == AgentApproval.run_id).where(
        AgentApproval.id == key, AgentApproval.user_id == uid, AgentApproval.status == "pending",
        AgentApproval.expires_at > stamp, AgentRun.user_id == uid, AgentRun.project_id == ChatRun.project_id,
        or_(AgentRun.conversation_id.is_(None), AgentRun.conversation_id == ChatRun.conversation_id),
        or_(AgentRun.chat_run_id.is_(None), AgentRun.chat_run_id == ChatRun.id)))
    sandbox = exists(select(SandboxJob.id).where(SandboxJob.id == key, SandboxJob.user_id == uid,
        SandboxJob.project_id == ChatRun.project_id, SandboxJob.status == "awaiting_approval",
        SandboxJob.created_at > stamp - PREVIEW_TTL, _generic_sandbox(postgres)))
    query = select(ChatRun.id, kind, key).select_from(ChatRun, refs).where(ChatRun.id.in_(waiting),
        ChatRun.user_id == uid, ChatRun.status == "waiting_tool",
        or_(and_(kind == "approval", approval), and_(kind == "sandbox", sandbox))).limit(len(waiting) * REF_LIMIT)
    for run, category, reference in db.execute(query):
        item = waiting[run]
        ids = item["approval_ids" if category == "approval" else "sandbox_job_ids"]
        if reference not in ids:
            ids.append(reference)
        item.update(status="waiting_approval", reason="waiting_approval")


def _run_refs(db, uid, rows, postgres):
    agents = {row["agent_run_id"]: row for row in rows if row["agent_run_id"]}
    personal = {row["id"]: row for row in rows if row["kind"] == "personal"}
    for row in rows:
        row.update(approval_ids=[], inbox_ids=[], sandbox_job_ids=[], artifact_ids=[], downloadable_ids=[], revision_ids=[],
                   event_sequence=row.get("event_sequence"), reason=_summary(row.get("reason")))
        if row["status"] in ("waiting_approval", "waiting_tool", "cancel_requested"):
            row["reason"] = row["reason"] or row["status"]
    waiting = {row["id"]: row for row in rows if row["kind"] == "chat" and row["status"] == "waiting_tool"}
    if agents:
        _reference_ids(db, select(AgentApproval.run_id.label("parent"), AgentApproval.id, AgentApproval.created_at)
            .where(AgentApproval.run_id.in_(agents), AgentApproval.user_id == uid), agents, "approval_ids")
        _reference_ids(db, select(FileRevision.source_run_id.label("parent"), FileRevision.id, FileRevision.created_at)
            .join(ProjectFile, ProjectFile.id == FileRevision.project_file_id)
            .join(AgentRun, AgentRun.id == FileRevision.source_run_id).where(AgentRun.user_id == uid,
                AgentRun.id.in_(agents), ProjectFile.project_id == AgentRun.project_id, ProjectFile.user_id == uid),
            agents, "revision_ids")
    if waiting:
        _waiting_refs(db, uid, waiting, postgres)
    if personal:
        _personal_revisions(db, uid, personal, postgres)
        _reference_ids(db, select(PersonalInbox.run_id.label("parent"), PersonalInbox.id, PersonalInbox.created_at)
            .join(PersonalRun, PersonalRun.id == PersonalInbox.run_id).where(PersonalInbox.run_id.in_(personal),
                PersonalInbox.user_id == uid, PersonalInbox.task_id == PersonalRun.task_id), personal, "inbox_ids")
    _artifacts(db, uid, rows, postgres)


def _pending_targets(db, uid, items, postgres):
    # 旧审批可能失效或同一摘要对应多个文件。仅返回与该审批、运行和项目完全匹配的产物键。
    scopes = []
    for item in items:
        digest = item.pop("arguments_hash", None)
        key = item.get("target_id")
        item["target_id"] = None
        if key and item["action"] == SAVE_ACTION and item["run_kind"] == "chat" and item["project_id"]:
            scopes.append(dict(approval=item["id"], prefix=".".join(artifact_namespace(uid, item["project_id"])),
                               run=item["run_id"], target=key, digest=digest))
    if not scopes:
        return
    if postgres:
        query = text("""SELECT p.approval, s.key
            FROM json_to_recordset(CAST(:scopes AS json)) AS p(approval text, prefix text, run text, target text, digest text)
            JOIN aiws_graph.store s ON s.prefix=p.prefix AND s.key=p.target
            WHERE s.value->>'owner_type'='chat' AND s.value->>'owner'=p.run AND s.value->>'kind'='rendered_file'
              AND s.value->>'digest'=p.digest AND coalesce(s.value->>'state','stored')='stored'""")
        targets = dict(db.execute(query, dict(scopes=json.dumps(scopes))).all())
    else:
        targets = {}
        with transaction_store(db) as store:
            for scope in scopes:
                item = store.get(tuple(scope["prefix"].split(".")), scope["target"])
                if (item and item.value.get("owner_type") == "chat" and item.value.get("owner") == scope["run"]
                        and item.value.get("kind") == "rendered_file" and item.value.get("digest") == scope["digest"]
                        and item.value.get("state", "stored") == "stored"):
                    targets[scope["approval"]] = item.key
    for item in items:
        if item["kind"] == "agent_approval":
            item["target_id"] = targets.get(item["id"])


def _exact(sources, source, run):
    for kind, query in sources:
        if source == "agent" and kind == "chat":
            # 旧链接使用已关联的 AgentRun ID，仍显示其所属主运行。
            yield kind, query.where(AgentRun.id == run)
        elif kind == source:
            yield kind, query.where(query.selected_columns.id == run)


def workspace_page(db, uid, project_id, limit, cursor, pending, source=None, run=None):
    postgres = db.get_bind().dialect.name == "postgresql"
    sources = _pending(uid, project_id, postgres) if pending else _runs(uid, project_id)
    if source:
        sources = _exact(sources, source, run)
    items, token = _page_rows(db, sources, limit, cursor, postgres)
    if pending:
        _pending_targets(db, uid, items, postgres)
        for item in items:
            item.setdefault("run_id", None)
            item.setdefault("run_kind", None)
            item["action"] = _summary(item["action"]) or item["kind"]
            if item["kind"] == "sandbox_job":
                item["expires_at"] = item["updated_at"] + PREVIEW_TTL
            else:
                item["expires_at"] = utc(item["expires_at"]) if item.get("expires_at") else None
    else:
        _run_refs(db, uid, items, postgres)
    return dict(items=items, next_cursor=token)
