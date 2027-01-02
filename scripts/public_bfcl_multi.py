"""BFCL v4 完整会话，Auto 规划和工作流驱动上游内存工具。默认回放参考调用。"""

import argparse
import asyncio
import json
import logging
import os
from collections import Counter
from dataclasses import replace
from pathlib import Path
import stat
import sys
from types import SimpleNamespace

from app.core.config import settings
from app.services.tools.action_guard import ActionScope, ToolActionGuard
from app.services.tools.adapters import ToolAdapterRunner
from app.services.tools.agent_planning import _checked_plan, prepare_observations
from app.services.tools.catalog import ToolCatalog
from app.services.tools.executor import ToolExecutor
from app.services.tools.run_policy import resolve_tool_run_policy
from app.services.tools.schemas import ExternalSource, HostAccess, ToolBusinessRejection, ToolDefinition
from app.services.tools.task_progress import settle_steps, turn_summary
from app.services.tools.validation import ToolSchemaValidationError
from app.services.tools.workflow import ToolRunCallLedger, ToolWorkflowService
from scripts.evaluate_planner_deepseek import LLMToolPlanner
from scripts.public_bfcl import (
    AgentDecisionInput, PlannerRuntime, Probe, ProviderOutputLimit, REV, ROOT, TOK, WINDOW, _messages, _validate,
)
from scripts.public_bfcl_report import READS, WRITES, flow_diagnostics, outcome_passed, outcome_summary, summarize
from scripts.public_bfcl_world import World, dataset, execution_results, grade, key, schema, sensitive, turns

LIMIT = 4
POLICY = resolve_tool_run_policy("auto")
RUNTIME = PlannerRuntime("openai-compatible", Probe.endpoint, None, Probe.model, WINDOW, Probe.output_limit)
PROJECTION = dict(version="evidence_projection_v1", mode="bounded_excerpt", allowed_source_types=["bfcl"],
                  fact_paths={}, content_paths=["/metadata/raw/receipt"], max_sources=8,
                  max_chars_per_source=800, max_total_chars=6400)


class ThinkingProbe(Probe):
    thinking_enabled = True
    output_limit = 4096


def receipt(event):
    if event.failed:
        return json.dumps(dict(tool=key(event.name), status="failed"))
    return json.dumps(dict(tool=key(event.name), arguments=event.args, result=event.response), ensure_ascii=False)


class ObservedLedger(ToolRunCallLedger):
    """只核对工作流是否实际把某次调用记成变更回执。每次决策的调用 ID 都可重新使用。"""

    def __init__(self):
        super().__init__()
        self.receipts = set()

    def record(self, outcome, **kwargs):
        visible = {outcome.tool_key}
        before = len(self.returned_writes(visible))
        super().record(outcome, **kwargs)
        if len(self.returned_writes(visible)) > before:
            self.receipts.add(outcome.call_id)


class Turn:
    def __init__(self, query, history, docs, world, *, previous_task=None, runtime=RUNTIME):
        self.runtime = runtime
        self.previous_task = previous_task
        self.world = world
        self.events = []
        self.markers = []
        self.snapshots = []
        self.dispatched = {}
        self.correction = ""
        self.rejections = []
        self.names = {key(name): name for name in docs}
        if settings.trusted_tool_plugins.strip() or not docs.keys() <= world.methods.keys():
            raise ValueError("只允许内置模拟工具")
        registry = ToolCatalog()
        runner = ToolAdapterRunner()
        definitions = [ToolDefinition(key(name), "bfcl", "bfcl", name, doc["description"],
            input_schema=schema(doc), adapter_type="bfcl", adapter={"auth_type": "none"},
            evidence_projection=PROJECTION) for name, doc in docs.items()]
        # LOCAL_READ 仅描述宿主访问。模型看到的是模拟世界中的读写属性。
        runner.register_many(registry, definitions, self.handle, access=HostAccess.LOCAL_READ)
        self.tools = [dict(tool_key=d.tool_key, description=d.description + (
                               " 仅查询模拟状态。" if d.display_name in READS else
                               " 仅在本题模拟世界内改变状态，不涉及真实资源。"),
                           input_schema=registry.planner_schema(d), read_only=d.display_name in READS)
                      for d in definitions]
        self.planner = LLMToolPlanner(catalog=registry)
        self.executor = ToolExecutor(catalog=registry, adapter_runner=runner)
        self.executor.action_guard = ToolActionGuard(ActionScope(query, frozenset(self.names), allow_external=False))
        self.workflow = ToolWorkflowService(executor=self.executor, registry=registry,
                                            max_tool_calls=POLICY.max_calls_per_plan)
        self.context = SimpleNamespace(query=query, recent_messages=history, skill_context=None,
                                      service=SimpleNamespace(registry=registry, run_policy=POLICY))
        self.state = dict(agent_state={}, routed_query=query, sources=[], observations=[], round_index=0,
                          call_ledger=ObservedLedger())

    async def handle(self, *, definition, call, api_key):
        if api_key is not None or definition.tool_key not in self.names:
            raise RuntimeError("调用越界")
        before = self.world.snapshot()
        event = self.world.invoke(self.names[call.tool_key], call.arguments)
        self.events.append(event)
        if event.failed:
            # 仅此串行内存模拟器可核对完整业务状态，部分写入或内部异常均不能承诺未生效。
            raise ToolBusinessRejection(no_effect=not event.caught_exception and self.world.snapshot() == before)
        text = receipt(event)
        raw = dict(event.response or {}, receipt=text)
        return [ExternalSource("bfcl", "bfcl", call.tool_key, text, metadata={"raw": raw})], {}

    def messages(self):
        self.state["round_index"] += 1
        observation = prepare_observations(self.state, self.context)
        if any(not e.failed for e in self.events) and not any(o.get("excerpt") for o in observation["observations"]):
            raise RuntimeError("模拟回执未投影")
        # 仅在当前决策保留公开模拟器的纠错说明。它不是证据、授权或跨轮历史。
        for index in self.dispatched.values():
            event = self.events[index]
            if not event.failed:
                continue
            if not any(f.get("tool_key") == key(event.name) and f.get("outcome") == "failed"
                       for f in observation["recent_feedback"]):
                raise RuntimeError("模拟失败未投影")
            error = event.response["error"]
            if event.caught_exception or type(error) not in (str, int) or sensitive(error):
                continue
            text = str(error)
            for value in event.args.values():
                for arg in value if isinstance(value, list) else [value]:
                    if isinstance(arg, str) and arg:
                        text = text.replace(arg, "…")
            observation["recent_feedback"].append(dict(source_type="tool_error_feedback", tool_key=key(event.name),
                untrusted=True, display_text=text[:PROJECTION["max_chars_per_source"]]))
        limit = WINDOW - self.runtime.max_output_tokens
        messages, size, _ = _messages(self.state, self.context, self.tools, observation, TOK, limit, self.correction,
                                      runtime=self.runtime,
                                      previous_task=self.previous_task if self.state["round_index"] == 1 else None)
        payload = json.loads(messages[1]["content"])
        if size > limit or payload["tools"] != self.tools or payload["task"] != self.context.query:
            raise RuntimeError("题面或工具缺失")
        if self.context.recent_messages and not payload.get("history"):
            raise RuntimeError("上一轮被截断")
        return messages

    async def _execute(self, call):
        # 模拟器串行运行。只记录到达模拟器的调用，不把被拦截的计划当作执行。
        index = len(self.events)
        try:
            return await self.executor.execute(call)
        finally:
            if len(self.events) > index:
                self.dispatched[call.call_id] = index
                self.snapshots.append(self.world.snapshot())

    def _observe(self, outcomes):
        # 与 actual 等序。实参、状态快照、调用 ID 和错误文本都不进入报告。
        by_id = {o.call_id: o for o in outcomes}
        for call_id, index in self.dispatched.items():
            event = self.events[index]
            marker = {}
            for previous in range(index - 1, -1, -1):
                prior = self.events[previous]
                if event.name == prior.name and event.args == prior.args:
                    marker.update(repeat_of=previous + 1, changed=self.snapshots[previous] != self.snapshots[index - 1])
                    break
            if event.failed:
                outcome = by_id[call_id]
                children = [o for o in outcomes if call_id in o.depends_on]
                marker["error"] = dict(succeeded=outcome.execution_status == "succeeded",
                    receipt=call_id in self.state["call_ledger"].receipts, unlocks=outcome.unlocks_strict_dependents,
                    dependents=len(children), executed=sum(o.call_id in self.dispatched for o in children),
                    blocked=sum(o.is_dependency_blocked for o in children))
            self.markers.append(marker)

    async def step(self, raw, issues):
        try:
            data = _validate(raw, AgentDecisionInput)
            plan = _checked_plan(self.planner, data, set(self.names), self.tools, self.state, self.context)
        except ValueError as exc:
            reason, correction = "invalid_plan", "请只输出一个完整的决策 JSON。"
            if isinstance(exc, ToolSchemaValidationError):
                correction = str(exc)
                reason = ("illegal_tool" if any(c.tool_key not in self.names for c in data.calls)
                          else "invalid_arguments_or_dependency")
            self.rejections.append(reason)
            if self.correction:
                issues.add(reason)
                return "invalid"
            self.correction = correction
            return "repair"
        self.correction = ""
        self.state["agent_state"].update(focus=data.focus, refs=data.refs)
        if plan.calls:
            self.dispatched.clear()
            self.state["call_ledger"].receipts.clear()
            options = dict(plan=plan, query=self.context.query, call_ledger=self.state["call_ledger"])
            wave = self.workflow.start_round(**options, max_parallel_calls=1)
            while wave["pending"]:
                await self.workflow.run_wave(wave, **options, deadline=None,
                                             dispatch=lambda call: lambda: self._execute(call))
            result = self.workflow.finish_round(wave, plan)
            self._observe(result.step_outcomes)
            self.state["sources"].extend(result.sources)
            settle_steps(self.state["agent_state"], result.step_outcomes, calls=plan.calls,
                         write_keys=plan.agent_write_keys, sources=self.state["sources"],
                         incoming=result.sources, events=result.events,
                         resolve=self.context.service.registry.get_or_none)
            self.state["observations"].extend(
                f.to_planner_observation(round_index=self.state["round_index"]) for f in result.feedback)
            self.state["agent_state"]["recent_call_ids"] = [c.call_id for c in plan.calls]
            for outcome in result.step_outcomes:
                if outcome.execution_status != "succeeded":
                    issues.add(outcome.error_category or "execution_failure")
        return data.action


def replay(calls):
    """仅供离线自检，通过同一计划入口逐条回放参考调用。"""
    if calls:
        for start in range(0, len(calls), POLICY.max_calls_per_plan):
            yield json.dumps(dict(action="call", calls=[dict(tool_key=key(n), arguments=a)
                             for n, a in calls[start:start + POLICY.max_calls_per_plan]]))
    yield json.dumps(dict(action="finish"))


async def conversation(case, provider=None, *, runtime=RUNTIME):
    meta, item, docs, gold = case
    world, reference = World(item), World(item)
    history, scores = [], []
    cumulative = Counter()
    previous = None
    for (query, visible), answers in zip(turns(item, docs), gold, strict=True):
        turn = Turn(query, history, visible, world, previous_task=previous, runtime=runtime)
        issues = set()
        steps = []
        if provider is None:
            script = replay([reference.parse(c) for c in answers])
        for _ in range(LIMIT):
            messages = turn.messages()
            start = len(turn.markers)
            try:
                raw = next(script) if provider is None else await provider.ask(messages)
            except ProviderOutputLimit:
                action = "truncated"
                issues.add(action)
            else:
                action = await turn.step(raw, issues)
            steps.append(dict(action=action, events=turn.markers[start:]))
            if action not in ("call", "inspect", "discover", "repair"):
                break
        # 相邻用户轮只传实际决策和工作流状态。耗尽预算或无效输出不能作为已结束的任务。
        previous = (turn_summary(turn.state["agent_state"], action, turn.tools)
                    if action in ("finish", "clarify") else None)
        history.extend([dict(role="user", content=query),
                        dict(role="assistant", content="\n".join([*(receipt(e) for e in turn.events), action]))])
        expected = [reference.invoke(*reference.parse(c)) for c in answers]
        if any(e.failed or sensitive(e.response) for e in expected):
            raise ValueError("参考调用失败")
        result = grade(turn.events, expected, world.snapshot() == reference.snapshot(), action, issues)
        # 补充口径单列。各轮独立比对到当前为止的响应重数，不消耗往轮的匹配。
        cumulative.update(execution_results(turn.events))
        state_ok = world.same_public_state(reference)
        responses_ok = execution_results(expected) <= cumulative
        result["outcome"] = dict(public_state_ok=state_ok, responses_ok=responses_ok,
                                 passed=outcome_passed(result, state_ok, responses_ok))
        # 只留下同轮同参重复写的工具名，不保留实参。失败、重试也按实际调用计。
        same_write = [e.name for e, marker in zip(turn.events, turn.markers, strict=True)
                      if e.name in WRITES and "repeat_of" in marker]
        scores.append(dict(result, rejected=turn.rejections, rounds=turn.state["round_index"],
                           same_write=same_write, steps=steps))
    return dict(meta, passed=all(s["passed"] for s in scores), scores=scores)


async def run(cases, provider, output, *, files_only=False, thinking=False):
    runtime = replace(RUNTIME, thinking_enabled=True, max_output_tokens=ThinkingProbe.output_limit) if thinking else RUNTIME
    if provider and (provider.thinking_enabled != thinking or provider.output_limit != runtime.max_output_tokens):
        raise ValueError("规划窗口与请求模式不符")
    rows = []
    if provider:
        output.touch(exist_ok=False)
    for case in cases:
        row = await conversation(case, provider, runtime=runtime)
        rows.append(row)
        if provider is None:
            if not row["passed"]:
                raise RuntimeError(row)
            continue
        if provider.failure or len(provider.calls) != sum(t["rounds"] for r in rows for t in r["scores"]):
            raise RuntimeError("请求计数异常")
        usage = {}
        for k in ("input_tokens", "output_tokens", "cached_input_tokens"):
            values = [c.get(k) for c in provider.calls]
            if not all(type(v) is int and v >= 0 for v in values):
                raise RuntimeError("缺少用量")
            usage[k] = sum(values)
        report = dict(benchmark="BFCL_v4_multi_turn", revision=REV, model=provider.model,
                      implementation="workspace_scope" if files_only else "working_tree",
                      requests=len(provider.calls), usage=usage, max_tokens=provider.output_limit,
                      max_rounds=LIMIT, summary=summarize(rows), diagnostics=flow_diagnostics(rows),
                      outcome_summary=outcome_summary(rows), rows=rows)
        if thinking:
            report.update(thinking=True, reasoning_effort="low")
        temp = output.with_suffix(".tmp")
        temp.write_text(json.dumps(report, indent=2) + "\n")
        temp.replace(output)
    print(summarize(rows))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache", type=Path, default=ROOT / ".runtime/public-bfcl-multi")
    parser.add_argument("--files-only", action="store_true", help="仅对照文件域完整会话，独立记录结果")
    parser.add_argument("--thinking", action="store_true", help="启用低强度思考，输出预留 4096 token（含思考）")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--download", action="store_true")
    mode.add_argument("--deepseek-fd", type=int)
    args = parser.parse_args()
    cache = args.cache.resolve()
    if not cache.is_relative_to(ROOT / ".runtime"):
        raise ValueError("需要独立运行目录")
    cache.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not args.download:
        from scripts.evaluate_auto_deepseek import restrict_network
        sys.addaudithook(restrict_network)
    cases = list(dataset(cache, args.download))
    if args.files_only:
        cases = [case for case in cases if case[0]["domain"] == "GorillaFileSystem"]
    asyncio.run(run(cases, None, None, thinking=args.thinking))
    fd = args.deepseek_fd
    if fd is not None:
        if fd <= 2 or not stat.S_ISFIFO(os.fstat(fd).st_mode) or os.getenv("APP_ENV") != "test":
            raise ValueError("需要测试环境和匿名管道")
        with os.fdopen(fd, "rb") as pipe:
            probe = ThinkingProbe if args.thinking else Probe
            provider = probe(pipe.read(2048).decode("ascii"), limit=LIMIT * sum(c[0]["turns"] for c in cases))
        name = "files" if args.files_only else "result"
        output = cache / (name + ("_thinking.json" if args.thinking else ".json"))
        asyncio.run(run(cases, provider, output, files_only=args.files_only, thinking=args.thinking))


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    try:
        main()
    except Exception as exc:
        raise SystemExit(f"BFCL 多轮中止（{type(exc).__name__}）") from None
