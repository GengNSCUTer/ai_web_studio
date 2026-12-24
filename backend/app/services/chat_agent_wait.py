"""同一 ChatRun 等待业务状态，等待期间不占用 Worker 租约。"""

import json
from datetime import timedelta

from sqlalchemy import select

from app.models.agent_runtime import AgentApproval, AgentRun
from app.models.chat_run import ChatRun
from app.models.conversation import Conversation
from app.models.plugin import SandboxJob
from app.services.runtime_lease import aware, utcnow


class ChatAgentWait(Exception):
    def __init__(self, round_index, refs, events):
        self.round_index, self.refs, self.events = round_index, refs, events
        super().__init__("等待本轮工具的业务结果")


def wait_metadata(run):
    return json.loads(run.agent_wait_json or "{}")


def wait_states(db, run, refs, now):
    project_id = db.scalar(select(Conversation.project_id).where(Conversation.id == run.conversation_id,
        Conversation.user_id == run.user_id))
    states = []
    for ref in refs:
        if ref["kind"] == "branch":
            from app.services.branch_service import wait_state
            state = wait_state(db, run, ref["id"], now)
            ready = state not in {"queued", "running"}
        elif ref["kind"] == "approval":
            row = db.get(AgentApproval, ref["id"], populate_existing=True)
            action = db.get(AgentRun, row.run_id) if row else None
            if (action and row.user_id == action.user_id == run.user_id and action.project_id == project_id
                    and action.conversation_id in (None, run.conversation_id)
                    and action.chat_run_id in (None, run.id)):
                state = ("expired" if row.status == "pending" and aware(row.expires_at) <= now else row.status)
            else:
                state = "unavailable"
            ready = state != "pending"
        else:
            row = db.get(SandboxJob, ref["id"], populate_existing=True)
            if row and (row.user_id, row.project_id) == (run.user_id, project_id):
                state = row.status
                if state == "awaiting_approval" and aware(row.created_at) + timedelta(minutes=10) <= now:
                    state = "expired"
            else:
                state = "unavailable"
            ready = state in {"succeeded", "failed", "cancelled", "unavailable", "expired"}
        states.append({**ref, "status": state, "ready": ready})
    return states


def wake_chat_agent(db, user_id, kind, reference):
    """由业务事务调用。与先完成后停放的竞态通过定期补偿收敛。"""
    from app.services.chat_run_service import ChatRunService

    db.flush()
    rows = db.scalars(select(ChatRun).where(ChatRun.status == "waiting_tool", ChatRun.user_id == user_id)
        .order_by(ChatRun.id).with_for_update(skip_locked=True)).all()
    for run in rows:
        waiting = wait_metadata(run)
        if any(ref["kind"] == kind and ref["id"] == reference for ref in waiting["refs"]):
            ChatRunService(db).resume_waiting(run, now=utcnow(), waiting=waiting)
