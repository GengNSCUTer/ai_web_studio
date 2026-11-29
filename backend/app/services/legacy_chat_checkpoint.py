"""只读取改造前仍在执行的检查点，新节点直接写入原生状态。"""

import hashlib
import json
from copy import deepcopy

from sqlalchemy import select

from app.models.agent_runtime import AgentArtifact, AgentStep
from app.services.chat_tool_state import restore_channels
from app.services.tool_invocation_runtime import InvocationRuntimeError, ToolInvocationRuntime
from app.services.tools import runtime_codec as codec


FORMAT = "chat_tool_artifact_refs_v1"
MAX_SNAPSHOT_BYTES = 4 * 1024 * 1024


def dump_json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def fingerprint(value):
    return hashlib.sha256(dump_json(value).encode("utf-8")).hexdigest()


def children(value):
    """只遍历编码后的值节点，不把外部映射的容器误当内部引用。"""
    if isinstance(value, list):
        return [(index, child) for index, child in enumerate(value)]
    if not isinstance(value, dict):
        return []
    if set(value) == {"$dict"}:
        return [(("$dict", key), child) for key, child in value["$dict"].items()]
    if set(value) == {"$tuple"}:
        return [(("$tuple", index), child) for index, child in enumerate(value["$tuple"])]
    if set(value) == {"$type", "fields"}:
        return [(("fields", key), child) for key, child in value["fields"].items()]
    raise InvocationRuntimeError("checkpoint_format_invalid", "检查点包含无法识别的编码节点。")


def replace_child(container, key, value):
    if isinstance(key, tuple):
        container[key[0]][key[1]] = value
    else:
        container[key] = value


class LegacyChatCheckpointReader:
    def __init__(self, db, run):
        self.db, self.run = db, run
        self.artifacts = {}

    def _artifact(self, artifact_id):
        if artifact_id in self.artifacts:
            return self.artifacts[artifact_id]
        row = self.db.execute(select(AgentArtifact, AgentStep).join(AgentStep, AgentStep.id == AgentArtifact.step_id)
            .where(AgentArtifact.id == artifact_id, AgentArtifact.chat_run_id == self.run.id,
                AgentArtifact.user_id == self.run.user_id, AgentArtifact.artifact_type == "chat_tool_result",
                AgentStep.chat_run_id == self.run.id, AgentStep.sequence > 0)).first()
        if not row:
            raise InvocationRuntimeError("checkpoint_artifact_missing", "检查点引用的工具产物不存在或无权读取。")
        artifact, step = row
        ToolInvocationRuntime.validate_artifact(self.run, step, artifact)
        ToolInvocationRuntime.verify_artifact_content(artifact)
        if json.loads(step.result_json or "{}").get("artifact_id") != artifact.id:
            raise InvocationRuntimeError("checkpoint_artifact_unlinked", "检查点产物没有对应的步骤提交记录。")
        self.artifacts[artifact_id] = json.loads(artifact.content_json)
        return self.artifacts[artifact_id]

    def unpack(self, state):
        if isinstance(state, str):
            if len(state.encode()) > MAX_SNAPSHOT_BYTES:
                raise InvocationRuntimeError("checkpoint_too_large", "工具恢复记录超过大小上限。")
            envelope = json.loads(state)
            if not isinstance(envelope, dict) or envelope.get("format") != FORMAT or "payload" not in envelope:
                raise InvocationRuntimeError("checkpoint_format_invalid", "旧图状态格式无法识别。")
            return self._decode_payloads({"legacy": envelope["payload"]})["legacy"]

        return restore_channels(state, decode=self._decode_payloads)

    def _decode_payloads(self, payloads):
        if len(dump_json(payloads).encode()) > MAX_SNAPSHOT_BYTES:
            raise InvocationRuntimeError("checkpoint_too_large", "工具恢复记录超过大小上限。")
        count = 0
        expanded_bytes = 0

        def expand(value):
            nonlocal count, expanded_bytes
            if isinstance(value, dict) and set(value) == {"$artifact_ref"}:
                count += 1
                if count > 4096:
                    raise InvocationRuntimeError("checkpoint_reference_limit", "检查点引用数量超过上限。")
                ref = value["$artifact_ref"]
                if (not isinstance(ref, dict) or set(ref) != {"id", "path", "hash"}
                        or not isinstance(ref["id"], str) or not isinstance(ref["path"], list) or len(ref["path"]) > 64):
                    raise InvocationRuntimeError("checkpoint_reference_invalid", "检查点引用格式不合法。")
                target = self._artifact(ref["id"])
                try:
                    for key in ref["path"]:
                        if type(key) not in (str, int) or (type(key) is int and key < 0):
                            raise KeyError()
                        target = target[key]
                except (KeyError, IndexError, TypeError):
                    raise InvocationRuntimeError("checkpoint_reference_invalid", "检查点引用路径不存在。") from None
                if fingerprint(target) != ref["hash"]:
                    raise InvocationRuntimeError("checkpoint_reference_changed", "检查点引用内容与原结果不一致。")
                expanded_bytes += len(dump_json(target).encode())
                if expanded_bytes > MAX_SNAPSHOT_BYTES:
                    raise InvocationRuntimeError("checkpoint_too_large", "恢复引用展开超过大小上限。")
                return deepcopy(target)
            if value is None or type(value) in (str, int, float, bool):
                expanded_bytes += len(dump_json(value).encode())
                if expanded_bytes > MAX_SNAPSHOT_BYTES:
                    raise InvocationRuntimeError("checkpoint_too_large", "恢复内容超过大小上限。")
            for key, child in children(value):
                replace_child(value, key, expand(child))
            return value

        expanded = {name: expand(deepcopy(value)) for name, value in payloads.items()}
        if len(dump_json(expanded).encode()) > MAX_SNAPSHOT_BYTES:
            raise InvocationRuntimeError("checkpoint_too_large", "恢复内容超过大小上限。")
        return {name: codec.decode(value) for name, value in expanded.items()}
