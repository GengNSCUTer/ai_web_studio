"""聊天副作用栅栏，跟随 ChatRun 事务提交。"""

from dataclasses import dataclass, field, fields
import json


def target_arguments(arguments):
    return {key: arguments[key] for key in ("file_id", "expected_revision_id", "artifact_id") if key in arguments}


def replacement_fingerprint(call):
    from dataclasses import replace
    from app.services.tools.workflow import ToolWorkflowService

    if not call.arguments.get("file_id"):
        return None
    return ToolWorkflowService.call_fingerprint_for(replace(call, arguments={
        key: value for key, value in call.arguments.items() if key != "expected_revision_id"}))


@dataclass
class WriteFence:
    _run: object
    id: str
    call_id: str
    tool_key: str
    arguments_hash: str
    tool_snapshot: dict | None = None
    attempts: int = 0
    lease_version: int | None = None
    status: str = "running"
    resource: dict = field(default_factory=dict)
    replacement: str | None = None
    business_receipt: dict | None = None
    artifact_id: str | None = None

    @property
    def chat_run_id(self):
        return self._run.id

    @property
    def max_attempts(self):
        return 1

    @classmethod
    def read(cls, run, operation_id, values):
        fields = {key: value for key, value in values.items() if key in cls.__dataclass_fields__}
        fields.pop("id", None)
        if "result_json" in values or "arguments_json" in values:
            from app.services.tools.schemas import PlannedToolCall

            result = json.loads(values.get("result_json") or "{}")
            arguments = json.loads(values.get("arguments_json") or "{}")
            call = PlannedToolCall(values["call_id"], values["tool_key"], "", "", "", 1, "", arguments=arguments)
            fields.update(resource=target_arguments(arguments), replacement=replacement_fingerprint(call),
                tool_snapshot=result.get("tool_snapshot"), business_receipt=result.get("business_receipt"),
                artifact_id=result.get("artifact_id"))
        return cls(run, operation_id, **fields)


def operations(run):
    progress = json.loads(run.tool_progress_json or "{}")
    return (WriteFence.read(run, key, item) for key, item in progress.get("operations", {}).items())


def find_operation(run, operation_id):
    value = json.loads(run.tool_progress_json or "{}").get("operations", {}).get(operation_id)
    return WriteFence.read(run, operation_id, value) if value is not None else None


def save_operation(operation: WriteFence):
    run = operation._run
    progress = json.loads(run.tool_progress_json or "{}")
    progress.setdefault("operations", {})[operation.id] = {
        spec.name: value for spec in fields(WriteFence) if spec.name not in {"_run", "id"}
        and (value := getattr(operation, spec.name)) is not None
    }
    run.tool_progress_json = json.dumps(progress, ensure_ascii=False)
