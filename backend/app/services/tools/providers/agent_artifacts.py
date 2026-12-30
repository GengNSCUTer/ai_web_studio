from __future__ import annotations

import asyncio
import hashlib
import json
from typing import Any

from sqlalchemy.orm import Session

from app.models.agent_runtime import AgentRun
from app.models.chat_run import ChatRun
from app.core.config import settings
from app.services.workspace_artifact_delivery import (
    confirm_export_cleanup_reservation, private_file_key, reserve_export_cleanup, write_private_file,
)
from app.services.artifact_projection import authorized_body, read_page
from app.services.artifact_rendering import render_text_artifact
from app.services.tools.search_text import search_segments
from app.services.tools.schemas import ExternalSource, PlannedToolCall, ToolExecutionFeedbackError
from app.services.agent_artifact_store import AgentArtifactStore, POLICIES


class AgentArtifactToolProvider:
    """Bounded, tenant-scoped just-in-time access to durable Tool results."""

    MAX_LIST_RESULTS = 20
    MAX_READ_CHARS = 12_000
    ACCESS_SCOPE = "current_user_current_project"

    def __init__(self, *, db: Session | None, user_id: str | None, project_id: str | None) -> None:
        self.db = db
        self.user_id = user_id
        self.project_id = project_id

    async def run(self, *, call: PlannedToolCall) -> tuple[list[ExternalSource], dict[str, Any]]:
        if not self.db or not self.user_id:
            raise ToolExecutionFeedbackError("Agent Artifact 工具缺少用户数据库上下文。")
        if call.tool_key == "agent.artifacts.render":
            return await self._render(call)
        if not self.project_id:
            raise ToolExecutionFeedbackError("Agent Artifact 工具必须在明确的工作区中使用。")
        if call.tool_key == "agent.artifacts.list":
            return await self._list(call)
        if call.tool_key == "agent.artifacts.read":
            return self._read(call)
        raise ToolExecutionFeedbackError("未知 Agent Artifact 工具。")

    async def _render(self, call):
        from app.services.tools.business_receipt import lock_business_receipt, link_business_receipt
        from app.services.tools.db_boundary import release_read_transaction

        reference = call.arguments.get("source_artifact_id")
        text = call.arguments.get("text")
        if bool(reference) == bool(text):
            raise ToolExecutionFeedbackError("文件生成须提供正文或一个已授权的正文产物引用。")
        upstream = None
        if reference:
            upstream = self._render_input(reference)
            text = json.loads(upstream.content_json).get("text")
            if not isinstance(text, str) or not text.strip():
                raise ToolExecutionFeedbackError("引用的产物没有可导出的完整正文。")
            release_read_transaction(self.db)
        file_format = call.arguments["format"]
        try:
            name, _, data = await asyncio.to_thread(render_text_artifact, file_name=call.arguments["file_name"],
                                                    file_format=file_format, text=text)
        except ValueError as exc:
            raise ToolExecutionFeedbackError(str(exc)) from exc
        step = lock_business_receipt(self.db, call.tool_key)
        run = self.db.get(ChatRun, step.chat_run_id) if step and step.chat_run_id else None
        if not run or (run.user_id, run.project_id) != (self.user_id, self.project_id):
            raise ToolExecutionFeedbackError("文件生成仅可在当前可恢复聊天任务内执行。")
        if len(data) > 5 * 1024 * 1024:
            raise ToolExecutionFeedbackError("文件产物超过大小限制。")
        try:
            parts = (run.user_id, "chat_exports", run.id)
            storage_key = private_file_key(parts, step.id, name)
            reserve_export_cleanup(self.db, storage_key)
            self.db.commit()
            # 预约需先持久化。重新锁定业务调用，确认租约和审批边界仍有效。
            step = lock_business_receipt(self.db, call.tool_key)
            confirm_export_cleanup_reservation(self.db, storage_key)
            if upstream and self._render_input(reference).content_hash != upstream.content_hash:
                raise ToolExecutionFeedbackError("引用的正文产物已变化，请重新读取。")
            write_private_file(settings.upload_dir, parts, step.id, name, data, recoverable=True)
        except (OSError, ValueError) as exc:
            raise ToolExecutionFeedbackError("无法写入私有文件产物。") from exc
        payload = {"file_name": name, "format": file_format, "text": text,
                   "storage_key": storage_key, "file_digest": hashlib.sha256(data).hexdigest()}
        if upstream:
            payload["sources"] = [{"metadata": {"artifact_id": upstream.id, "content_hash": upstream.content_hash}}]
        item = AgentArtifactStore(self.db).create(run=run, step=step, artifact_type="rendered_file",
            content_json=json.dumps(payload, ensure_ascii=False), preview=name, max_bytes=5 * 1024 * 1024)
        link_business_receipt(step, "rendered_file", item.id)
        from app.services.chat_run_service import ChatRunService
        ChatRunService(self.db).progress(run, step="生成文件", artifact_id=item.id)
        self.db.commit()
        return [self.rendered_source(item.id, name, file_format)], {"operation": "render", "artifact_id": item.id}

    def _render_input(self, reference):
        store = AgentArtifactStore(self.db)
        artifact = store.get(self.user_id, reference, project_id=self.project_id) if self.project_id else None
        owner = store.owner(artifact) if artifact else None
        if (not owner or (owner.user_id, owner.project_id) != (self.user_id, self.project_id)
                or artifact.artifact_type not in {"document_draft", "rendered_file", "document_export"}
                or not store.reusable(owner, artifact)):
            raise ToolExecutionFeedbackError("正文产物不存在、已过期或当前范围无权使用。")
        return artifact

    @staticmethod
    def rendered_source(artifact_id, name, file_format):
        return ExternalSource("agent_artifact_file", "agent_runtime", name, f"已生成可下载文件 {name}。",
                              metadata={"artifact_id": artifact_id, "file_name": name, "format": file_format,
                                        "tool_key": "agent.artifacts.render"})

    async def _list(self, call: PlannedToolCall) -> tuple[list[ExternalSource], dict[str, Any]]:
        run_id = str(call.arguments.get("run_id") or "").strip()
        limit = self._bounded_int(call.arguments.get("limit"), default=10, lower=1, upper=self.MAX_LIST_RESULTS)
        max_age = self._bounded_int(call.arguments.get("max_age_hours"), default=168, lower=1, upper=720)
        query = str(call.arguments.get("query") or "").strip()[:300]
        logical_type = str(call.arguments.get("artifact_type") or "").strip()
        store = AgentArtifactStore(self.db)
        linked = self.db.get(AgentRun, run_id) if run_id else None
        if linked and (linked.user_id, linked.project_id) == (self.user_id, self.project_id) and linked.chat_run_id:
            run_id = linked.chat_run_id
        kinds = [key for key, policy in POLICIES.items() if policy.logical_type == logical_type] if logical_type else None
        candidates = store.visible(self.user_id, self.project_id, run_id=run_id, kinds=kinds)
        counts = {}
        def readable(artifact, run):
            if artifact.artifact_type == "chat_large_read":
                body = authorized_body(self.db, run, artifact, max_age_hours=max_age)
                if body is None:
                    return False
                counts[artifact.id] = len(body)
                return True
            counts[artifact.id] = artifact.char_count
            return store.reusable(run, artifact, max_age_hours=max_age)

        ranked = [(self._query_score(query, artifact.preview), -index, artifact, run)
            for index, (artifact, run) in enumerate(candidates) if readable(artifact, run)]
        ranked.sort(key=lambda item: (item[0], item[1]), reverse=True)
        retrieval = "bounded_local_query_and_recency"
        if query and ranked and call.arguments.get("semantic", False):
            from app.services.artifact_semantic_ranker import ArtifactSemanticRanker
            from app.services.tools.db_boundary import release_read_transaction
            previews = [(item[2].id, item[2].preview) for item in ranked[:24]]
            release_read_transaction(self.db)
            scores, retrieval = await ArtifactSemanticRanker().rank(user_id=self.user_id, query=query, previews=previews)
            store = AgentArtifactStore(self.db)
            # 语义排序期间释放过读事务，仅该路径需要重查来源。
            ranked = [entry for entry in ranked if store.reusable(entry[3], entry[2], max_age_hours=max_age)]
            semantic_order = {key: index for index, key in enumerate(sorted(scores, key=lambda key: -scores[key]), 1)
                if scores[key] >= .35}
            ranked = sorted([(1/(60+index) + (1/(60+semantic_order[item[2].id]) if item[2].id in semantic_order else 0),
                item[1], item[2], item[3]) for index, item in enumerate(ranked, 1)
                if item[0] > 0 or item[2].id in semantic_order], key=lambda item: (item[0], item[1]), reverse=True)
        elif query:
            ranked = [item for item in ranked if item[0] > 0]
        rows = [(item[2], item[3]) for item in ranked[:limit]]
        if not rows:
            return (
                [
                    ExternalSource(
                        source_type="agent_artifact_list",
                        provider="agent_runtime",
                        title="Agent Artifact 列表",
                        display_text="当前项目没有可读取的历史 Agent 产物。",
                        metadata={
                            "empty_reason": "no_artifacts",
                            "result_semantics": "empty_answer",
                            "raw": {"artifacts": []},
                        },
                    )
                ],
                {
                    "adapter_type": "agent_artifact",
                    "operation": "list",
                    "artifacts_count": 0,
                    "result_semantics": "empty_answer",
                    "scanned_candidates": len(candidates), "retrieval": retrieval,
                },
            )
        lines = [
            f"- artifact_id={artifact.id}; run_id={artifact.chat_run_id or artifact.run_id}; type={artifact.artifact_type}; "
            f"kind={POLICIES[artifact.artifact_type].logical_type}; snapshot_at={artifact.created_at.isoformat()}; "
            f"chars={counts[artifact.id]}; preview={artifact.preview[:240]}"
            for artifact, _ in rows
        ]
        return (
            [
                ExternalSource(
                    source_type="agent_artifact_list",
                    provider="agent_runtime",
                    title="Agent Artifact 列表",
                    display_text="\n".join(lines),
                    metadata={
                        "raw": {
                            "artifacts": [
                                {
                                    "artifact_id": artifact.id,
                                    "run_id": artifact.chat_run_id or artifact.run_id,
                                    "step_id": artifact.step_id,
                                    "content_hash": artifact.content_hash,
                                    "char_count": counts[artifact.id],
                                    "access_scope": self.ACCESS_SCOPE,
                                    "artifact_type": POLICIES[artifact.artifact_type].logical_type,
                                    "format_version": 1,
                                    "snapshot_at": artifact.created_at.isoformat(),
                                    "retention": POLICIES[artifact.artifact_type].retention,
                                }
                                for artifact, _ in rows
                            ]
                        }
                    },
                )
            ],
            {"adapter_type": "agent_artifact", "operation": "list", "artifacts_count": len(rows),
                "scanned_candidates": len(candidates), "retrieval": retrieval},
        )

    @staticmethod
    def _query_score(query, preview):
        if not query:
            return 1
        query, preview = query.casefold(), preview.casefold()[:3000]
        terms = set()
        for kind, term in search_segments(query):
            if kind == "word" and len(term) >= 2:
                terms.add(term)
            elif kind == "han":
                terms.update(term[i:i + 2] for i in range(len(term) - 1))
        return sum(1 for term in terms if term in preview)

    def _read(self, call: PlannedToolCall) -> tuple[list[ExternalSource], dict[str, Any]]:
        artifact_id = str(call.arguments.get("artifact_id") or "").strip()
        if not artifact_id:
            raise ToolExecutionFeedbackError("读取 Artifact 缺少 artifact_id。")
        max_chars = self._bounded_int(
            call.arguments.get("max_chars"), default=6000, lower=200, upper=self.MAX_READ_CHARS
        )
        store = AgentArtifactStore(self.db)
        artifact = store.get(self.user_id, artifact_id, project_id=self.project_id)
        run = store.owner(artifact) if artifact else None
        if not run or (run.user_id, run.project_id) != (self.user_id, self.project_id):
            raise ToolExecutionFeedbackError("当前工作区中未找到该 Artifact。")
        age = self._bounded_int(call.arguments.get("max_age_hours"), default=168, lower=1, upper=720)
        if artifact.artifact_type == "chat_large_read":
            visible = authorized_body(self.db, run, artifact, max_age_hours=age)
        else:
            visible = artifact.content_json if store.reusable(run, artifact, max_age_hours=age) else None
        if visible is None:
            raise ToolExecutionFeedbackError("该产物已过期、来源变化或当前范围不再允许使用；请重新取得证据。")
        if artifact.artifact_type in {"document_export", "rendered_file"}:
            # 二进制文档供下载；工具按需读取正文与来源，避免把 base64 当证据送给模型。
            payload = json.loads(visible)
            visible = json.dumps({k: v for k, v in payload.items() if k not in {"data_base64", "storage_key", "file_digest"}}, ensure_ascii=False)
        elif artifact.artifact_type == "tool_result":
            visible = json.dumps({k: v for k, v in json.loads(visible).items() if k != "events"}, ensure_ascii=False)
        offset = call.arguments.get("offset", 0)
        try:
            content, page = read_page(visible, offset, max_chars)
        except ValueError as exc:
            raise ToolExecutionFeedbackError(str(exc)) from exc
        return (
            [
                ExternalSource(
                    source_type="agent_artifact_read",
                    provider="agent_runtime",
                    title=f"Agent Artifact {artifact.id}",
                    display_text=content,
                    metadata={
                        "artifact_id": artifact.id,
                        "run_id": artifact.chat_run_id or artifact.run_id,
                        "step_id": artifact.step_id,
                        "content_hash": artifact.content_hash,
                        "access_scope": self.ACCESS_SCOPE,
                        **page,
                        "evidence_pretruncated": page["truncated"],
                        "artifact_type": POLICIES[artifact.artifact_type].logical_type,
                        "format_version": 1,
                        "snapshot_at": artifact.created_at.isoformat(),
                        "historical_snapshot": True,
                        "raw": {
                            "artifact_id": artifact.id,
                            "run_id": artifact.chat_run_id or artifact.run_id,
                            "step_id": artifact.step_id,
                            "content_hash": artifact.content_hash,
                            "access_scope": self.ACCESS_SCOPE,
                            "content": content,
                            **page,
                        },
                    },
                )
            ],
            {
                "adapter_type": "agent_artifact",
                "operation": "read",
                "artifact_id": artifact.id,
                "returned_chars": len(content),
                **page,
            },
        )

    @staticmethod
    def _bounded_int(value: Any, *, default: int, lower: int, upper: int) -> int:
        try:
            parsed = int(value)
        except (TypeError, ValueError):
            return default
        return max(lower, min(parsed, upper))
