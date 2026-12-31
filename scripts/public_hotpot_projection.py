"""离线观察下一轮规划能看到哪些文件。固定动作，不调用模型，不纳入答题成绩。"""

import argparse
import asyncio
from dataclasses import replace
import json
import logging
import os
import sys
from unittest.mock import patch

import httpx

from scripts import public_hotpot as h


def visible(payload, task):
    # 只查真实执行观察里的结构化字段。题面、工具文档和上轮计划可能恰好提到同名文件。
    observations = payload["execution"]["observations"]
    pairs = set()
    for item in observations:
        if item.get("source_type") not in ("workspace_file_list", "workspace_file_search"):
            continue
        meta = item["metadata"]
        prefixes = ["file"] if item["source_type"] == "workspace_file_search" else [
            "first_file", *(f"file_{i}" for i in range(2, len(task.files) + 1))]
        pairs.update((meta.get(p + "_id"), meta.get(p + "_name")) for p in prefixes)
    expected = {(task.file_id(name), name + ".md") for name, _ in task.files}
    targets = {(doc, name) for doc, name in expected if doc in task.facts}
    return dict(ids=len({doc for doc, _ in pairs} & task.facts.keys()),
                names=len({name for _, name in pairs} & {name for _, name in targets}),
                pairs=len(pairs & targets), all_pairs=len(pairs & expected),
                read_available=any(t["tool_key"] == "workspace.files.read" for t in payload["tools"]))


def fixture(task, step, review=False):
    # 计划只依赖题面和实验条件。自然题用原问题做搜索，故障题改用无参数列表。
    if step == 0:
        decision = dict(action="call", calls=[dict(tool_key="workspace.files.search",
                        arguments=dict(query=task.query.split("\n", 1)[1]))])
    elif task.fault and step == 1:
        decision = dict(action="call", calls=[dict(tool_key="workspace.files.list", arguments={})])
    else:
        decision = dict(action="finish")
    message = dict(role="assistant", content=json.dumps(dict(supported=True) if review else decision))
    return httpx.Response(200, json=dict(id="fixture", model="deepseek-flash", object="chat.completion",
        created=1, choices=[dict(index=0, message=message, finish_reason="stop")],
        usage=dict(prompt_tokens=11, prompt_cache_hit_tokens=0, completion_tokens=2, total_tokens=13)))


async def diagnose(task):
    from scripts import evaluate_auto_deepseek as auto

    authorize = auto.AutoProbe._authorize
    projection = {}

    async def inspect(probe, request):
        await authorize(probe, request)
        if len(probe.calls) == (3 if task.fault else 2) and probe.calls[-1]["stage"] == "plan":
            payload = json.loads(json.loads(request.content)["messages"][1]["content"])
            projection.update(visible(payload, task), request_bytes=len(request.content))

    with patch.object(auto.AutoProbe, "_authorize", inspect), patch.object(h, "offline", fixture):
        row = await h.evaluate(replace(task, answer="fixture"), None)
    if row["requests"] or row.get("error"):
        raise RuntimeError("离线诊断异常")
    lookup = "list" if task.fault else "search"
    hits = [r["hits"] for r in row["trajectory"] if r["op"] == lookup and r["status"] == "ok"]
    return dict(hits=hits, next_plan=projection or None)


async def main(args):
    from scripts import evaluate_auto_deepseek as auto

    sys.addaudithook(auto.restrict_network)
    samples = json.loads((h.CACHE / "sample.json").read_text())
    for index, spec in enumerate(json.loads(h.MANIFEST.read_text())["rows"]):
        if index % 2 != args.shard or not spec["fault"] and index != 0:
            continue
        row = await diagnose(h.example(samples[spec["id"]], spec))
        print(json.dumps(dict(index=index, **row)), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--shard", type=int, choices=(0, 1), required=True)
    if os.getenv("APP_ENV") != "test":
        parser.error("需要测试环境")
    os.environ["PYTHON_DOTENV_DISABLED"] = "1"
    logging.disable(logging.CRITICAL)
    asyncio.run(main(parser.parse_args()))
