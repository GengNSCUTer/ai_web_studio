"""规划和绑定共享的参数边界，使用真实 Schema 校验与脱敏反馈。"""

import json
from types import SimpleNamespace
import unittest

from app.services.tokenizer_service import TokenizerEstimator
from app.services.tools.agent_planning import _messages, _plan_correction
from app.services.tools.bindings import ToolResultBindingResolver, ToolResultBindingError
from app.services.tools.schemas import ExternalSource, PlannedToolCall, ToolDefinition, ToolResultBinding
from app.services.tools.validation import ToolSchemaValidator, ToolSchemaValidationError


def definition(schema, required=True):
    return ToolDefinition("test.lookup", "test", "lookup", "查询", "测试",
        input_schema={"type": "object", "properties": {"value": schema},
                      "required": ["value"] if required else [], "additionalProperties": False})


class ValidationTests(unittest.TestCase):
    def validate(self, schema, value, required=True):
        return ToolSchemaValidator().validate(definition=definition(schema, required), arguments={"value": value})

    def test_reject_instead_of_changing_values(self):
        for schema, values in [
            (dict(type="integer", minimum=1, maximum=5), [0, 6, 1.7, True, "4.1", "4_0"]),
            (dict(type="string"), [None, ["a", "b"], {"a": 1}, False, 1]),
            (dict(type="number"), [True, float("inf"), float("nan")]),
            (dict(type="string", enum=["a", "b"], default="a"), ["c", " b "]),
            (dict(type="array", items={"type": "string"}), ["a|b", [1], [None], [{"a": 1}]]),
            (dict(type="object"), [{"values": [float("-inf")]}]),
        ]:
            for value in values:
                with self.subTest(value=value), self.assertRaises(ToolSchemaValidationError):
                    self.validate(schema, value)

    def test_preserve_legal_arguments(self):
        for schema, value in [
            ({"type": ["null", "string"]}, None), ({"type": "null"}, None),
            ({"type": "array"}, []), ({"type": "string"}, "  abc  "),
            ({"type": "array", "items": {"type": "string"}}, ["", " b "]),
            ({"type": "string", "x-preserve-whitespace": True}, ""),
        ]:
            self.assertEqual(self.validate(schema, value), {"value": value})
        self.assertEqual(self.validate({"type": "string"}, None, required=False), {})
        self.assertEqual(self.validate({"type": ["null", "string"]}, None, required=False), {"value": None})
        for value in ("3", 3.0):
            self.assertIs(type(self.validate(dict(type="integer"), value)["value"]), int)

    def test_binding_requires_valid_final_value(self):
        tool = definition(dict(type="integer", maximum=5))
        binding = ToolResultBinding("src", "/sources/0/metadata/raw/value", "value")
        call = PlannedToolCall("dst", tool.tool_key, "test", "lookup", "测试", 1, "",
                               depends_on=["src"], result_bindings=[binding])
        resolver = ToolResultBindingResolver()
        for value in (1.5, 6, True):
            source = ExternalSource("lookup", "test", "结果", "", metadata={"raw": {"value": value}})
            with self.assertRaises(ToolResultBindingError):
                resolver.resolve(call=call, sources_by_call_id={"src": [source]}, definition=tool)

    def test_correction_never_uses_raw_error_or_undisclosed_fields(self):
        tool = definition(dict(type="integer"))
        candidates = [dict(tool_key=tool.tool_key, input_schema=tool.input_schema)]
        event = dict(tool_key=tool.tool_key, validation_category="missing", validation_fields=["value"],
                     error="原始私有内容", raw_arguments={"value": "隐藏信息"})
        correction = _plan_correction([event], candidates)
        self.assertIn("缺少必填参数：value", correction)
        self.assertIn("clarify", correction)
        self.assertNotIn("私有", correction)
        self.assertNotIn("隐藏", correction)
        event["validation_fields"] = ["private"]
        self.assertNotIn("private", _plan_correction([event], candidates))
        self.assertNotIn(tool.tool_key, _plan_correction([event], []))


class StatefulPromptTests(unittest.TestCase):
    def test_example_only_mentions_disclosed_workspace_listing(self):
        context = SimpleNamespace(query="What tradeoffs does notes.txt highlight?",
                                  skill_context=None, recent_messages=[])
        for name in ("plugin.open", "workspace.files.list", "workspace.files.read", "workspace.files.search"):
            tools = [dict(tool_key=name, description="查看内容", read_only=True, input_schema={"type": "object"})]
            messages, _, _ = _messages(dict(agent_state={}), context, tools, dict(observations=[]),
                                        TokenizerEstimator(model_name="test"), 4096, "")
            self.assertEqual("workspace.files.list" in messages[0]["content"], name == "workspace.files.list")
            self.assertEqual("file_candidates" in json.loads(messages[1]["content"]), name != "plugin.open")
            self.assertEqual("声明 resource" in messages[0]["content"], name != "plugin.open")

    def test_prefix_order_and_compaction(self):
        history = [dict(role="user", content="old-request"), dict(role="assistant", content="old-receipt")]
        tools = [dict(tool_key="test.record", description="记录", read_only=False, input_schema={"type": "object"})]
        state = dict(agent_state={})
        context = SimpleNamespace(query="current-request", skill_context=None, recent_messages=history)
        tokenizer = TokenizerEstimator(model_name="test")
        records = [dict(ref=2, excerpt="receipt-two"), dict(ref=1, excerpt="receipt-one")]

        def render(rows, limit=4096):
            messages, size, _ = _messages(state, context, tools, dict(observations=rows), tokenizer, limit, "")
            self.assertLessEqual(size, limit)
            return messages[1]["content"], size

        before, _ = render([])
        after, size = render(records)
        self.assertTrue(after.startswith(before.split('"execution":')[0]))
        data = json.loads(after)
        self.assertLess(list(data).index("history"), list(data).index("task"))
        self.assertLess(list(data).index("task"), list(data).index("execution"))
        self.assertLess(after.index("receipt-one"), after.index("receipt-two"))
        for value in ("old-request", "old-receipt", "current-request", "receipt-one", "receipt-two"):
            self.assertEqual(after.count(value), 1)
        self.assertEqual(records[0]["ref"], 2)
        context.recent_messages = [dict(role="user", content="earlier" * 2000),
                                   dict(role="assistant", content="earlier-reply"), *history]
        compacted, _ = render(records, size)
        self.assertEqual(compacted, after)
