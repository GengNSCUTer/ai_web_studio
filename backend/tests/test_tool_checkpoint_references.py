"""验证迁移前检查点的产物隔离和新检查点的原生类型恢复。"""

import json
from types import SimpleNamespace
import unittest

from app.models.agent_runtime import AgentStep
from app.services.chat_tool_state import CHANNEL_FIELDS, chat_state_serializer
from app.services.legacy_chat_checkpoint import LegacyChatCheckpointReader, fingerprint
from app.services.tools import runtime_codec as codec
from app.services.tools.schemas import ExternalSource, ToolCallResult
from app.services.tool_invocation_runtime import InvocationRuntimeError, ToolInvocationRuntime
from backend.tests import test_chat_tool_recovery as chat


class ToolCheckpointReferencesTest(unittest.TestCase):
    setUp = chat.ChatToolRecoveryTest.setUp
    tearDown = chat.ChatToolRecoveryTest.tearDown
    create = chat.ChatToolRecoveryTest.create
    call = chat.ChatToolRecoveryTest.call
    fixture = chat.ChatToolRecoveryTest.fixture
    tool = chat.ChatToolRecoveryTest.tool

    def test_native_checkpointer_keeps_types_and_external_reference_shaped_data(self):
        source = ExternalSource("test", "test", "授权资料", "正文",
            metadata={"$artifact_ref": {"id": "foreign", "path": [], "hash": "fake"}})
        result = ToolCallResult(self.tool("a"), "success", [source], 1, quality_status="valid")
        serde = chat_state_serializer()
        restored = serde.loads_typed(serde.dumps_typed({"value": result}))
        self.assertEqual(restored, {"value": result})

    def test_legacy_reference_remains_readable_with_direct_chat_scope(self):
        _, _, persistence = self.fixture()
        with self.sessions() as db:
            run = persistence._lock(db)
            call = self.tool("a")
            step = AgentStep(chat_run_id=run.id, sequence=1, call_id="1:a", tool_key=call.tool_key,
                arguments_json="{}", arguments_hash="test", status="succeeded")
            db.add(step)
            db.flush()
            result = ToolCallResult(call, "success", [ExternalSource("test", "test", "授权资料", "正文")], 1)
            artifact = ToolInvocationRuntime.create_artifact(db, run=run, step=step,
                content_json=codec.dumps((result, [])), artifact_type="chat_tool_result")
            step.result_json = json.dumps({"artifact_id": artifact.id})
            db.commit()
            snapshot = {channel: dict.fromkeys(names) for channel, names in CHANNEL_FIELDS.items()}
            snapshot["evidence_state"]["workflow_result"] = {"$artifact_ref": {
                "id": artifact.id, "path": ["$tuple", 0], "hash": fingerprint(codec.encode(result))}}
            self.assertEqual(LegacyChatCheckpointReader(db, run).unpack(snapshot)["workflow_result"], result)
            with self.assertRaisesRegex(InvocationRuntimeError, "无权读取"):
                LegacyChatCheckpointReader(db, SimpleNamespace(id="other", user_id="u")).unpack(snapshot)
            step.result_json = "{}"
            db.commit()
            with self.assertRaisesRegex(InvocationRuntimeError, "提交记录"):
                LegacyChatCheckpointReader(db, run).unpack(snapshot)
            step.result_json = json.dumps({"artifact_id": artifact.id})
            artifact.content_json = codec.dumps((result, ["篡改内容"]))
            db.commit()
            with self.assertRaisesRegex(InvocationRuntimeError, "校验失败"):
                LegacyChatCheckpointReader(db, run).unpack(snapshot)
