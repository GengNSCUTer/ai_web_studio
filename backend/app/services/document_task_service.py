"""读取历史文档及已提交产物；新产物从聊天通用工具交付。"""

import json

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.agent_runtime import AgentArtifact, AgentRun, AgentStep
from app.models.project import Project


KIND = "document_workflow"


class DocumentTaskError(ValueError):
    pass


class DocumentTaskService:
    def __init__(self, db: Session):
        self.db = db

    def get(self, user_id, run_id):
        run = self.db.scalar(select(AgentRun).join(Project, Project.id == AgentRun.project_id).where(
            AgentRun.id == run_id, AgentRun.user_id == user_id, AgentRun.runtime_kind == KIND,
            Project.user_id == user_id))
        if not run:
            raise DocumentTaskError("任务不存在或无权访问。")
        return run

    def snapshot(self, user_id, run_id):
        run = self.get(user_id, run_id)
        artifacts = list(self.db.scalars(select(AgentArtifact).where(AgentArtifact.run_id == run.id, AgentArtifact.user_id == user_id)
                                           .order_by(AgentArtifact.created_at)))
        state = json.loads(run.planner_state_json)
        delivery = self.db.scalar(select(AgentStep).where(AgentStep.run_id == run.id, AgentStep.call_id == "delivery"))
        generated = any(a.artifact_type == "document_export" for a in artifacts)
        return {"id": run.id, "project_id": run.project_id, "conversation_id": run.conversation_id,
                "status": run.status, "current_step": run.current_step, "file_name": json.loads(run.input_json)["file_name"],
                "generation_status": "succeeded" if generated else run.status,
                "workspace_save_status": delivery.status if delivery else "planned",
                "completion": state.get("document_completion"),
                "result_message_id": state.get("document_result_message_id"),
                "steps": [{"id": s.id, "stage": s.call_id, "status": s.status, "attempts": s.attempts,
                           "error_code": s.error_code, "error_message": s.error_message}
                          for s in self.db.scalars(select(AgentStep).where(AgentStep.run_id == run.id).order_by(AgentStep.sequence))],
                "artifacts": [{"id": a.id, "stage": a.artifact_type, "preview": a.preview,
                              "download_url": f"/api/document-tasks/{run.id}/artifacts/{a.id}/download" if a.artifact_type == "document_export" else None}
                              for a in artifacts]}
