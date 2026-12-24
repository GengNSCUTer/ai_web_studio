"""固定工具任务与动态后台运行共享的领取闸门。"""

from sqlalchemy import select

from app.models.agent_runtime import AgentOutboxEvent, AgentRun
from app.models.chat_run import ChatRun
from app.services.resource_quota_service import quota_lock


def slot_available(db, now):
    # 两个队列在各自短领取事务中竞争同一个槽。转后台前的租约仍属于交互池。
    quota_lock(db, "__workspace_background_slot__")
    dynamic = select(ChatRun.id).where(ChatRun.status.in_(("running", "cancel_requested")),
        ChatRun.lease_mode == "background", ChatRun.lease_expires_at > now)
    fixed = select(AgentOutboxEvent.id).join(AgentRun, AgentRun.id == AgentOutboxEvent.run_id).where(
        AgentRun.runtime_kind == "durable_tool_workflow", AgentOutboxEvent.step_id.is_(None),
        AgentOutboxEvent.status == "running", AgentOutboxEvent.lease_expires_at > now)
    return not db.scalar(select(dynamic.exists() | fixed.exists()))
