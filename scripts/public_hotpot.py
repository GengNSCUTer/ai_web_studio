"""用 HotpotQA distractor 验证工作区 Auto。准备数据和调用模型分进程进行。"""

import argparse
import asyncio
from collections import Counter
from dataclasses import asdict, dataclass
import json
import logging
import os
from pathlib import Path
import random
import re
import stat
import string
import sys
from time import perf_counter
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))

from scripts.evaluation_budget import EvaluationBudget, add_budget_arguments, parse_budget

CACHE = ROOT / ".runtime/public-hotpot"
MANIFEST = ROOT / "backend/evals/public/hotpot.json"
REVISION = "1908d6afbbead072334abe2965f91bd2709910ab"
URL = f"https://huggingface.co/datasets/hotpotqa/hotpot_qa/resolve/{REVISION}/distractor/validation-00000-of-00001.parquet"
SEED = 20261231
KINDS = ("bridge", "comparison")


def eligible(row):
    titles = row["context"]["title"]
    docs = dict(zip(titles, row["context"]["sentences"], strict=True))
    facts = row["supporting_facts"]
    return (len(titles) == len(docs) == 10 and len(set(facts["title"])) == 2
            and all(0 <= i < len(docs.get(t, [])) and docs[t][i].strip()
                    for t, i in zip(facts["title"], facts["sent_id"], strict=True)))


def sample(rows):
    rng = random.Random(SEED)
    pools = {kind: [] for kind in KINDS}
    for row in rows:
        if eligible(row):
            pools[row["type"]].append(row["id"])
    for pool in pools.values():
        rng.shuffle(pool)
    return [dict(id=pools[kind][i], kind=kind, fault=bool(i % 2), order=rng.sample(range(10), 10))
            for i in range(40) for kind in KINDS]


def prepare():
    import pyarrow.parquet as pq

    rows = [row for batch in pq.ParquetFile(CACHE / "dev.parquet").iter_batches(512)
            for row in batch.to_pylist()]
    selected = sample(rows)
    manifest = dict(source=URL, license="CC-BY-SA-4.0", seed=SEED, rows=selected)
    if MANIFEST.exists() and json.loads(MANIFEST.read_text()) != manifest:
        raise ValueError("公开样本与清单不符")
    MANIFEST.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")
    ids = {r["id"] for r in selected}
    (CACHE / "sample.json").write_text(json.dumps({r["id"]: r for r in rows if r["id"] in ids}))


@dataclass(frozen=True)
class Example:
    query: str
    files: tuple
    answer: str
    facts: dict
    fault: str
    history = ""
    knowledge = excluded = ()
    named = True

    @property
    def workspace_files(self):
        return self.files

    def file_id(self, name):
        return f"doc-{[n for n, _ in self.files].index(name)}"


def example(row, spec):
    if row["id"] != spec["id"] or row["type"] != spec["kind"] or not eligible(row):
        raise ValueError("样本与清单不符")
    ctx, facts = row["context"], row["supporting_facts"]
    files = tuple((ctx["title"][i], "".join(ctx["sentences"][i])) for i in spec["order"])
    evidence = {}
    for title, num in zip(facts["title"], facts["sent_id"], strict=True):
        doc = ctx["title"].index(title)
        evidence.setdefault(f"doc-{spec['order'].index(doc)}", []).append(ctx["sentences"][doc][num].strip())
    return Example("根据工作区文件回答以下问题。只输出英文短答案和所依据的正文引用标签。\n"
                   + row["question"].rstrip(), files, row["answer"], evidence, "first_lookup" if spec["fault"] else "")


def normalize(text):
    clean = text.lower().translate(str.maketrans("", "", string.punctuation))
    return " ".join(re.sub(r"\b(a|an|the)\b", " ", clean).split())


def answer_scores(answer, gold):
    prediction = normalize(re.sub(r"\[T\d+\]", " ", answer))
    expected = normalize(gold)
    exact = prediction == expected
    special = {"yes", "no", "noanswer"}
    if not exact and {prediction, expected} & special:
        return False, 0.0
    p, g = prediction.split(), expected.split()
    overlap = sum((Counter(p) & Counter(g)).values())
    return exact, 2 * overlap / (len(p) + len(g)) if overlap else 0.0


class Trace:
    def __init__(self, task):
        self.task = task
        self.blocked = None
        self.rows = []
        self.planned_reads = set()

    def capture(self, probe):
        original = probe._measure_suggestion

        async def measure(response):
            await original(response)
            if probe.calls[-1]["stage"] != "plan" or not response.is_success:
                return
            try:
                plan = json.loads(response.json()["choices"][0]["message"]["content"])
                for call in plan["calls"]:
                    if call["tool_key"] != "workspace.files.read":
                        continue
                    args = call["arguments"]
                    for name, _ in self.task.files:
                        doc = self.task.file_id(name)
                        if args.get("file_id") == doc or args.get("file_name") == name + ".md":
                            self.planned_reads.add((len(probe.calls), doc))
            except (KeyError, IndexError, TypeError, ValueError, AttributeError):
                pass
        return measure

    def observe(self, adapter, probe, auto):
        async def run(runner, *, definition, call, api_key):
            # 外层 Auto 探针先校验只读适配器和工具白名单。
            op = call.tool_key.removeprefix(auto.PREFIX)
            plan = len(probe.calls)
            row = dict(op=op, plan=plan, status="error", hits=[])
            self.rows.append(row)
            if self.task.fault and op in ("search", "list"):
                self.blocked = self.blocked or op
                if op == self.blocked:
                    row["status"] = "injected"
                    raise auto.ToolExecutionFeedbackError("该查询暂不可用。")
            result = await adapter(runner, definition=definition, call=call, api_key=api_key)
            row["status"] = "ok"
            ids = set()
            for source in result[0]:
                meta = source.metadata
                if op == "list":
                    ids.update(f["file_id"] for f in meta["raw"]["files"])
                elif meta.get("file_id"):
                    ids.add(meta["file_id"])
            row["hits"] = sorted(ids & self.task.facts.keys())
            return result
        return run

    def recovery(self, probe, events):
        if not self.task.fault:
            return None
        if not self.blocked:
            return "untriggered"
        failed = next(r["plan"] for r in self.rows if r["status"] == "injected")
        if not any(e["type"] == "tool_call_error" and e.get("tool_key") == "workspace.files." + self.blocked
                   for e in events):
            return "no_error_event"
        changed = {}
        for r in self.rows:
            step, op = r["plan"], r["op"]
            if r["status"] != "ok" or not r["hits"] or step <= failed:
                continue
            if (op in ("list", "search") and op != self.blocked and step in probe.feedback
                    and (step, op) in probe.planned):
                for doc in r["hits"]:
                    changed.setdefault(doc, step)
            if op == "read" and any(doc in changed and step > changed[doc] and (step, doc) in self.planned_reads
                                    for doc in r["hits"]):
                return "recovered"
        return "switched" if changed else "failed"


def score(probe, trace, job, message, events, log, review):
    answer = message.content or ""
    audit = json.loads(message.citation_audit or "{}")
    labels = audit.get("cited_labels", [])
    facts = probe.task.facts
    read = {doc for r in trace.rows if r["op"] == "read" for doc in r["hits"]}
    located = {doc for r in trace.rows if r["op"] != "read" for doc in r["hits"]}
    cited, covered = set(), set()
    for source in json.loads(message.external_sources or "[]"):
        if not source.get("used_in_prompt") or source["source_type"] != "workspace_file_read":
            continue
        doc = source["metadata"].get("file_id")
        if doc not in read:
            continue
        if source.get("citation_label") in labels and audit.get("status") == "passed":
            cited.add(doc)
        for sentence in facts[doc]:
            if sentence in source["display_text"] and sentence in probe.final:
                covered.add((doc, sentence))
    evidence = {doc for doc, sentences in facts.items() if all((doc, s) in covered for s in sentences)}
    delivered = (job.status == "succeeded" and message.status == "done" and bool(answer.strip())
                 and "".join(e["text"] for e in events if e["type"] == "answer_delta") == answer == job.content
                 and sum(e["type"] == "done" for e in events) == 1)
    exact, f1 = answer_scores(answer if delivered else "", probe.task.answer)
    recovery = trace.recovery(probe, events)
    return dict(delivered=delivered, located=len(located), read=len(read), evidence=len(evidence),
                cited=len(cited), em=exact, f1=f1, recovery=recovery,
                passed=delivered and exact and len(cited & evidence) == 2 and recovery in (None, "recovered"))


def offline(task, step, review=False):
    from scripts import evaluate_auto_deepseek as auto
    import httpx

    calls = []
    if step == 0:
        calls = [dict(tool_key=auto.PREFIX + "search", arguments={"query": "the"})] if task.fault else [
            dict(tool_key=auto.PREFIX + "list", arguments={})]
    elif task.fault and step == 1:
        calls = [dict(tool_key=auto.PREFIX + "list", arguments={})]
    elif step == 1 + bool(task.fault):
        calls = [dict(tool_key=auto.PREFIX + "read", arguments=dict(file_id=d)) for d in task.facts]
    decision = dict(action="call", calls=calls) if calls else dict(action="finish")
    message = dict(role="assistant", content=json.dumps(dict(supported=True) if review else decision))
    return httpx.Response(200, json=dict(id="fixture", model=auto.OfficialFlash.model, object="chat.completion",
        created=1, choices=[dict(index=0, message=message, finish_reason="stop")],
        usage=dict(prompt_tokens=11, prompt_cache_hit_tokens=0, completion_tokens=2, total_tokens=13)))


async def evaluate(task, key, *, budget=EvaluationBudget()):
    from scripts import evaluate_auto_deepseek as auto

    start = perf_counter()
    trace = Trace(task)
    # 仅本进程本题注册已按公开清单构造的任务，保留原探针的请求校验。
    with patch.object(auto, "TASKS", (task,)):
        probe = auto.AutoProbe(task, key, thinking=True, budget=budget)
    diagnosis = auto.product_diagnostics([], None)
    probe._measure_suggestion = trace.capture(probe)
    live = key is not None
    result = dict(passed=False, delivered=False, located=0, read=0, evidence=0, cited=0,
                  em=False, f1=0.0, recovery=None)
    try:
        with (patch.object(auto.ToolAdapterRunner, "run", trace.observe(auto.ToolAdapterRunner.run, probe, auto)),
              patch.object(auto, "offline_reply", offline)):
            outcome = await auto.run(probe, live)
            diagnosis = auto.product_diagnostics(outcome[2], outcome[4])
            diagnosis.update(auto.job_diagnostics(outcome[0]))
            result = score(probe, trace, *outcome)
    except auto.LocalRequestLimit:
        result["limit"] = True
    except Exception:
        if not live:
            raise
        result["error"] = "runtime"
    if task.fault and not result["recovery"]:
        result["recovery"] = "interrupted" if trace.blocked else "untriggered"
    if probe.local_request_limit:
        result["passed"] = False
        if probe.refusal["reason"] == "request_size":
            result["error"] = "request_size"
    if probe.failure == "unexpected_tool":
        result.update(blocked_tool=True, passed=False)
    if probe.failure not in (None, "", "unexpected_tool") or live and auto.invalid_usage(probe.calls):
        result.update(error="provider" if probe.failure else "usage", passed=False)
    trajectory = [dict(r, hits=len(r["hits"])) for r in trace.rows]
    result["direct"] = not trajectory and any(c["stage"] == "answer" for c in probe.calls)
    # 沿用历史 limit 仅统计次数拒绝的口径，字节拒绝单列。
    result["limit"] = bool(probe.refusal and probe.refusal["reason"] == "request_count")
    return dict(**result, elapsed_s=round(perf_counter() - start, 3), trajectory=trajectory,
                stages=[c["stage"] for c in probe.calls], diagnostics=diagnosis,
                **probe.measurements(), **auto.summary(probe.calls, live))


def selected_indices(args):
    if args.indices is not None:
        if any(v is not None for v in (args.start, args.stop, args.stride)):
            raise ValueError("不可同时指定索引和范围")
        indices = args.indices
    else:
        start, stop, stride = (default if value is None else value
                               for value, default in zip((args.start, args.stop, args.stride), (0, 80, 1)))
        if not (0 <= start < stop <= 80 and stride > 0):
            raise ValueError("样本范围无效")
        indices = list(range(start, stop, stride))
    if not indices or len(indices) != len(set(indices)) or any(not 0 <= i < 80 for i in indices):
        raise ValueError("索引越界或重复")
    return indices


async def main(args):
    from scripts import evaluate_auto_deepseek as auto

    sys.addaudithook(auto.restrict_network)
    key = None
    if args.deepseek:
        args.run_dir.mkdir(parents=True, exist_ok=True)
        if any((args.run_dir / f"{i}.{ext}").exists() for i in args.selected for ext in ("started", "json")):
            raise ValueError("输出目录中已有所选题目的运行记录")
        fd = args.credential_fd
        if fd is None or fd <= 2 or not stat.S_ISFIFO(os.fstat(fd).st_mode):
            raise ValueError("需要匿名管道")
        key = os.read(fd, 2048).decode("ascii")
        os.close(fd)
        if not key:
            raise ValueError("缺少凭据")
    sample_rows = json.loads((CACHE / "sample.json").read_text())
    specs = json.loads(MANIFEST.read_text())["rows"]
    for index in args.selected:
        spec = specs[index]
        task = example(sample_rows[spec["id"]], spec)
        if key:
            (args.run_dir / f"{index}.started").touch(exist_ok=False)
        row = await evaluate(task, key, budget=args.limits)
        row.update(index=index, id=spec["id"], kind=spec["kind"], fault=spec["fault"])
        if key:
            with (args.run_dir / f"{index}.json").open("x") as f:
                json.dump(row, f)
        print(json.dumps(row), flush=True)
        if key and (row.get("blocked_tool") or row.get("error") not in (None, "request_size")):
            raise RuntimeError("评测中止")


def summary(rows):
    counts = {k: sum(r[k] for r in rows) for k in ("delivered", "em", "passed", "limit", "direct", "requests")}
    pairs = {k + "_both": sum(r[k] == 2 for r in rows) for k in ("located", "read", "evidence", "cited")}
    return dict(total=len(rows), **counts, **pairs,
                stage_counts=dict(Counter(stage for row in rows for stage in row.get("stages", []))),
                tool_calls=sum(len(row.get("trajectory", [])) for row in rows),
                elapsed_s=round(sum(row.get("elapsed_s", 0) for row in rows), 3),
                terminal=dict(Counter(row.get("diagnostics", {}).get("terminal", "unknown") for row in rows)),
                evaluation_stops=dict(Counter(row["evaluation_stop"]["reason"] for row in rows
                                              if row.get("evaluation_stop"))),
                located_but_incomplete=sum(r["located"] == 2 and r["read"] < 2 for r in rows),
                no_support_read=sum(r["read"] == 0 for r in rows),
                no_support_covered=sum(r["evidence"] == 0 for r in rows),
                mean_f1=sum(r["f1"] for r in rows) / len(rows),
                recovery=dict(Counter(r["recovery"] for r in rows if r["fault"])),
                errors=dict(Counter(r["error"] for r in rows if r.get("error"))))


def report(args):
    specs = json.loads(MANIFEST.read_text())["rows"]
    rows = []
    preflight = []
    for index in args.selected:
        spec = specs[index]
        row = json.loads((args.run_dir / f"{index}.json").read_text())
        budget = EvaluationBudget(**row["budget"]) if "budget" in row else EvaluationBudget()
        if budget != args.limits:
            raise ValueError("运行预算不符")
        if (row["index"] != index or any(row[k] != spec[k] for k in ("id", "kind", "fault"))
                or not 0 <= row["requests"] == len(row["stages"]) <= budget.max_requests
                or (not row["requests"] and row.get("error") != "request_size") or row["simulated_requests"]
                or any(type(v) is not int or v < 0 for v in row["tokens"].values())):
            raise ValueError("题目或用量不符")
        if "calls" in row:
            if ([c["stage"] for c in row["calls"]] != row["stages"]
                    or any(not 0 < c["request_bytes"] <= budget.max_request_bytes for c in row["calls"])
                    or any(sum(c[k] for c in row["calls"]) != value for k, value in row["tokens"].items())):
                raise ValueError("请求明细与汇总不符")
        # 报告只存每次命中数量。不同调用可能重复命中，故校验并集的上下界。
        for key in ("located", "read"):
            hits = [t["hits"] for t in row["trajectory"] if (t["op"] == "read") == (key == "read")]
            if not max(hits, default=0) <= row[key] <= min(sum(hits), 2):
                raise ValueError("汇总与工具轨迹不符")
        rows.append(row)
        original = args.run_dir / f"preflight-{index}.json"
        if original.exists():
            prior = json.loads(original.read_text())
            if prior["requests"] or prior["stages"] or prior["id"] != spec["id"]:
                raise ValueError("预检记录不符")
            preflight.append(dict(id=spec["id"], index=index, requests=0, reason="trailing_whitespace"))
    groups = {}
    for fault, name in ((False, "natural"), (True, "fault")):
        group = [r for r in rows if r["fault"] == fault]
        if group:
            groups[name] = summary(group)
        for kind in KINDS:
            subset = [r for r in group if r["kind"] == kind]
            if subset:
                groups[kind + "_" + name] = summary(subset)
    tokens = {key: sum(r["tokens"][key] for r in rows) for key in rows[0]["tokens"]}
    costs = [round(sum(r["estimated_cny"][i] for r in rows if r["requests"]), 8) for i in range(2)]
    result = dict(suite="hotpot", revision=REVISION, seed=SEED, mode="deepseek", thinking=True,
                  budget=asdict(args.limits), **summary(rows), tokens=tokens, estimated_cny=costs,
                  groups=groups, preflight=preflight, rows=rows)
    with (args.run_dir / "report.json").open("x") as output:
        json.dump(result, output, indent=2)
        output.write("\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--report", action="store_true")
    mode.add_argument("--prepare", action="store_true")
    mode.add_argument("--deepseek", action="store_true")
    add_budget_arguments(parser)
    parser.add_argument("--credential-fd", type=int)
    parser.add_argument("--run-dir", type=Path, default=CACHE, help="付费结果及汇总目录，样本仍读固定缓存")
    parser.add_argument("--indices", nargs="+", type=int, help="零起算的题号，以空格分隔")
    parser.add_argument("--start", type=int)
    parser.add_argument("--stop", type=int)
    parser.add_argument("--stride", type=int)
    args = parser.parse_args()
    try:
        args.selected = selected_indices(args)
        args.limits = parse_budget(args)
    except ValueError as exc:
        parser.error(str(exc))
    if args.report:
        report(args)
    elif args.prepare:
        prepare()
    else:
        if os.getenv("APP_ENV") != "test":
            parser.error("需要测试环境和合法样本范围")
        os.environ["PYTHON_DOTENV_DISABLED"] = "1"
        logging.disable(logging.CRITICAL)
        try:
            asyncio.run(main(args))
        except BaseException as exc:
            if not args.deepseek:
                raise
            raise SystemExit(type(exc).__name__) from None
