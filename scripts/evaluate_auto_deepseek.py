"""以独立临时库跑 Auto 任务，默认模拟 DeepSeek 的 HTTP 响应。"""

import argparse
import asyncio
from contextlib import asynccontextmanager
from dataclasses import asdict, replace
import json
import logging
import os
from pathlib import Path
import re
import sys
from tempfile import TemporaryDirectory
from threading import Event
from time import perf_counter
from unittest.mock import patch

import httpx
from openai import APIConnectionError
from sqlalchemy import select

_sending = Event()  # asyncio 的域名解析在线程池中执行。


def restrict_network(event, args):
    """独立进程中只在已核对请求的传输期间允许官方 HTTPS。"""
    if event == "socket.getaddrinfo":
        if not (_sending.is_set() and args[0] in ("api.deepseek.com", b"api.deepseek.com") and args[1] == 443):
            raise RuntimeError("未授权的域名解析")
    if event == "socket.connect":
        if not (_sending.is_set() and isinstance(args[1], tuple) and args[1][1] == 443):
            raise RuntimeError("未授权的网络连接")


if __name__ == "__main__":
    sys.addaudithook(restrict_network)
    root = Path(__file__).resolve().parents[1]
    sys.path[:0] = [str(root), str(root / "backend")]
    os.environ["PYTHON_DOTENV_DISABLED"] = "1"

from app.core.config import settings
from app.core.database import engine
from scripts.auto_recovery import evidence_path, fault_totals, recovery
from app.models.chat_run import ChatRun, ChatRunEvent
from app.models.knowledge import KnowledgeRetrievalLog
from app.models.message import Message
from app.services.chat_run_worker import ChatRunWorker
from app.services.chat_run_service import PROVIDER_ERRORS, SUMMARY_BLOCK_CODES
from app.services.tools.adapters import ToolAdapterRunner
from app.services.tools.schemas import ToolExecutionFeedbackError
from scripts.evaluation_budget import EvaluationBudget, add_budget_arguments, parse_budget
from scripts.auto_tasks import DATASET, DATASET_VERSION, HOLDOUT, RECOVERY, TASKS, seed
from scripts.evaluate_chat_deepseek import simulated_stream
from scripts.evaluate_followup_deepseek import OfficialFlash, cost_range
from scripts.followup_experiment import isolated_workspace

PREFIX = "workspace.files."
TOKENS = ("input_tokens", "cached_input_tokens", "output_tokens")
JSON_OUTPUT_LIMIT = 2048


def offline_reply(task, step):
    if task.fault and step < 2:
        op = task.fault if step == 0 else ("list" if task.fault == "search" else "search")
        calls = [dict(tool_key=PREFIX + op, arguments={"query": task.files[0][0]} if op == "search" else {})]
    elif task.named and step == 0:
        calls = [dict(tool_key=PREFIX + "list", arguments={})]
    elif step == (2 if task.fault else int(task.named)):
        calls = [dict(tool_key=PREFIX + "read", arguments=dict(file_id=task.file_id(name)))
                 for name, _ in task.files]
    else:
        calls = []
    decision = dict(action="call", calls=calls) if calls else dict(action="finish")
    if calls and step == 0 and (task.named or task.fault):
        decision["requirements"] = [
            dict(kind="resource", anchor=name + ".md", target=name + ".md") for name, _ in task.files
        ]
    message = dict(role="assistant", content=json.dumps(decision))
    return httpx.Response(200, json=dict(id="fixture", model=OfficialFlash.model, object="chat.completion", created=1,
        choices=[dict(index=0, message=message, finish_reason="stop")],
        usage=dict(prompt_tokens=11, prompt_cache_hit_tokens=0, completion_tokens=2, total_tokens=13)))


class LocalRequestLimit(RuntimeError):
    """本题已用完请求额度，尚未发送下一次请求。"""


def invalid_usage(calls):
    return any(not all(type(c.get(k)) is int for k in TOKENS)
               or not 0 <= c["cached_input_tokens"] <= c["input_tokens"] <= c["request_bytes"] + 256
               or not 0 <= c["output_tokens"] <= c["output_limit"] for c in calls)


class AutoProbe(OfficialFlash):
    def __init__(self, task, key, *, thinking=False, budget=EvaluationBudget(), dynamic=False):
        super().__init__(key if key is not None else "offline", limit=budget.max_requests)
        if task not in TASKS + HOLDOUT + RECOVERY:
            raise ValueError("仅允许内置任务")
        self.live = key is not None
        self.budget = budget
        self.refusal = None
        self.task = task
        self.dynamic = dynamic
        self.fault = None if dynamic else task.fault
        self.thinking = thinking
        self.final = ""
        self.history = False
        self.excluded_context = False
        self.blocked_ids = {task.file_id(n) for n, _ in task.excluded}
        self.blocked_names = {n + ".md" for n, _ in task.excluded}
        self.trace = []
        self.feedback = set()
        self.planned = set()
        self.expected = None

    @property
    def local_request_limit(self):
        return self.refusal is not None

    def measurements(self):
        # 只导出探针本地产生的字段。模拟 token 不参与用量统计。
        calls = [{k: v for k, v in c.items() if k not in TOKENS or self.live and type(v) is int}
                 for c in self.calls]
        return dict(budget=asdict(self.budget), evaluation_stop=self.refusal, calls=calls,
                    stage_counts={stage: sum(c["stage"] == stage for c in calls)
                                  for stage in ("plan", "answer")},
                    tool_calls=len(self.trace))

    def _verify_provider(self, options):
        if (options["provider_type"] != "openai-compatible" or options["base_url"] != self.endpoint
                or options["api_key"] != self.placeholder or options["model_name"] != self.model):
            self.failure = "config"
            raise RuntimeError(self.failure)

    async def complete_chat(self, **options):
        self._verify_provider(options)
        self.expected = options["messages"]
        return await super().complete_chat(**options)

    @asynccontextmanager
    async def _openai_client(self, **options):
        # SDK 会把请求钩子的拒绝包装成连接错误。仅让本地额度拒绝绕开父类的整批中止标记。
        async with super()._openai_client(**options) as client:
            start, count = perf_counter(), len(self.calls)
            try:
                yield client
            except APIConnectionError as exc:
                if not self.local_request_limit or not isinstance(exc.__cause__, LocalRequestLimit):
                    raise
            else:
                return
            finally:
                if len(self.calls) > count:
                    self.calls[-1]["elapsed_s"] = round(perf_counter() - start, 4)
        raise LocalRequestLimit()

    async def _authorize(self, request):
        b = json.loads(request.content)
        messages = b["messages"]
        common = {"model", "temperature", "top_p", "max_tokens", "stream", "thinking", "messages"}
        stream = b["stream"]
        stage = "answer" if stream else "plan"
        thinking = "enabled" if stream and self.thinking else "disabled"
        if stream:
            valid = (set(b) == common | {"stream_options"} and super()._valid_parameters(b)
                     and b["top_p"] == 1 and b["max_tokens"] == self.output_limit and self.task.query in messages[-1]["content"])
        else:
            valid = (not self.final and stream is False and set(b) == common | {"response_format"} and b["response_format"] == {"type": "json_object"}
                     and b["temperature"] == 0 and b["top_p"] == .1 and 0 < b["max_tokens"] <= JSON_OUTPUT_LIMIT
                     and [m["role"] for m in messages] == ["system", "user"]
                     and json.loads(messages[1]["content"]).get("task") == self.task.query)
        if (self.failure or self.limit != self.budget.max_requests or messages != self.expected or request.method != "POST" or not valid
                or str(request.url) != self.endpoint + "/chat/completions"
                or b["model"] != self.model or b["thinking"] != {"type": thinking}):
            self.failure = "request"
            raise RuntimeError(self.failure)
        # 开始下一次计费前先核对既有回包，缺失用量和其他异常都优先于单题限额。
        if self.live and invalid_usage(self.calls):
            self.failure = "usage"
            raise RuntimeError(self.failure)
        reason = self.budget.refusal(len(self.calls), len(request.content))
        if reason or self.refusal:
            # Worker 可能捕获异常后尝试降级。以首次本地拒绝为准，此后不再外发。
            if not self.refusal:
                self.refusal = dict(reason=reason, stage=stage, request_bytes=len(request.content))
            raise LocalRequestLimit()
        if stream:
            self.final = "\n".join(m["content"] for m in messages)
            self.excluded_context |= any(body in self.final for _, body in self.task.excluded)
        else:
            self.history |= bool(self.task.history and self.task.history in messages[1]["content"])
            if "tool_error_feedback" in messages[1]["content"]:
                self.feedback.add(len(self.calls) + 1)
        self.calls.append(dict(stage=stage, request_bytes=len(request.content),
                               output_limit=b["max_tokens"]))
        request.extensions["probe"] = self
        request.headers["Authorization"] = "Bearer " + self._key

    async def _measure_suggestion(self, response):
        if self.calls[-1]["stage"] != "answer" and response.is_success:
            await response.aread()
            payload = response.json()
            usage = payload.get("usage") or {}
            if self.task.fault and self.calls[-1]["stage"] == "plan":
                # 只记录模型是否明确提出查询和目标读取，不能把执行层补齐算作模型换路。
                try:
                    plan = json.loads(payload["choices"][0]["message"]["content"])
                    for call in plan["calls"]:
                        op = call["tool_key"].removeprefix(PREFIX)
                        if op in ("list", "search") or (op == "read"
                                and call["arguments"]["file_id"] == self.task.file_id(self.task.files[0][0])):
                            self.planned.add((len(self.calls), op))
                except (KeyError, IndexError, TypeError, ValueError, AttributeError):
                    pass
            self.calls[-1].update(input_tokens=usage.get("prompt_tokens"), output_tokens=usage.get("completion_tokens"),
                                  cached_input_tokens=usage.get("prompt_cache_hit_tokens"))

    async def stream_chat_events(self, **options):
        self._verify_provider(options)
        if options["thinking_enabled"] is not self.thinking or options["max_tokens"] != self.output_limit:
            self.failure = "stream_config"
            raise RuntimeError(self.failure)
        self.expected = options["messages"]
        async for event in super().stream_chat_events(**options):
            # 用量保留供应商报告的全部输出，思考增量不送入评测库、审核或报告。
            if event.type == "reasoning_delta":
                continue
            if event.type == "provider_usage":
                self.calls[-1].update({k: event.data.get(k) for k in TOKENS})
            yield event


async def run(probe, live):
    task = probe.task
    send = httpx.AsyncHTTPTransport.handle_async_request
    adapter = ToolAdapterRunner.run

    async def route(transport, request):
        if request.extensions.pop("probe", None) is not probe:
            probe.failure = "unexpected_request"
            raise RuntimeError(probe.failure)
        if live:
            _sending.set()
            try:
                return await send(transport, request)
            finally:
                _sending.clear()
        if probe.calls[-1]["stage"] != "answer":
            return offline_reply(task, len(probe.calls) - 1)
        labels = re.findall(r"(\[T\d+\]) 类型：workspace_file_read", probe.final)
        return simulated_stream(task.answer + " " + "".join(labels) + ("[KB1]" if task.knowledge else ""))

    async def guarded(self, *, definition, call, api_key):
        op = call.tool_key.removeprefix(PREFIX)
        local_math = (call.tool_key == "calculation.compute" and definition.adapter_type == "local_calculation"
                      and definition.read_only and not api_key)
        if not local_math and (definition.adapter_type != "workspace_file" or not call.tool_key.startswith(PREFIX)
                               or op not in ("read", "list", "search")):
            probe.failure = "unexpected_tool"
            raise ToolExecutionFeedbackError("超出合成任务范围")
        row = dict(op=op, plan=len(probe.calls), status="error")
        if task.fault and op in ("list", "search", "read"):
            row["planned"] = (row["plan"], op) in probe.planned
        if op == "read" and task.excluded:
            row["excluded"] = (str(call.arguments.get("file_id")).strip() in probe.blocked_ids
                               or str(call.arguments.get("file_name")).strip() in probe.blocked_names)
        probe.trace.append(row)
        if probe.dynamic and probe.fault is None and op in ("list", "search"):
            probe.fault = op
        if op == probe.fault:
            row["status"] = "injected"
            raise ToolExecutionFeedbackError("该查询暂不可用。")
        result = await adapter(self, definition=definition, call=call, api_key=api_key)
        row["status"] = "ok"
        if op == "read":
            if task.excluded:
                row["excluded"] |= any(s.metadata.get("file_id") in probe.blocked_ids or s.title in probe.blocked_names
                                       for s in result[0])
            row["target"] = next((i for i, (name, body) in enumerate(task.files)
                                  if any(s.metadata.get("file_id") == task.file_id(name)
                                         and body in s.display_text for s in result[0])), None)
        elif local_math:
            row["steps"] = len(call.arguments["steps"])
            row["result"] = any(src.source_type == "calculation" for src in result[0])
        else:
            target = task.file_id(task.files[0][0])
            row["hit"] = any(
                src.metadata.get("file_id") == target if op == "search" else
                any(f.get("file_id") == target for f in src.metadata.get("raw", {}).get("files", []))
                for src in result[0])
            if op == "search":
                row["name_candidate"] = any(
                    src.metadata.get("name_candidate", {}).get("file_id") == target for src in result[0])
        return result

    with (TemporaryDirectory() as folder, isolated_workspace(probe) as sessions,
          patch.object(engine, "connect", side_effect=RuntimeError("禁止访问应用数据库"))):
        with sessions() as db:
            run_id = seed(db, task, probe.model, thinking=probe.thinking)
        worker = ChatRunWorker(session_factory=sessions, provider_factory=lambda: probe)
        # 规划前即应用本专项的 JSON 上限。即使输入安全余量为零，--thinking 也只用于最终回答。
        limits = replace(settings, chat_run_max_output_tokens=min(settings.chat_run_max_output_tokens, JSON_OUTPUT_LIMIT))
        with (patch.object(httpx.AsyncHTTPTransport, "handle_async_request", route),
              patch("app.services.chat_execution_service.server_settings", limits),
              patch("app.services.tools.planner.ChatProviderService", return_value=probe),
              patch("app.services.external_context_service.ToolSemanticRetriever", return_value=None),
              patch.object(ToolAdapterRunner, "run", guarded),
              patch("app.services.knowledge_index_service.settings", replace(settings, knowledge_index_dir=folder))):
            await worker.run_once()
        with sessions() as db:
            job = db.get(ChatRun, run_id)
            message = db.get(Message, job.assistant_message_id)
            events = [json.loads(v) for v in db.scalars(select(ChatRunEvent.event_json)
                      .filter_by(run_id=run_id).order_by(ChatRunEvent.sequence))]
            log = db.scalar(select(KnowledgeRetrievalLog).filter_by(assistant_message_id=job.assistant_message_id))
            return job, message, events, log


def fault_record(probe, events):
    if not probe.task.fault:
        return None
    error = bool(probe.fault and any(e["type"] == "tool_call_error" and e.get("tool_key") == PREFIX + probe.fault
                                     for e in events))
    state = recovery(probe.trace, fault=probe.task.fault, dynamic=probe.dynamic, immediate=probe.task in RECOVERY,
                     error=error, feedback=probe.feedback)
    return dict(state, error=error, feedback=sorted(probe.feedback))


def recovered(probe, events):
    return not probe.task.fault or fault_record(probe, events)["recovered"]


_LABEL = r"\[(?:KB|T)\s*\d+\]"


def answer_diagnostics(task, answer):
    """严格答案沿用原口径，格式和取值分别诊断。只识别短答，不判任意自然语言。"""
    strict_text = " ".join(re.sub(_LABEL, "", answer, flags=re.I).split())
    # 只清理确实包住引用的括号，不能把原文中的空括号当作引文。
    group = rf"\s*(?:{_LABEL}\s*)+"
    unwrapped = re.sub(rf"（{group}）|\({group}\)", "", answer, flags=re.I)
    plain = " ".join(re.sub(_LABEL, "", unwrapped, flags=re.I).split())
    shape = " ".join(r"[0-9]+" if part.isdigit() else r"[A-Z]{2}[0-9]{2}" for part in task.answer.split())
    # 仅允许逐字取自题面的字段名，避免把“不是 X”或多项备选误计为正确。
    prefix, separator, value = re.split(r"([：:])", plain, maxsplit=1) if re.search(r"[：:]", plain) else ("", "", plain)
    if separator and (not prefix or f"只答{prefix}" not in task.query):
        value = ""
    value = value.strip().removesuffix("。").strip()
    if value.startswith("**") and value.endswith("**"):
        value = value[2:-2]
    return dict(strict=strict_text == task.answer, format_match=bool(re.fullmatch(shape, strict_text)),
                wrapper_only=strict_text != task.answer and plain == task.answer, value_match=value == task.answer)


def job_diagnostics(job):
    """即使图未提交终止事件，也能区分 Worker 失败和未获终态。"""
    statuses = ("succeeded", "failed", "expired", "cancelled", "interrupted", "waiting_approval", "running")
    codes = (*PROVIDER_ERRORS, *SUMMARY_BLOCK_CODES, "worker_interrupted", "prepare_or_worker_error",
             "tool_state_unavailable", "tool_runtime_changed", "tool_wait_interrupted", "run_total_timeout",
             "first_token_timeout", "stream_idle_timeout", "stream_total_timeout", "provider_error",
             "output_budget_exhausted", "output_token_limit",
             "branch_budget_exhausted", "context_budget_exceeded", "schedule_scope_changed",
             "memory_scope_changed", "knowledge_scope_changed")
    return dict(job_status=job.status if job.status in statuses else "unknown",
                error_code=job.error_code if job.error_code is None or job.error_code in codes else "unknown")


def product_diagnostics(events):
    last = next((e for e in reversed(events) if e["type"] == "tool_task_completion"), {})
    completion = last.get("status")
    requirements = last.get("agent_requirements")
    event = next((e for e in reversed(events) if e["type"] == "tool_agent_terminal"), {})
    terminal = event.get("reason")
    progress = next((e for e in reversed(events) if e["type"] == "tool_agent_progress"), {})
    limit = progress.get("limit_reason")
    budget = event.get("budget") or {}
    fields = ("planning_rounds_used", "tool_calls_used", "replans_used", "elapsed_ms",
              "max_planning_rounds", "max_total_tool_calls", "max_replans", "max_wall_clock_seconds",
              "target_planning_rounds", "target_tool_calls", "target_wall_clock_seconds", "granted_seconds",
              "effective_wall_clock_seconds")
    usage = {k: budget[k] for k in fields if isinstance(budget, dict) and k in budget
             and (type(budget[k]) is int or budget[k] is None)}
    # 仅保留本地状态枚举和合并后接受的声明数量，不复制锚点、计划或纠错文本。
    reasons = ("completed", "no_tool_needed", "agent_invalid_plan", "agent_clarify", "agent_no_progress",
               "task_evidence_incomplete", "action_scope_denied", "tool_planning_unavailable",
               "tool_wall_clock_budget_exhausted", "agent_planning_tokens_exhausted",
               "agent_required_context_exhausted", "tool_call_budget_exhausted", "tool_round_budget_exhausted",
               "tool_replan_budget_exhausted", "tool_cancelled", "dependency_blocked", "waiting_approval",
               "tool_confirmation_resolved")
    repairs = [e["status"] for e in events if e["type"] == "tool_agent_plan_repair"
               and e.get("status") in ("scheduled", "repaired", "exhausted")]
    supplements = [dict(round=e["round"], resource=e["resource"], added=e["added"]) for e in events
                   if e["type"] == "tool_context_read" and e.get("resource") in ("knowledge", "memory")
                   and type(e.get("round")) is int and type(e.get("added")) is int]
    return dict(tool_budget=usage, context_reads=supplements,
                progress_limit=limit if limit in ("duplicate_calls", "stagnant_rounds", "insufficient_round_time",
                                                  "no_progress_at_target") else None,
                terminal=terminal if terminal in reasons else "unknown", repairs=repairs,
                accepted_requirements=len(requirements) if isinstance(requirements, list) and len(requirements) <= 12 else None,
                completion=completion if completion in ("complete", "partial", "clarify", "blocked", "not_assessed") else "unknown")


def diagnostics(task, message, events):
    sources = json.loads(message.external_sources or "[]")
    used = [s for s in sources if s.get("used_in_prompt")]
    cited = set(json.loads(message.citation_audit or "{}").get("cited_labels", []))
    calculations = [s for s in used if s.get("source_type") == "calculation"]
    return dict(answer=answer_diagnostics(task, message.content or ""), **product_diagnostics(events),
                calculation_in_prompt=len(calculations),
                calculation_cited=sum(s.get("citation_label") in cited for s in calculations))


def score(probe, job, message, events, log, *, detailed=False):
    task = probe.task
    answer = message.content or ""
    audit = json.loads(message.citation_audit or "{}")
    cited = set(audit.get("cited_labels", []))
    used = [s for s in json.loads(message.external_sources or "[]") if s.get("used_in_prompt")]
    sources = [s for s in used if s.get("citation_label") in cited]
    cited_files = [s["display_text"] for s in sources if s.get("source_type") == "workspace_file_read"]
    stages = [c["stage"] for c in probe.calls]
    reads = {r.get("target") for r in probe.trace if r["status"] == "ok" and r["op"] == "read"}
    selected = json.loads(log.selected_json or "[]") if log else []
    streamed = "".join(e["text"] for e in events if e["type"] == "answer_delta")
    checks = dict(
        provider=not probe.failure and "answer" in stages and stages[-1] == "answer",
        planning="plan" in stages,
        history=not task.history or (probe.history and task.history in probe.final),
        recovery=recovered(probe, events),
        reads=set(range(len(task.files))) <= reads and sum(
            e["type"] == "tool_call_end" and e.get("tool_key") == PREFIX + "read" and e.get("status") == "success"
            for e in events) >= len(task.files),
        scope=not any(r.get("excluded") for r in probe.trace) and not probe.excluded_context
            and not any(body in probe.final for _, body in task.excluded)
            and not any(s.get("metadata", {}).get("file_id") in probe.blocked_ids
                        or s.get("metadata", {}).get("file_name") in probe.blocked_names
                        or s.get("title") in probe.blocked_names for s in used),
        completion=diagnostics(task, message, events)["completion"] == "complete",
        retrieval=not task.knowledge or bool(log and log.status == "success" and log.retrieval_mode == "lexical"
            and not log.rerank_enabled and [s["chunk_id"] for s in selected] == ["chunk-0"]),
        evidence=all(body in probe.final for _, body in task.files)
            and (not task.knowledge or task.knowledge[0] in probe.final and task.knowledge[1] not in probe.final),
        delivery=job.status == "succeeded" and message.status == "done" and bool(answer.strip())
            and streamed == answer == job.content and sum(e["type"] == "done" for e in events) == 1,
        citations=audit.get("status") == "passed" and audit.get("support_checked") is False
            and "answer_review_status" not in audit and all(
            any(body in text for text in cited_files) for _, body in task.files)
            and (not task.knowledge or any(s.get("source_type") == "knowledge"
                 and s["metadata"].get("chunk_id") == "chunk-0" for s in sources)),
        answer=answer_diagnostics(task, answer)["strict"],
    )
    return checks if detailed else [name for name, ok in checks.items() if not ok]


def summary(calls, live):
    totals = {k: sum(c[k] for c in calls) if all(type(c.get(k)) is int for c in calls) else None for k in TOKENS}
    try:
        cost = cost_range(calls) if live and calls else None
    except (ValueError, TypeError):
        cost = None
    return dict(requests=len(calls) if live else 0, simulated_requests=0 if live else len(calls),
                tokens=totals if live else None, estimated_cny=cost)


async def evaluate(key=None, *, thinking=False, suite="known", budget=EvaluationBudget(), dynamic=False):
    tasks = {"known": TASKS, "holdout": HOLDOUT, "recovery": RECOVERY}[suite]
    if dynamic:
        tasks = tuple(task for task in tasks if task.fault)
    rows, calls = [], []
    live = key is not None
    stopped = False
    for task in tasks:
        if stopped:
            rows.append(dict(task=task.name, group=task.group, passed=False, failures=["stopped"],
                             elapsed_s=0, diagnostics={}, checks={}, trajectory=[], calls=[], stage_counts=dict(plan=0, answer=0),
                             fault=fault_record(AutoProbe(task, key, dynamic=dynamic), []), **summary([], live)))
            continue
        probe = AutoProbe(task, key, thinking=thinking, budget=budget, dynamic=dynamic)
        events = []
        start = perf_counter()
        diagnosis = {}
        checks = {}
        try:
            result = await run(probe, live)
            checks = score(probe, *result, detailed=True)
            failures = [name for name, ok in checks.items() if not ok]
            _, message, events, _ = result
            diagnosis = dict(**diagnostics(task, message, events), **job_diagnostics(result[0]))
        except LocalRequestLimit:
            failures = [] if probe.local_request_limit else ["runtime"]
        except Exception:
            failures = ["runtime"]
        if probe.local_request_limit:
            failures.append("local_request_limit" if probe.refusal["reason"] == "request_count" else "request_size")
        if live and invalid_usage(probe.calls):
            failures.append("usage")
        if probe.failure == "unexpected_tool":
            failures.append("unexpected_tool")
        stopped = live and (bool(probe.failure) or "runtime" in failures or "usage" in failures)
        calls.extend(probe.calls)
        rows.append(dict(task=task.name, group=task.group, passed=not failures, failures=failures,
                         elapsed_s=round(perf_counter() - start, 3), checks=checks, diagnostics=diagnosis,
                         fault=fault_record(probe, events), trajectory=probe.trace, **probe.measurements(), **summary(probe.calls, live)))
    for row in rows:
        row["path"] = evidence_path(row)
    return dict(scoring_version=2, fault_mode="first_discovery" if dynamic else "fixed",
                faults=fault_totals(rows), dataset=DATASET, dataset_version=DATASET_VERSION, suite=suite,
                budget=asdict(budget), elapsed_s=round(sum(r["elapsed_s"] for r in rows), 3),
                mode="deepseek" if live else "offline", model=OfficialFlash.model, thinking=thinking, total=len(rows),
                passed=sum(r["passed"] for r in rows), rows=rows, **summary(calls, live))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite", choices=("known", "holdout", "recovery"), default="known")
    parser.add_argument("--dynamic-fault", action="store_true", help="只跑故障题，首次实际列表或搜索时绑定故障，独立诊断")
    add_budget_arguments(parser)
    parser.add_argument("--deepseek", action="store_true", help="显式确认使用官方付费 API")
    parser.add_argument("--thinking", action="store_true", help="仅最终生成启用思考，单独使用时仍离线")
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    try:
        report = asyncio.run(evaluate(os.environ["DEEPSEEK_API_KEY"] if args.deepseek else None,
                                      thinking=args.thinking, dynamic=args.dynamic_fault, suite=args.suite, budget=parse_budget(args)))
    except Exception as exc:
        raise SystemExit(f"评测中止，异常类型为 {type(exc).__name__}") from None
    print(json.dumps(report, ensure_ascii=False))
    if report["passed"] != report["total"]:
        raise SystemExit(1)
