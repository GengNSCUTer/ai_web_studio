"""普通 Chat 流式验收。默认全程离线，显式付费时也只发两次内置合成请求。"""

import argparse
import asyncio
from contextlib import nullcontext
import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from sqlalchemy import select

if __name__ == "__main__":
    root = Path(__file__).resolve().parents[1]
    sys.path[:0] = [str(root), str(root / "backend")]

from app.models.chat_run import ChatRun, ChatRunEvent
from app.models.message import Message
from app.models.observability import ChatRuntimeMetric
from app.models.user import User
from app.schemas.message import ChatStreamRequest
from app.services.chat_run_service import ChatRunService
from app.services.chat_run_worker import ChatRunWorker
from app.services.evidence_sufficiency import assess_evidence_sufficiency
from app.services.external_context_service import ExternalContextService
from app.services.prompt_builder_service import ContextPromptBuilder
from app.services.tools.schemas import ExternalContextResult, ToolTraceEvent
from scripts.evaluate_followup_deepseek import OfficialFlash, cost_range
from scripts.followup_experiment import OWNER, isolated_workspace

PLAIN = "请只输出阿拉伯数字。七加五等于多少？"
BOX = "根据红盒清点记录，红盒里一共有多少枚棋子？请只输出阿拉伯数字。"
INVENTORY = "红盒清点记录：蓝棋 9 枚，白棋 8 枚。"


def expected_messages(recovery):
    """以固定材料重建可发送的完整内容，不允许混入其他上下文。"""
    query = BOX if recovery else PLAIN
    builder = ContextPromptBuilder()
    prompt = builder.build_chat_messages(
        messages=[SimpleNamespace(id="mock", role="user", content=query)], system_prompt=None,
        memory_context=None, context_summary=None, summary_boundary_message_id=None, attachment_context=None,
        external_context=INVENTORY if recovery else None, provider_type="openai-compatible",
        evidence_guidance=assess_evidence_sufficiency(query=query, sources=[]).guidance)
    return [builder._strip_internal_fields(message) for message in prompt.messages]


async def inventory_tool(*_, **kwargs):
    if kwargs["query"] != BOX:
        raise RuntimeError("模拟工具只接受固定问题")
    event = ToolTraceEvent("tool_call_end", dict(tool_key="count_box", call_id="count", status="success"))
    return ExternalContextResult(INVENTORY, [], [], {}, {}, tool_events=[event])


def simulated_stream(answer):
    base = dict(id="fixture", model=OfficialFlash.model, object="chat.completion.chunk", created=1)
    output = int(bool(answer))
    chunk = dict(base, choices=[dict(index=0, delta=dict(content=answer), finish_reason="stop")])
    usage = dict(base, choices=[], usage=dict(prompt_tokens=11, completion_tokens=output,
                                             total_tokens=11 + output, prompt_cache_hit_tokens=0))
    body = "".join("data: " + json.dumps(v) + "\n\n" for v in (chunk, usage)) + "data: [DONE]\n\n"
    return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body.encode())


class ChatProbe(OfficialFlash):
    def __init__(self, key, recovery):
        super().__init__(key, limit=2 if recovery else 1)
        self.messages = expected_messages(recovery)

    async def _authorize(self, request):
        body = json.loads(request.content)
        fields = {"max_tokens", "messages", "model", "stream", "stream_options", "temperature", "thinking", "top_p"}
        if set(body) != fields or body["messages"] != self.messages or len(request.content) > 7400:
            raise RuntimeError("请求超出合成聊天范围")
        await super()._authorize(request)
        request.extensions["probe"] = self

    async def stream_chat_events(self, **options):
        self.verify(options)
        async for event in super().stream_chat_events(**options):
            if event.type == "provider_usage":
                self.calls[-1].update({k: event.data.get(k) for k in
                                       ("input_tokens", "cached_input_tokens", "output_tokens")})
            yield event


async def check(recovery, key=None):
    probe = ChatProbe(key if key is not None else "mock", recovery)
    send = httpx.AsyncHTTPTransport.handle_async_request
    expected = "17" if recovery else "12"

    async def route(transport, request):
        if request.extensions.pop("probe", None) is not probe:
            raise RuntimeError("阻止评测之外的请求")
        if recovery and len(probe.calls) == 1:
            return simulated_stream("")
        if key is None:
            return simulated_stream(expected)
        return await send(transport, request)

    tool = patch.object(ExternalContextService, "build_context", autospec=True, side_effect=inventory_tool)
    with isolated_workspace(probe) as sessions:
        with sessions() as db:
            run_id = ChatRunService(db).create(user=db.get(User, OWNER), request_id="probe",
                payload=ChatStreamRequest(content=BOX if recovery else PLAIN)).id
        worker = ChatRunWorker(session_factory=sessions, provider_factory=lambda: probe)
        transport = patch.object(httpx.AsyncHTTPTransport, "handle_async_request", route)
        with transport, (tool if recovery else nullcontext()) as stub:
            if not await worker.run_once():
                raise RuntimeError("未领取合成请求")
        with sessions() as db:
            run = db.get(ChatRun, run_id)
            message = db.get(Message, run.assistant_message_id)
            events = [json.loads(v) for v in db.scalars(select(ChatRunEvent.event_json)
                      .filter_by(run_id=run_id).order_by(ChatRunEvent.sequence))]
            stats = json.loads(db.scalar(select(ChatRuntimeMetric.stats_json)
                               .filter_by(assistant_message_id=run.assistant_message_id)) or "{}")
        kinds = [e["type"] for e in events]
        streamed = "".join(e["text"] for e in events if e["type"] == "answer_delta")
        retries = int(recovery)
        attempts = [(e.get("reason"), e.get("attempt")) for e in events if e["type"] == "provider_retry"]
        expected_retries = [("empty_response", 2)] if recovery else []
        tool_calls = stub.call_count if stub else 0
        if (probe.failure or run.status != "succeeded" or message.status != "done"
                or not streamed.strip() or streamed != run.content or streamed != message.content
                or run.model_attempts != len(probe.calls) or run.model_attempts != retries + 1
                or tool_calls != retries or kinds.count("tool_call_end") != retries
                or kinds.count("done") != 1 or kinds.count("provider_finish") != 1
                or attempts != expected_retries or stats.get("provider_finish_reason") != "stop"
                or kinds.count("provider_usage") != len(probe.calls)
                or int(stats.get("provider_empty_retries", 0)) != retries
                or any(stats.get("provider_" + k) != sum(c[k] for c in probe.calls)
                       for k in ("input_tokens", "output_tokens"))):
            raise RuntimeError("聊天结算、重试、工具或用量核对失败")
        return dict(recovery=recovery, model_attempts=run.model_attempts, tool_calls=tool_calls,
                    injected=retries, retries=len(attempts),
                    answer_matches=streamed.strip() == expected, usage=probe.calls[-1] if key else None)


async def evaluate(key=None):
    rows = [await check(recovery, key) for recovery in (False, True)]
    paid = [r["usage"] for r in rows if r["usage"]]
    return dict(rows=rows, requests=len(paid), estimated_cny=cost_range(paid) if paid else None)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--deepseek", action="store_true", help="显式确认调用官方付费接口")
    args = parser.parse_args()
    try:
        report = asyncio.run(evaluate(os.environ["DEEPSEEK_API_KEY"] if args.deepseek else None))
    except Exception as exc:
        raise SystemExit(f"聊天诊断失败，异常类型为 {type(exc).__name__}") from None
    print(json.dumps(report, ensure_ascii=False))
    if not all(row["answer_matches"] for row in report["rows"]):
        raise SystemExit("合成问题回答不符合预期")
