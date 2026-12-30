"""离线生成两轮 Auto 文件核对请求。仓库根目录运行 PYTHONPATH=backend python scripts/probe_planner_context.py。"""

import argparse
import json
import os
from pathlib import Path
from types import SimpleNamespace

from app.services.tokenizer_service import TokenizerEstimator
from app.services.tools.agent_goals import planner_goals
from app.services.tools.agent_planning import _messages, prepare_observations
from app.services.tools.planner import LLMToolPlanner, PlannerRuntime
from app.services.tools.schemas import ExternalSource
from app.services.tools.task_spec import build_task_spec


MODEL = "deepseek-flash"


def sample():
    catalog = LLMToolPlanner().catalog
    files = [f"case{i:02}.md" for i in range(1, 13)]
    query = "请读取" + "、".join(files) + "，比较差异。"
    context = SimpleNamespace(query=query, skill_context=None, task_spec=build_task_spec(query=query),
        recent_messages=[dict(role="user", content="保留原始编号，不写入。"), dict(role="assistant", content="已记录，仅读取。")],
        service=SimpleNamespace(registry=catalog))
    definitions = [catalog.get(key) for key in ("workspace.files.read", "workspace.files.list", "workspace.files.search")]
    candidates = [dict(tool_key=t.tool_key, description=catalog.prompt_description(t),
                       input_schema=catalog.planner_schema(t, None), read_only=t.read_only) for t in definitions]
    sources = [ExternalSource("workspace_file_read", "workspace", "资料", "正文", metadata=dict(
        tool_key="workspace.files.read", file_id="file-" + name, file_name=name, call_id=f"read{i}",
        revision_id=f"r{i}", raw=dict(content=f"资料{i}的核对条目，留存原始序号。" * 72)))
        for i, name in enumerate(files, 1)]
    return context, candidates, sources


def build_request(context, candidates, sources, tokenizer):
    n = len(sources)
    agent = dict(refs=[2], recent_call_ids=[f"read{n}"])
    if n < 12:
        agent["replan_reason"] = "missing_evidence"
    state = dict(agent_state=agent, sources=sources, round_index=n + 1,
                 observations=[dict(source_type="agent_wait_result", round=3, metadata=dict(status="rejected"))])
    goals = planner_goals(context.task_spec, [], sources)
    observations = prepare_observations(state, context, goals)
    runtime = PlannerRuntime("openai-compatible", "", None, MODEL, 32768, 1024)
    messages, count, _ = _messages(state, context, candidates, observations, tokenizer,
        runtime.max_input_tokens - runtime.max_output_tokens, "", runtime=runtime, goals=goals)
    data = json.loads(messages[1]["content"])
    execution = data["execution"]
    items = execution["observations"]
    stats = dict(files=n, input_tokens=count, chars=sum(len(m["content"]) for m in messages),
                 goals=len(data["requirements"]), verified=sum(g["status"] == "verified" for g in data["requirements"]),
                 refs=sorted({i["ref"] for i in items + execution["index"]}),
                 excerpts=[i["ref"] for i in items if i["excerpt"]],
                 compacted=[i["ref"] for i in items if i["excerpt_status"] == "compacted"],
                 history=len(data["history"]), feedback=len(execution["recent_feedback"]))
    return messages, stats


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, help="可选，保存两份合成消息数组供检查。")
    args = parser.parse_args()
    tokenizer = TokenizerEstimator(model_name=MODEL)
    context, candidates, sources = sample()
    rounds, sequences = [], []
    for n in (11, 12):
        messages, stats = build_request(context, candidates, sources[:n], tokenizer)
        rounds.append(stats)
        sequences.append([token for m in messages for token in tokenizer.encoding.encode(m["content"])])
        if args.output_dir:
            args.output_dir.mkdir(parents=True, exist_ok=True)
            (args.output_dir / f"new-{n}.json").write_text(json.dumps(messages, ensure_ascii=False), encoding="utf-8")
    # 输入预算含消息开销。前缀只比较逐条编码后拼接的消息正文，不预测供应商实际缓存。
    print(json.dumps(dict(model=MODEL, encoding=tokenizer.encoding_name, rounds=rounds,
                          common_content_prefix_tokens=len(os.path.commonprefix(sequences))), ensure_ascii=False))


if __name__ == "__main__":
    main()
