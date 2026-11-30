"""聊天写操作的前置栅栏和业务回执，跟随 ChatRun 原事务。"""

from datetime import datetime
import json
from types import SimpleNamespace


def operations(run):
    progress = json.loads(run.tool_progress_json or "{}")
    for item in progress.get("operations", {}).values():
        values = dict(item)
        for field in ("started_at", "finished_at"):
            if values.get(field):
                values[field] = datetime.fromisoformat(values[field])
        yield SimpleNamespace(**values, chat_run_id=run.id, _run=run)


def find_operation(run, operation_id):
    return next((item for item in operations(run) if item.id == operation_id), None)


def save_operation(operation):
    run = operation._run
    progress = json.loads(run.tool_progress_json or "{}")
    values = {key: (value.isoformat() if isinstance(value, datetime) else value)
              for key, value in vars(operation).items() if key not in {"_run", "chat_run_id"}}
    progress.setdefault("operations", {})[operation.id] = values
    run.tool_progress_json = json.dumps(progress, ensure_ascii=False)
