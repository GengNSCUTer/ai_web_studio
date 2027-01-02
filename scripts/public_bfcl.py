"""BFCL v4 非 Live 单轮抽样。只评 Auto 首步 JSON 规划，绝不执行样本中的函数。"""

import argparse
import asyncio
from collections import Counter
from itertools import permutations
import json
import logging
import os
from pathlib import Path
import random
import re
import stat
import sys
import time
from types import SimpleNamespace

import httpx
from jsonschema import Draft202012Validator

from scripts.evaluate_planner_deepseek import (
    AgentDecisionInput, PlannerProbe, PlannerRuntime, ProviderOutputLimit, TOK, _messages, _validate,
)

ROOT = Path(__file__).resolve().parents[1]
CACHE = ROOT / ".runtime/public-bfcl"
MANIFEST = ROOT / "backend/evals/public/bfcl.json"
REV = "6ea57973c7a6097fd7c5915698c54c17c5b1b6c8"
DATA = f"ShishirPatil/gorilla/{REV}/berkeley-function-call-leaderboard/bfcl_eval/data"
CATEGORIES = ("simple_python", "multiple", "parallel", "parallel_multiple", "irrelevance")
SEED = 20261231
EXCLUDE = re.compile(
    r"@|password|ssn|\b(?:dna|rna|snp|gene|genotype|protein|genetic|patient|diabetes|felony|email|"
    r"address|phone|diagnos\w*|credential|virus|sequence|encrypt\w*|decrypt\w*)\b", re.I)
WINDOW = 16384


def read_data(category, answer, download):
    name = ("possible_answer/" if answer else "") + f"BFCL_v4_{category}.json"
    path = CACHE / name.replace("/", "_")
    if download:
        response = httpx.get(f"https://raw.githubusercontent.com/{DATA}/{name}", timeout=45, trust_env=False)
        response.raise_for_status()
        path.write_bytes(response.content)
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    if len({r["id"] for r in rows}) != len(rows):
        raise ValueError("上游题号重复")
    return rows


def sample(download=False):
    rng = random.Random(SEED)
    selected = []
    for category in CATEGORIES:
        rows = read_data(category, False, download)
        rng.shuffle(rows)
        safe = [d for d in rows if not EXCLUDE.search(json.dumps(d))]
        answers = {} if category == "irrelevance" else {
            r["id"]: r["ground_truth"] for r in read_data(category, True, download)}
        for item in safe[:24]:
            gold = [] if category == "irrelevance" else answers[item["id"]]
            if (category != "irrelevance" and not gold) or len(gold) > 5:
                raise ValueError("答案超出单轮规划范围")
            selected.append((dict(id=item["id"], category=category), item, gold))
    if len(selected) != 120 or len({r["id"] for r, _, _ in selected}) != 120:
        raise ValueError("样本数量不符")
    manifest = dict(source="https://github.com/ShishirPatil/gorilla", revision=REV,
                    license="Apache-2.0", version="BFCL_v4", seed=SEED, rows=[r for r, _, _ in selected])
    return manifest, selected


def adapt(schema):
    """只转换 Schema 节点，避免改写恰好名为 type 的参数。"""
    result = dict(schema)
    result["type"] = {"dict": "object", "float": "number"}.get(schema["type"], schema["type"])
    if "properties" in schema:
        result["properties"] = {k: adapt(v) for k, v in schema["properties"].items()}
    if "items" in schema:
        result["items"] = adapt(schema["items"])
    return result


def build(item):
    [[question]] = item["question"]
    if question["role"] != "user":
        raise ValueError("预期单轮用户题")
    tools = []
    schemas = {}
    for f in item["function"]:
        schema = adapt(f["parameters"])
        Draft202012Validator.check_schema(schema)
        name = f["name"]
        if name in schemas or "$ref" in json.dumps(schema):
            raise ValueError("不支持重复工具或外部引用")
        schemas[name] = Draft202012Validator(schema)
        tools.append(dict(tool_key=name, description=f["description"], input_schema=schema))
    ctx = SimpleNamespace(query=question["content"], recent_messages=[], skill_context=None)
    runtime = PlannerRuntime("openai-compatible", Probe.endpoint, None, Probe.model, WINDOW, Probe.output_limit)
    observation = dict(observations=[], recent_feedback=[], index=[], total_sources=0, focus="")
    messages, size, _ = _messages({"agent_state": {}}, ctx, tools, observation,
                                  TOK, WINDOW - Probe.output_limit, "", runtime=runtime)
    payload = json.loads(messages[1]["content"])
    if payload["task"] != ctx.query or payload["tools"] != tools or size > WINDOW - Probe.output_limit:
        raise ValueError("题面或工具不完整")
    return messages, schemas


def matches(call, expected):
    """空串表示允许缺省。值按 JSON 类型和值比较，数组内有序，整数与等值浮点数兼容。"""
    if call.tool_key not in expected:
        return False
    options = expected[call.tool_key]
    args = call.arguments
    return args.keys() <= options.keys() and all(
        ("" in values if key not in args else any(
            value != "" and Draft202012Validator({"const": value}).is_valid(args[key]) for value in values))
        for key, values in options.items())


def score(raw, gold, schemas):
    try:
        decision = _validate(raw, AgentDecisionInput)
    except ValueError:
        return dict(result="invalid_plan")
    calls = decision.calls
    info = dict(action=decision.action, calls=len(calls))
    if bool(calls) != (decision.action == "call"):
        return dict(info, result="invalid_plan")
    if decision.action in ("discover", "inspect"):
        return dict(info, result="unresolved")
    if not calls:
        return dict(info, result="abstain" if gold else "pass")
    ids = [c.id for c in calls if c.id is not None]
    if len(ids) != len(set(ids)):
        return dict(info, result="duplicate_call_id")
    if any(c.depends_on or c.result_bindings for c in calls):
        return dict(info, result="dependency")
    expected = Counter(next(iter(g)) for g in gold)
    actual = Counter(c.tool_key for c in calls)
    info["duplicate"] = len({(c.tool_key, json.dumps(c.arguments, sort_keys=True)) for c in calls}) < len(calls)
    info["schema_invalid"] = any(c.tool_key in schemas and not schemas[c.tool_key].is_valid(c.arguments)
                                 for c in calls)
    if not gold:
        result = "unnecessary_call"
    elif actual.keys() - expected.keys():
        result = "wrong_tool"
    elif actual != expected:
        result = "duplicate" if info["duplicate"] and actual - expected else "wrong_count"
    else:
        # 项目结构最多允许五次调用，穷举一对一匹配可避免贪心误判和重复消费答案。
        correct = any(all(matches(c, g) for c, g in zip(calls, order)) for order in permutations(gold))
        info["gold_match"] = correct
        if correct:
            result = "schema_invalid" if info["schema_invalid"] else "pass"
        else:
            result = "duplicate" if info["duplicate"] else "wrong_arguments"
    return dict(info, result=result)


class Probe(PlannerProbe):
    output_limit = 1024

    def _valid_parameters(self, body):
        expected = dict(messages=self.expected, model=self.model, max_tokens=self.output_limit,
                        temperature=0, top_p=1, stream=False, thinking={"type": "disabled"},
                        response_format={"type": "json_object"})
        if self.thinking_enabled:
            expected.update(thinking={"type": "enabled"}, reasoning_effort="low")
        return body == expected

    async def _authorize(self, request):
        from scripts.evaluate_auto_deepseek import _sending
        await super()._authorize(request)
        _sending.set()

    async def ask(self, messages):
        from scripts.evaluate_auto_deepseek import _sending
        self.expected = messages
        try:
            return await self.complete_chat(provider_type="openai-compatible", base_url=self.endpoint,
                                        api_key=self.placeholder, model_name=self.model, messages=messages,
                                        temperature=0, top_p=1, max_tokens=self.output_limit,
                                        thinking_enabled=self.thinking_enabled, require_complete=True,
                                        response_format={"type": "json_object"})
        finally:
            _sending.clear()


async def run(cases, provider, output):
    rows = [dict(meta, result="not_run") for meta, *_ in cases]

    start = time.monotonic()

    def save():
        by_category = {}
        for category in CATEGORIES:
            group = [r for r in rows if r["category"] == category]
            by_category[category] = dict(total=len(group), passed=sum(r["result"] == "pass" for r in group),
                                         requests=sum("usage" in r for r in group))
        usage = [r["usage"] for r in rows if "usage" in r]
        totals = {k: sum(u[k] for u in usage) if all(u[k] is not None for u in usage) else None
                  for k in ("input_tokens", "output_tokens", "cached_input_tokens")}
        report = dict(benchmark="BFCL_v4", revision=REV, scope="auto_first_decision_independent_score",
                      model=provider.model, max_tokens=provider.output_limit, requests=len(provider.calls),
                      elapsed_seconds=round(time.monotonic() - start, 3), usage=totals, by_category=by_category,
                      passed=sum(r["result"] == "pass" for r in rows), total=len(rows), rows=rows)
        temp = output.with_suffix(".tmp")
        temp.write_text(json.dumps(report, indent=2) + "\n")
        temp.replace(output)

    output.touch(exist_ok=False)
    save()
    for i, (_, messages, schemas, gold) in enumerate(cases):
        row = rows[i]
        begin = time.monotonic()
        row.update(result="stopped")
        try:
            try:
                raw = await provider.ask(messages)
            except ProviderOutputLimit:
                row.update(result="truncated")
            else:
                row.update(score(raw, gold, schemas))
            if provider.failure or len(provider.calls) != i + 1:
                raise RuntimeError("请求数量异常")
            usage = provider.calls[-1]
            if any(type(usage.get(k)) is not int for k in ("input_tokens", "output_tokens")):
                raise RuntimeError("缺少用量")
            cached = usage.get("cached_input_tokens")
            if cached is not None and (type(cached) is not int or not 0 <= cached <= usage["input_tokens"]):
                raise RuntimeError("缓存用量异常")
            row.update(usage={k: usage.get(k) for k in ("input_tokens", "output_tokens", "cached_input_tokens")})
        except Exception:
            row.update(result="stopped")
            raise
        finally:
            row["elapsed_seconds"] = round(time.monotonic() - begin, 3)
            save()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--download", action="store_true", help="仅下载官方固定版本并离线预演")
    mode.add_argument("--deepseek-fd", type=int, help="显式付费，仅读取匿名管道")
    args = parser.parse_args()
    CACHE.mkdir(parents=True, exist_ok=True)
    if not args.download:
        from scripts.evaluate_auto_deepseek import restrict_network
        sys.addaudithook(restrict_network)
    manifest, selected = sample(args.download)
    if manifest != json.loads(MANIFEST.read_text()):
        raise ValueError("样本清单不符")
    cases = [(meta, *build(item), gold) for meta, item, gold in selected]
    if args.deepseek_fd is None:
        print(f"已检查 {len(cases)} 题，模型请求 0")
        return
    fd = args.deepseek_fd
    if fd <= 2 or not stat.S_ISFIFO(os.fstat(fd).st_mode) or os.getenv("APP_ENV") != "test":
        raise ValueError("需要测试环境和匿名管道")
    with os.fdopen(fd, "rb") as pipe:
        provider = Probe(pipe.read(2048).decode("ascii"), limit=120)
    asyncio.run(run(cases, provider, CACHE / "result.json"))


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    try:
        main()
    except Exception as exc:
        raise SystemExit(f"BFCL 评测中止（{type(exc).__name__}）") from None
