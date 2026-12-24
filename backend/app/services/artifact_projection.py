"""大结果只投影工具公开正文，检查点本身永不作为可读正文。"""

from datetime import timedelta
import re

from app.models.chat_run import ChatRun
from app.models.conversation import Conversation
from app.models.project import Project
from app.services.runtime_lease import aware, utcnow
from app.services.tools.action_guard import SECRET
from app.services.tools.schemas import SENSITIVE_TEXT_PATTERNS


# 先脱敏再分页，避免敏感值跨页时被拆开。兼容工具快照里已被局部脱敏的认证头。
_SECRET = re.compile(r'''(?ix)(?:\b(?:bearer|basic)\s+|["']?(?:access[_-]?token|refresh[_-]?token|
    api[_-]?key|credential|authorization|password|passwd|secret|token|cookie)["']?\s*[:=]\s*["']?
    (?:(?:bearer|basic|\*\*\*)\s+)?)[^\s,;"']+''')


def projected_body(response):
    if (response.status != "success" or not response.sources or response.call.tool_key.startswith("agent.artifacts.")
            or any(source.provider == "agent_runtime" for source in response.sources)):
        return ""
    content = "\n\n".join(s.display_text for s in response.sources if isinstance(s.display_text, str))
    return redact_body(content)


def redact_body(content):
    for pattern in (_SECRET, SECRET, *SENSITIVE_TEXT_PATTERNS):
        content = pattern.sub("***", content)
    return content


def public_source(source):
    # 历史记录与 SSE 也只传摘要和可核验来源，不能用 raw 扩大公开内容。
    keys = {"tool_key", "call_id", "read_reference", "read_chars", "file_id", "file_name", "revision_id",
            "content_hash", "revision_number", "line_start", "line_end", "next_line", "next_char", "start_char",
            "page_body_chars", "quality_status", "empty_reason", "coverage_complete", "evidence_pretruncated"}
    meta = {k: redact_body(v) if isinstance(v, str) else v for k, v in source.metadata.items()
            if k in keys and (type(v) in (bool, int) or isinstance(v, str) and len(v) <= 512)}
    body = redact_body(source.display_text).strip()
    if len(body) > 1200:
        meta.update(evidence_pretruncated=True, coverage_complete=False, evidence_original_body_chars=len(body))
    return dict(source_type=source.source_type, provider=source.provider, title=redact_body(source.title or "")[:300],
                display_text=body[:1200], url=redact_body(source.url) if source.url else None, metadata=meta,
                rank=source.rank, score=source.score, used_in_prompt=source.used_in_prompt, citation_label=source.citation_label)


def authorized_body(db, chat, artifact, *, max_age_hours=168):
    from app.services.chat_tool_runtime import ChatToolPersistence
    from app.services.tools.credentials import ToolCredentialResolver

    if (not isinstance(chat, ChatRun) or not chat.project_id or chat.status not in {"running", "waiting_tool", "succeeded"}
            or artifact.artifact_type != "chat_large_read" or artifact.prompt_state != "stored"
            or not artifact.created_at or aware(artifact.created_at) < utcnow() - timedelta(hours=max_age_hours)):
        return None
    project = db.get(Project, chat.project_id, populate_existing=True)
    conversation = db.get(Conversation, chat.conversation_id, populate_existing=True)
    if (not project or project.user_id != chat.user_id or not conversation or
            (conversation.user_id, conversation.project_id) != (chat.user_id, chat.project_id)
            or not ToolCredentialResolver(db).is_tool_enabled_for_workspace(
                project_id=chat.project_id, tool_key="agent.artifacts.read")):
        return None
    try:
        return ChatToolPersistence.read_public_body(db, chat, artifact)
    except (ValueError, TypeError, KeyError, IndexError, AttributeError, PermissionError):
        return None


def read_page(content, offset, max_chars):
    if type(offset) is not int or offset < 0 or (offset and offset >= len(content)):
        raise ValueError("产物读取偏移超出正文范围。")
    end = min(offset + max_chars, len(content))
    return content[offset:end], {"offset": offset, "next_offset": end if end < len(content) else None,
                                  "total_chars": len(content), "truncated": bool(offset or end < len(content))}
