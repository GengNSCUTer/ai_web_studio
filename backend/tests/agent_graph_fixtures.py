"""原生图任务测试使用业务投影，历史样本走归档读取。"""

import json
from uuid import uuid4

from app.models.agent_runtime import AgentRun
from app.services.durable_tool_runtime import DurableToolRunService


def calls(db, run_id):
    return DurableToolRunService(db).step_views(db.get(AgentRun, run_id))


def call(db, run_id, call_id=None):
    return next((item for item in calls(db, run_id) if call_id is None or item.call_id == call_id), None)


def seed_archived_call(run, **values):
    state = json.loads(run.planner_state_json or "{}")
    entry = {"id": str(uuid4()), "run_id": run.id, "sequence": 1, "call_id": "read",
             "tool_key": "workspace.files.list", "arguments_json": "{}", "arguments_hash": "test",
             "status": "succeeded", "attempt": 1, "max_attempts": 3, "lease_version": 0,
             "result_json": None, "depends_on_json": "[]", "result_bindings_json": "[]",
             "available_at": None, "started_at": None, "finished_at": None, "dead_lettered_at": None,
             "error_code": None, "error_message": None, **values}
    key = "completed_calls" if run.runtime_kind == "durable_tool_workflow" else "legacy_calls"
    state.setdefault(key, []).append(entry)
    run.planner_state_json = json.dumps(state)
    return DurableToolRunService.step_view(entry)
