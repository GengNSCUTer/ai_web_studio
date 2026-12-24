"""共用产物存储与可见性；保留物理类型，统一逻辑类型和授权生命周期。"""

from dataclasses import dataclass
from datetime import timedelta
import hashlib
import json

from uuid import uuid4

from langgraph.store.base import Item
from sqlalchemy import select, text

from app.models.agent_runtime import AgentRun
from app.models.chat_run import ChatRun
from app.models.project import Project
from app.models.project_file import ProjectFile
from app.models.message import Message
from app.models.conversation import Conversation
from app.services.runtime_lease import aware, utcnow
from app.services.langgraph_store import transaction_store


class ArtifactStoreError(ValueError):
    pass


@dataclass(frozen=True)
class ArtifactPolicy:
    logical_type: str
    visible_to_tools: bool
    retention: str = "until_run_deleted"


POLICIES = {
    "tool_result": ArtifactPolicy("tool_result", True),
    "chat_large_read": ArtifactPolicy("tool_result", False),
    "chat_tool_result": ArtifactPolicy("tool_result", False),
    "document_evidence": ArtifactPolicy("evidence_snapshot", True),
    "document_draft": ArtifactPolicy("document_draft", True),
    "rendered_file": ArtifactPolicy("exported_file", True),
    "document_export": ArtifactPolicy("exported_file", True),
    "document_delivery": ArtifactPolicy("delivery_receipt", True),
    "chat_generation_partial": ArtifactPolicy("generation_partial", False),
}
LOGICAL_VISIBLE_TYPES = tuple(sorted({p.logical_type for p in POLICIES.values() if p.visible_to_tools}))
VISIBLE_STORAGE_TYPES = tuple(key for key, policy in POLICIES.items() if policy.visible_to_tools) + ("chat_large_read",)


def artifact_namespace(user_id, project_id=None):
    return ("agent-results", user_id) + ((project_id,) if project_id else ())


@dataclass(frozen=True)
class StoredAgentResult:
    """只在业务读取边界构造的视图。"""

    item: object

    @property
    def id(self):
        return self.item.key

    @property
    def user_id(self):
        return self.item.namespace[1]

    @property
    def project_id(self):
        return self.item.namespace[2] if self.item.namespace[2] != "global" else None

    @property
    def chat_run_id(self):
        return self.item.value["owner"] if self.item.value["owner_type"] == "chat" else None

    @property
    def run_id(self):
        return self.item.value["owner"] if self.item.value["owner_type"] == "agent" else None

    @property
    def owner_run_id(self):
        return self.item.value["owner"]

    @property
    def step_id(self):
        return self.item.value.get("invocation")

    @property
    def artifact_type(self):
        return self.item.value["kind"]

    @property
    def preview(self):
        return self.item.value["preview"]

    @property
    def content_json(self):
        return self.item.value["payload"]

    @property
    def content_hash(self):
        return self.item.value["digest"]

    @property
    def prompt_state(self):
        return self.item.value.get("state", "stored")

    @property
    def char_count(self):
        return len(self.content_json)

    @property
    def created_at(self):
        return self.item.created_at


class AgentArtifactStore:
    def __init__(self, db):
        self.db = db
        self._catalogs = {}

    def owner(self, artifact):
        if artifact.chat_run_id:
            return self.db.get(ChatRun, artifact.chat_run_id, populate_existing=True)
        return self.db.get(AgentRun, artifact.run_id, populate_existing=True)

    @staticmethod
    def validate_scope(run, step, artifact=None):
        owner_field = "chat_run_id" if isinstance(run, ChatRun) else "run_id"
        if not run.id or not run.user_id or not step.id or getattr(step, owner_field) != run.id:
            raise ArtifactStoreError("产物步骤与当前运行不一致。")
        if artifact and (getattr(artifact, owner_field) != run.id or artifact.step_id != step.id or artifact.user_id != run.user_id):
            raise ArtifactStoreError("产物不属于当前用户、运行和步骤。")

    @staticmethod
    def verify_content(artifact):
        if hashlib.sha256(artifact.content_json.encode()).hexdigest() != artifact.content_hash:
            raise ArtifactStoreError("产物内容校验失败。")

    def create(self, *, run, step, content_json, artifact_type, preview="", prompt_state="stored",
               max_chars=None, max_bytes=None, key=None):
        is_chat = isinstance(run, ChatRun)
        if step is not None:
            self.validate_scope(run, step)
        elif not is_chat or not run.id or artifact_type != "chat_generation_partial":
            raise ArtifactStoreError("产物缺少对应的调用。")
        if artifact_type not in POLICIES or not isinstance(content_json, str):
            raise ArtifactStoreError("产物类型或内容格式不受支持。")
        try:
            def reject_constant(value):
                raise ValueError(value)
            json.loads(content_json, parse_constant=reject_constant)
        except ValueError as exc:
            raise ArtifactStoreError("产物不是合法有限JSON。") from exc
        if ((max_chars is not None and len(content_json) > max_chars)
                or (max_bytes is not None and len(content_json.encode()) > max_bytes)):
            raise ArtifactStoreError("产物超过持久化大小限制。")
        key = key or str(uuid4())
        namespace = artifact_namespace(run.user_id, run.project_id or "global")
        result = {"owner": run.id, "owner_type": "chat" if is_chat else "agent", "invocation": step.id if step else None,
            "kind": artifact_type, "preview": preview, "payload": content_json,
            "digest": hashlib.sha256(content_json.encode()).hexdigest(), "state": prompt_state}
        with transaction_store(self.db) as store:
            if store.get(namespace, key):
                raise ArtifactStoreError("结果引用已存在，必须通过原调用对账。")
            store.put(namespace, key, {**result, "id": key}, index=False)
            return StoredAgentResult(store.get(namespace, key))

    def get(self, user_id, artifact_id, *, project_id=None):
        with transaction_store(self.db) as store:
            if project_id is not None:
                item = store.get(artifact_namespace(user_id, project_id), artifact_id)
            else:
                items = store.search(artifact_namespace(user_id), filter={"id": artifact_id}, limit=1)
                item = items[0] if items else None
        return StoredAgentResult(item) if item else None

    @staticmethod
    def _stored_rows(rows):
        return [StoredAgentResult(Item(namespace=tuple(row.prefix.split(".")), key=row.key, value=row.value,
            created_at=row.created_at, updated_at=row.updated_at)) for row in rows]

    def for_run(self, run, *, kind=None, limit=None, after=None):
        """按创建时间与稳定 ID 读取，支持显式游标。"""
        namespace = artifact_namespace(run.user_id, run.project_id or "global")
        query = {"owner": run.id, "owner_type": "chat" if isinstance(run, ChatRun) else "agent"}
        if kind:
            query["kind"] = kind
        if self.db.get_bind().dialect.name == "postgresql":
            filters = " AND value->>'kind'=:kind" if kind else ""
            if after:
                filters += " AND (created_at,key) > (:created_at,:key)"
            rows = self.db.execute(text("""SELECT prefix,key,value,created_at,updated_at FROM aiws_graph.store
                WHERE prefix=:prefix AND value->>'owner_type'=:owner_type AND value->>'owner'=:owner"""
                + filters + " ORDER BY created_at,key LIMIT :limit"),
                {**query, "prefix": ".".join(namespace), "limit": limit,
                 **({"created_at": after[0], "key": after[1]} if after else {})})
            return self._stored_rows(rows)
        with transaction_store(self.db) as store:
            records = self._memory_search(store, namespace, query)
        records = sorted((StoredAgentResult(item) for item in records), key=lambda item: (item.created_at, item.id))
        return [item for item in records if after is None or (item.created_at, item.id) > after][:limit]

    @staticmethod
    def _memory_search(store, namespace, filters):
        batch_size = 128
        records = []
        while True:
            batch = store.search(namespace, filter=filters, limit=batch_size, offset=len(records))
            records.extend(batch)
            if len(batch) < batch_size:
                return records

    def count_background_results(self, user_id):
        namespace = artifact_namespace(user_id)
        if self.db.get_bind().dialect.name == "postgresql":
            prefix = ".".join(namespace)
            return self.db.scalar(text("""SELECT count(*) FROM aiws_graph.store
                WHERE prefix COLLATE "C">=:lower AND prefix COLLATE "C"<:upper
                AND value->>'kind'='tool_result' AND value->>'owner_type'='agent'"""),
                {"lower": prefix + ".", "upper": prefix + "/"})
        with transaction_store(self.db) as store:
            return len(self._memory_search(store, namespace, {"kind": "tool_result", "owner_type": "agent"}))

    def visible(self, user_id, project_id, *, run_id=None, kinds=None, limit=60):
        if not project_id:
            return []
        project = self.db.get(Project, project_id, populate_existing=True)
        if not project or project.user_id != user_id:
            return []
        kinds = set(VISIBLE_STORAGE_TYPES if kinds is None else kinds) & set(VISIBLE_STORAGE_TYPES)
        if not kinds:
            return []
        namespace = artifact_namespace(user_id, project_id)
        if self.db.get_bind().dialect.name == "postgresql":
            scope = " AND s.value->>'owner'=:run_id" if run_id else ""
            records = self._stored_rows(self.db.execute(text("""SELECT s.prefix,s.key,s.value,s.created_at,s.updated_at
                FROM aiws_graph.store s WHERE s.prefix COLLATE "C"=:prefix
                AND s.value->>'kind' IN ('chat_large_read','tool_result','document_evidence','document_draft',
                    'rendered_file','document_export','document_delivery')
                AND s.value->>'kind'=ANY(:kinds)""" + scope + """
                AND (EXISTS (SELECT 1 FROM public.agent_runs r WHERE s.value->>'owner_type'='agent'
                    AND r.id=s.value->>'owner' AND r.user_id=:user_id AND r.project_id=:project_id)
                  OR EXISTS (SELECT 1 FROM public.chat_runs c JOIN public.conversations v ON v.id=c.conversation_id
                    WHERE s.value->>'owner_type'='chat' AND c.id=s.value->>'owner' AND c.user_id=:user_id
                    AND c.project_id=:project_id AND v.user_id=c.user_id AND v.project_id=c.project_id))
                ORDER BY s.created_at DESC,s.key DESC LIMIT :limit"""),
                {"prefix": ".".join(namespace), "kinds": sorted(kinds), "run_id": run_id,
                 "user_id": user_id, "project_id": project_id, "limit": limit}))
            agents = self._owners(AgentRun, {item.run_id for item in records if item.run_id})
            chats = self._owners(ChatRun, {item.chat_run_id for item in records if item.chat_run_id})
            return [(item, owner) for item in records if (owner := (chats.get(item.chat_run_id) if item.chat_run_id
                    else agents.get(item.run_id))) is not None and (owner.user_id, owner.project_id) == (user_id, project_id)]
        scope = {"owner": run_id} if run_id else {}
        with transaction_store(self.db) as store:
            records = [StoredAgentResult(item) for kind in kinds for item in
                       self._memory_search(store, namespace, {**scope, "kind": kind})]
        records.sort(key=lambda item: (item.created_at, item.id), reverse=True)
        return [(item, owner) for item in records if (owner := self.owner(item)) is not None
                and (owner.user_id, owner.project_id) == (user_id, project_id)][:limit]

    def _owners(self, model, identifiers):
        if not identifiers:
            return {}
        return {row.id: row for row in self.db.scalars(select(model).where(model.id.in_(identifiers))
            .execution_options(populate_existing=True))}

    def reusable(self, run, artifact, *, max_age_hours=168, _visited=None, _budget=None):
        """只判断当前是否可作为历史证据，不授予执行原工具或写入的权限。"""
        current = self.get(run.user_id, artifact.id, project_id=run.project_id or "global")
        owner = self.owner(current) if current else None
        if not owner or type(owner) is not type(run) or owner.id != run.id:
            return False
        artifact, run = current, owner
        if isinstance(run, ChatRun):
            conversation = self.db.get(Conversation, run.conversation_id, populate_existing=True)
            if not conversation or (conversation.user_id, conversation.project_id) != (run.user_id, run.project_id):
                return False
        budget = _budget if _budget is not None else [64]
        budget[0] -= 1
        if budget[0] < 0:
            return False
        if artifact.artifact_type == "chat_large_read":
            from app.services.artifact_projection import authorized_body
            return authorized_body(self.db, run, artifact, max_age_hours=max_age_hours) is not None
        policy = POLICIES.get(artifact.artifact_type)
        if not policy or not policy.visible_to_tools:
            return False
        if artifact.prompt_state in {"revoked", "expired", "archived"}:
            return False
        if not artifact.created_at or aware(artifact.created_at) < utcnow() - timedelta(hours=max_age_hours):
            return False
        visited = set(_visited or ())
        if artifact.id in visited or len(visited) >= 8:
            return False
        visited.add(artifact.id)
        if isinstance(run, ChatRun):
            from app.services.chat_tool_operations import find_operation

            steps = [find_operation(run, artifact.step_id)]
        else:
            from app.services.durable_tool_runtime import DurableToolRunService

            steps = DurableToolRunService(self.db).step_views(run)
        step = next((item for item in steps if item and item.id == artifact.step_id), None)
        project = self.db.get(Project, run.project_id, populate_existing=True) if run.project_id else None
        if not step or step.status != "succeeded" or not project or project.user_id != run.user_id:
            return False
        try:
            self.validate_scope(run, step, artifact)
            self.verify_content(artifact)
            payload = json.loads(artifact.content_json)
            if artifact.artifact_type == "tool_result":
                from app.services.tool_invocation_runtime import ToolInvocationRuntime
                from app.services.tools.catalog import ToolCatalog
                from app.services.tools.credentials import ToolCredentialResolver
                from app.services.tools.schemas import ExternalSource
                scope = (run.user_id, run.project_id)
                if scope not in self._catalogs:
                    self._catalogs[scope] = ToolCatalog(db=self.db, user_id=run.user_id, project_id=run.project_id)
                definition = self._catalogs[scope].get_or_none(step.tool_key)
                resolver = ToolCredentialResolver(self.db)
                if (not definition or not definition.enabled_by_default
                        or not resolver.is_tool_enabled_for_workspace(project_id=run.project_id, tool_key=step.tool_key)
                        or not ToolInvocationRuntime.credential_allowed(resolver, run.user_id, definition)):
                    return False
                ToolInvocationRuntime.verify_recorded_snapshot(self.db, run, step, definition,
                    json.loads(run.planner_state_json or "{}"))
                # 跨 Run 读取也使用同一版本规则。产物引用交给下方带递归上限的校验。
                ToolInvocationRuntime.validate_sources(self.db, run, [
                    ExternalSource(entry.get("source_type", ""), entry.get("provider", ""), "", "",
                        metadata=entry.get("metadata") or {})
                    for entry in payload.get("sources", []) if isinstance(entry, dict)
                    and entry.get("provider") != "agent_runtime"], check_revision=True)
                file_id = json.loads(step.arguments_json or "{}").get("file_id")
                if file_id and not self._file_allowed(run, file_id):
                    return False
                for call_id in json.loads(step.depends_on_json or "[]"):
                    dependency = next((item for item in steps if item.call_id == call_id and item.status == "succeeded"), None)
                    ref = json.loads(dependency.result_json or "{}").get("artifact_id") if dependency else None
                    upstream = self.get(run.user_id, ref, project_id=run.project_id) if ref else None
                    if (not upstream or upstream.step_id != dependency.id or not self.reusable(run, upstream,
                            max_age_hours=max_age_hours, _visited=visited, _budget=budget)):
                        return False
                # 高频变化数据不能因用户放宽历史范围而被当作新鲜结果。
                if definition.category in {"weather", "map_route", "map_distance"} and aware(artifact.created_at) < utcnow() - timedelta(minutes=15):
                    return False
            # 文档的每个阶段继承原授权资料，不只检查导出文件本身。
            if isinstance(run, AgentRun) and run.runtime_kind == "document_workflow":
                request = json.loads(run.input_json or "{}")
                for file_id in request.get("file_ids", []):
                    if not self._file_allowed(run, file_id):
                        return False
                message_id = request.get("assistant_message_id")
                if message_id:
                    message = self.db.get(Message, message_id, populate_existing=True)
                    conversation = self.db.get(Conversation, message.conversation_id) if message else None
                    if (not message or not conversation or conversation.user_id != run.user_id
                            or conversation.project_id != run.project_id or message.status != "done"
                            or message.generation_id != request.get("source_generation_id")):
                        return False
                evidence = artifact if artifact.artifact_type == "document_evidence" else next(iter(self.for_run(run, kind="document_evidence")), None)
                if not evidence:
                    return False
                # 草稿/导出隐式依赖取证步骤，继承同一撤销、时效、步骤状态与归属检查。
                if evidence.id != artifact.id and not self.reusable(run, evidence,
                        max_age_hours=max_age_hours, _visited=visited, _budget=budget):
                    return False
                self.verify_content(evidence)
                for record in json.loads(evidence.content_json).get("sources", []):
                    if record.get("kind") == "project_file":
                        if not self._file_allowed(run, record.get("id"), hashlib.sha256(record["content"].encode()).hexdigest()):
                            return False
                    if record.get("kind") == "assistant_answer":
                        item = self.db.get(Message, record.get("id"), populate_existing=True)
                        if not item or item.content != record.get("content"):
                            return False
            sources = payload.get("sources", [])
            if not isinstance(sources, list) or len(sources) > 128:
                return False
            for source in sources:
                if not isinstance(source, dict):
                    continue
                metadata = source.get("metadata") or {}
                if source.get("kind") == "project_file" and not self._file_allowed(run, source.get("id")):
                    return False
                if isinstance(metadata, dict):
                    if metadata.get("file_id") and not self._file_allowed(run, metadata["file_id"], metadata.get("content_hash")):
                        return False
                    if not self._knowledge_allowed(run, metadata):
                        return False
                    if source.get("source_type") == "agent_artifact_list":
                        refs = (metadata.get("raw") or {}).get("artifacts", ())
                    else:
                        refs = [metadata] if metadata.get("artifact_id") else []
                    for ref in refs:
                        # 跨 Run 派生仍使用同一深度、总量及循环检测。
                        upstream = self.get(run.user_id, str(ref["artifact_id"]), project_id=run.project_id)
                        upstream_run = self.owner(upstream) if upstream else None
                        if (not upstream or not upstream_run or upstream_run.user_id != run.user_id
                                or upstream_run.project_id != run.project_id
                                or (ref.get("content_hash") and upstream.content_hash != ref["content_hash"])):
                            return False
                        if not self.reusable(upstream_run, upstream, max_age_hours=max_age_hours, _visited=visited, _budget=budget):
                            return False
            return True
        except (ArtifactStoreError, ValueError, TypeError, AttributeError, KeyError):
            return False

    def _file_allowed(self, run, file_id, expected_hash=None):
        from app.services.tools.providers.workspace_files import WorkspaceFileToolProvider
        item = self.db.get(ProjectFile, str(file_id), populate_existing=True)
        return bool(item and item.user_id == run.user_id and item.project_id == run.project_id
            and not WorkspaceFileToolProvider.is_sensitive_file_name(item.file_name)
            and (not expected_hash or hashlib.sha256((item.parsed_text or "").encode()).hexdigest() == expected_hash))

    def _knowledge_allowed(self, run, metadata):
        from app.models.knowledge import KnowledgeBase, KnowledgeChunk, KnowledgeDocument
        kb_id, doc_id, chunk_id = (metadata.get(key) for key in ("knowledge_base_id", "document_id", "chunk_id"))
        if not any((kb_id, doc_id, chunk_id)):
            return True
        chunk = self.db.get(KnowledgeChunk, str(chunk_id), populate_existing=True) if chunk_id else None
        doc = self.db.get(KnowledgeDocument, str(doc_id or (chunk.document_id if chunk else "")), populate_existing=True)
        kb = self.db.get(KnowledgeBase, str(kb_id or (doc.knowledge_base_id if doc else "")), populate_existing=True)
        if (not kb or kb.user_id != run.user_id or kb.project_id not in (None, run.project_id)
                or (doc_id and (not doc or doc.user_id != run.user_id or doc.knowledge_base_id != kb.id))):
            return False
        if chunk_id and (not chunk or chunk.user_id != run.user_id or chunk.knowledge_base_id != kb.id
                or chunk.index_generation != kb.active_index_generation or (doc and chunk.document_id != doc.id)):
            return False
        generation = metadata.get("index_generation")
        return not generation or generation == kb.active_index_generation
