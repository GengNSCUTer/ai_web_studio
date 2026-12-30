"""工作区文件任务续办。只保留定位，不跨会话搬运工具回执或授权。"""

from dataclasses import dataclass
import json
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import or_, select

from app.models.agent_runtime import FileRevision
from app.models.chat_run import ChatRun
from app.models.conversation import Conversation
from app.models.project import Project
from app.models.project_file import ProjectFile
from app.models.user_setting import UserSetting
from app.repositories.conversation_repo import ConversationRepository
from app.repositories.message_repo import MessageRepository
from app.repositories.project_repo import ProjectRepository
from app.schemas.conversation import ConversationCreate
from app.schemas.message import ChatStreamRequest
from app.services.chat_run_service import ChatRunService, TERMINAL, _plain_chat
from app.services.conversation_service import ConversationService
from app.services.evidence_validation import usable_evidence
from app.services.resource_quota_service import quota_lock
from app.services.tools.action_guard import artifact_requested, contains_secret
from app.services.tools.agent_goals import FILE_LOOKUP_TOOLS
from app.services.tools.catalog import ToolCatalog
from app.services.tools.file_edit_intent import edit_requested
from app.services.tools.file_intent import parse_file_intent
from app.services.tools.providers.workspace_files import WorkspaceFileToolProvider
from app.services.tools.run_policy import resolve_tool_run_policy
from app.services.tools.schemas import PlannedToolCall, ToolPlan
from app.services.tools.task_spec import build_task_spec, missing_file_targets
from app.services.workspace_file_provenance import content_hash


READ = "workspace.files.read"


def _spec(run):
    if not run.project_id or run.source != "chat" or run.schedule_id or run.branch_requests is not None:
        return None
    request = json.loads(run.request_json)
    options = request["payload"]
    if (request["kind"] != "new" or not _plain_chat(options, mode="auto")
            or any(options.get(key) for key in ("attachments", "system_prompt", "parallel_analysis"))):
        return None
    query = options["content"]
    spec = build_task_spec(query=query, auto=True)
    if (not spec or spec.required_tools != (READ,) or spec.evidence_mode != "required_tools"
            or not 1 <= len(spec.required_files) <= resolve_tool_run_policy("auto").max_total_tool_calls or edit_requested(query)
            or artifact_requested(query) or contains_secret(query)
            or any(term in query.lower() for term in ("审批", "写回", "删除", "上传到", "发送", "另存", "导出", "http://", "https://"))):
        return None
    return spec


def remember_reads(run, progress, state, stage, skill):
    """只在真实观察节点保存已完整读取的文件版本。遇到其他动作后整轮退出候选。"""
    if skill or not run.project_id or progress.get("handoff_excluded"):
        return
    if any(call.tool_key not in FILE_LOOKUP_TOOLS for call in state["plan"].calls):
        if not _spec(run):
            return
        progress.pop("handoff_reads", None)
        progress["handoff_excluded"] = True
        return
    if stage != "observed" or not (spec := _spec(run)):
        return
    targets = spec.required_files
    reads = {}
    for source in state["sources"]:
        meta = source.metadata
        if (source.provider == "workspace" and source.source_type == "workspace_file_read"
                and meta.get("tool_key") == READ and meta.get("coverage_complete") is True
                and not meta.get("agent_evidence_stale") and usable_evidence(source, complete=True)
                and meta.get("revision_id") and meta.get("file_id")
                and (f'file_id:{meta["file_id"]}' in targets or f'file_name:{meta.get("file_name")}' in targets)):
            reads[meta["file_id"]] = meta["revision_id"]
    if reads and len(reads) <= len(targets):
        progress["handoff_reads"] = reads
        progress["handoff_complete"] = not missing_file_targets(spec, state["sources"])
    else:
        progress.pop("handoff_reads", None)


@dataclass(frozen=True)
class Handoff:
    source_id: str
    project_id: str
    goal: str
    documents: dict[str, str]
    reads: dict[str, str]

    def preview(self):
        return {"project_id": self.project_id, "goal": self.goal,
                "files": [{"id": key, "name": self.documents[key]} for key in self.reads],
                "pending_files": [{"id": key, "name": name} for key, name in self.documents.items()
                                  if key not in self.reads]}

    def reference(self):
        return {"source_id": self.source_id, "documents": list(self.documents), "reads": self.reads}

    def plan(self, registry, policy, round_index):
        size = policy.max_calls_per_plan
        start = (round_index - 1) * size
        batch = list(self.reads.items())[start:start + size]
        if not batch:
            return None
        definition = registry.get(READ)
        calls = [PlannedToolCall(f"handoff_{index}", READ, definition.provider, definition.category,
            definition.display_name, 1, "按原任务已读版本复核文件", can_parallel=False,
            arguments={"file_id": key, "expected_revision_id": revision,
                       "max_lines": WorkspaceFileToolProvider.MAX_READ_LINES})
            for index, (key, revision) in enumerate(batch, start + 1)]
        return ToolPlan(str(uuid4()), "handoff", False, True, calls, need_more_rounds=True, agent_action="call")


def available(run):
    if run.status not in TERMINAL or not run.tool_progress_json:
        return False
    progress = json.loads(run.tool_progress_json)
    return bool(progress.get("handoff_reads") and not progress.get("operations") and not run.agent_wait_json
                and not progress.get("handoff_excluded")
                and (run.status != "succeeded" or not progress.get("handoff_complete")))


def resolve(db, uid, run_id):
    run = ChatRunService(db).owned(run_id, uid)
    conflict = HTTPException(409, "此任务没有可续办的只读文件进度，或原任务、文件版本及权限已变化。")
    if not available(run) or not (spec := _spec(run)):
        raise conflict
    progress = json.loads(run.tool_progress_json or "{}")
    reads = progress.get("handoff_reads")
    conversation = db.get(Conversation, run.conversation_id, populate_existing=True)
    project = db.get(Project, run.project_id, populate_existing=True)
    if not project or project.user_id != uid or not conversation or conversation.project_id != run.project_id:
        raise HTTPException(404, "工作区任务不存在")
    messages = MessageRepository(db).list_by_ids_and_conversation(run.conversation_id,
        [run.user_message_id, run.assistant_message_id])
    goal = spec.goal
    if (len(messages) != 2 or messages[0].role != "user" or messages[0].id != run.user_message_id
            or messages[0].content != goal or messages[0].attachments or json.loads(messages[0].mcp_resources_json or "[]")
            or messages[1].role != "assistant" or messages[1].generation_id != run.generation_id
            or any(message.origin != "chat" for message in messages)):
        raise conflict
    definition = ToolCatalog(db=db, user_id=uid, project_id=project.id).get_or_none(READ)
    if not definition or not definition.enabled_by_default or not definition.read_only:
        raise conflict
    # 按一组固定目标查询，避免每次核验都逐个文件查询版本。重名时拒绝猜测。
    targets = [target.split(":", 1) for target in spec.required_files]
    ids = [value for kind, value in targets if kind == "file_id"]
    names = [value for kind, value in targets if kind == "file_name"]
    rows = db.execute(select(ProjectFile.id, ProjectFile.file_name).where(ProjectFile.user_id == uid,
        ProjectFile.project_id == project.id, or_(ProjectFile.id.in_(ids), ProjectFile.file_name.in_(names)))
        .limit(len(targets) + 1)).all()
    blocked = set(parse_file_intent(goal).targets("excluded", "other")) - set(spec.required_files)
    documents = {}
    for kind, value in targets:
        matches = [row for row in rows if (row.id if kind == "file_id" else row.file_name) == value]
        if len(matches) != 1 or WorkspaceFileToolProvider.is_sensitive_file_name(matches[0].file_name):
            raise conflict
        if f"file_id:{matches[0].id}" in blocked or f"file_name:{matches[0].file_name}" in blocked:
            raise conflict
        documents[matches[0].id] = matches[0].file_name
    prior = json.loads(run.request_json).get("handoff")
    if prior and prior["documents"] != list(documents):
        raise conflict
    if not reads.keys() <= documents.keys() or (run.status == "succeeded" and reads.keys() == documents.keys()):
        raise conflict
    latest = select(FileRevision.id).where(FileRevision.project_file_id == ProjectFile.id).order_by(
        FileRevision.revision_number.desc()).limit(1).correlate(ProjectFile).scalar_subquery()
    versions = db.execute(select(ProjectFile.id, ProjectFile.parsed_text, FileRevision.id.label("revision"),
        FileRevision.content_hash).join(FileRevision, FileRevision.id == latest).where(ProjectFile.user_id == uid,
        ProjectFile.project_id == project.id, ProjectFile.id.in_(reads))).all()
    if len(versions) != len(reads) or any(reads[row.id] != row.revision
            or row.content_hash != content_hash(row.parsed_text or "") for row in versions):
        raise conflict
    return Handoff(run.id, project.id, goal, documents, reads)


def recheck(db, run):
    request = json.loads(run.request_json)
    if "handoff" not in request:
        return None
    ref = request["handoff"]
    source = resolve(db, run.user_id, ref["source_id"])
    if (not _spec(run) or source.reference() != ref or source.project_id != run.project_id
            or source.goal != request["payload"].get("content")):
        raise HTTPException(409, "续办资料范围已变化")
    return source


def start(db, user, run_id, request_id):
    quota_lock(db, user.id)
    source = resolve(db, user.id, run_id)
    previous = db.scalar(select(ChatRun).where(ChatRun.user_id == user.id, ChatRun.client_request_id == request_id))
    if previous:
        if json.loads(previous.request_json).get("handoff") != source.reference():
            raise HTTPException(409, "相同请求标识不能用于不同任务")
        return ChatRunService(db).owned(previous.id, user.id)
    model = db.scalar(select(UserSetting.default_model).where(UserSetting.user_id == user.id))
    conversation = ConversationService(ConversationRepository(db), ProjectRepository(db)).create_conversation(
        ConversationCreate(title="续办 · " + source.goal[:30], project_id=source.project_id,
                           **({"model_name": model} if model else {})), user.id, commit=False)
    if not conversation:
        raise HTTPException(404, "工作区不存在")
    run = ChatRunService(db).create(user=user, request_id=request_id, commit=False,
        payload=ChatStreamRequest(conversation_id=conversation.id, content=source.goal, tool_run_mode="auto"))
    # 服务端引用与新会话、消息和入队同事务提交，普通聊天请求无法传入此字段。
    run.request_json = json.dumps({**json.loads(run.request_json), "handoff": source.reference()}, ensure_ascii=False)
    db.commit()
    return run
