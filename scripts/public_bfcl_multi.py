"""BFCL v4 完整会话，Auto 规划和工作流驱动上游内存工具。默认回放参考调用。"""

import argparse
import asyncio
import json
import logging
import os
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
from app.services.tools.schemas import ExternalSource, HostAccess, ToolDefinition
from app.services.tools.validation import ToolSchemaValidationError
from app.services.tools.workflow import ToolRunCallLedger, ToolWorkflowService
from scripts.evaluate_planner_deepseek import LLMToolPlanner
from scripts.public_bfcl import (
    AgentDecisionInput, PlannerRuntime, Probe, ProviderOutputLimit, REV, ROOT, TOK, WINDOW, _messages, _validate,
)
from scripts.public_bfcl_report import READS, WRITES, summarize
from scripts.public_bfcl_world import World, dataset, grade, key, schema, sensitive, turns

LIMIT = 4
POLICY = resolve_tool_run_policy("auto")
RUNTIME = PlannerRuntime("openai-compatible", Probe.endpoint, None, Probe.model, WINDOW, Probe.output_limit)
PROJECTION = dict(version="evidence_projection_v1", mode="bounded_excerpt", allowed_source_types=["bfcl"],
                  fact_paths={}, content_paths=["/metadata/raw/receipt"], max_sources=8,
                  max_chars_per_source=800, max_total_chars=6400)


def receipt(event):
    return json.dumps(dict(tool=key(event.name), arguments=event.args, result=event.response), ensure_ascii=False)


class Turn:
    def __init__(self, query, history, docs, world):
        self.world = world
        self.events = []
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
                          call_ledger=ToolRunCallLedger())

    async def handle(self, *, definition, call, api_key):
        if api_key is not None or definition.tool_key not in self.names:
            raise RuntimeError("调用越界")
        event = self.world.invoke(self.names[call.tool_key], call.arguments)
        self.events.append(event)
        text = receipt(event)
        raw = dict(event.response or {}, receipt=text)
        return [ExternalSource("bfcl", "bfcl", call.tool_key, text, metadata={"raw": raw})], {}

    def messages(self):
        self.state["round_index"] += 1
        observation = prepare_observations(self.state, self.context)
        if self.events and not any(o.get("excerpt") for o in observation["observations"]):
            raise RuntimeError("模拟回执未投影")
        limit = WINDOW - Probe.output_limit
        messages, size, _ = _messages(self.state, self.context, self.tools, observation, TOK, limit, self.correction,
                                      runtime=RUNTIME)
        payload = json.loads(messages[1]["content"])
        if size > limit or payload["tools"] != self.tools or payload["task"] != self.context.query:
            raise RuntimeError("题面或工具缺失")
        if self.context.recent_messages and not payload.get("history"):
            raise RuntimeError("上一轮被截断")
        return messages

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
            options = dict(plan=plan, query=self.context.query, call_ledger=self.state["call_ledger"])
            wave = self.workflow.start_round(**options, max_parallel_calls=1)
            while wave["pending"]:
                await self.workflow.run_wave(wave, **options, deadline=None,
                                             dispatch=lambda call: lambda: self.executor.execute(call))
            result = self.workflow.finish_round(wave, plan)
            self.state["sources"].extend(result.sources)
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


async def conversation(case, provider=None):
    meta, item, docs, gold = case
    world, reference = World(item), World(item)
    history, scores = [], []
    for (query, visible), answers in zip(turns(item, docs), gold, strict=True):
        turn = Turn(query, history, visible, world)
        issues = set()
        if provider is None:
            script = replay([reference.parse(c) for c in answers])
        for _ in range(LIMIT):
            messages = turn.messages()
            try:
                raw = next(script) if provider is None else await provider.ask(messages)
            except ProviderOutputLimit:
                action = "truncated"
                issues.add(action)
                break
            action = await turn.step(raw, issues)
            if action not in ("call", "inspect", "discover", "repair"):
                break
        history.extend([dict(role="user", content=query),
                        dict(role="assistant", content="\n".join([*(receipt(e) for e in turn.events), action]))])
        expected = [reference.invoke(*reference.parse(c)) for c in answers]
        if any(e.failed or sensitive(e.response) for e in expected):
            raise ValueError("参考调用失败")
        result = grade(turn.events, expected, world.snapshot() == reference.snapshot(), action, issues)
        # 只留下同轮同参重复写的工具名，不保留实参。失败、重试也按实际调用计。
        same_write = [e.name for i, e in enumerate(turn.events) if e.name in WRITES
                      and any(prev.name == e.name and prev.args == e.args for prev in turn.events[:i])]
        scores.append(dict(result, rejected=turn.rejections, rounds=turn.state["round_index"], same_write=same_write))
    return dict(meta, passed=all(s["passed"] for s in scores), scores=scores)


async def run(cases, provider, output, *, files_only=False):
    rows = []
    if provider:
        output.touch(exist_ok=False)
    for case in cases:
        row = await conversation(case, provider)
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
                      max_rounds=LIMIT, summary=summarize(rows), rows=rows)
        temp = output.with_suffix(".tmp")
        temp.write_text(json.dumps(report, indent=2) + "\n")
        temp.replace(output)
    print(summarize(rows))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache", type=Path, default=ROOT / ".runtime/public-bfcl-multi")
    parser.add_argument("--files-only", action="store_true", help="仅对照文件域完整会话，独立记录结果")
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
    asyncio.run(run(cases, None, None))
    fd = args.deepseek_fd
    if fd is not None:
        if fd <= 2 or not stat.S_ISFIFO(os.fstat(fd).st_mode) or os.getenv("APP_ENV") != "test":
            raise ValueError("需要测试环境和匿名管道")
        with os.fdopen(fd, "rb") as pipe:
            provider = Probe(pipe.read(2048).decode("ascii"), limit=LIMIT * sum(c[0]["turns"] for c in cases))
        output = cache / ("files.json" if args.files_only else "result.json")
        asyncio.run(run(cases, provider, output, files_only=args.files_only))


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    try:
        main()
    except Exception as exc:
        raise SystemExit(f"BFCL 多轮中止（{type(exc).__name__}）") from None
