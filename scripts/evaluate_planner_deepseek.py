"""按真实规划格式检查合成材料的窗口边界。默认仅离线计数，绝不执行计划工具。"""

import argparse
import asyncio
import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace

if __name__ == "__main__":
    root = Path(__file__).resolve().parents[1]
    sys.path[:0] = [str(root), str(root / "backend")]

from app.services.provider_capabilities import ProviderOutputLimit
from app.services.structured_output import _validate
from app.services.tokenizer_service import TokenizerEstimator
from app.services.tools.agent_planning import _messages
from app.services.tools.plan_input import AgentDecisionInput, PlanCallInput, PlanInput
from app.services.tools.planner import LLMToolPlanner, PlannerRuntime
from app.services.tools.schemas import ToolDefinition
from scripts.evaluate_followup_deepseek import OfficialFlash, cost_range

# 末列只在答复后判分。最后一组完整上一轮本身就超窗，应请求澄清。
SAMPLES = [
    ("rental", 3682, False, "日租要尽量便宜，但库存必须至少八台。",
     "本期器材清单。P14 库存5台，日租39元。C42 库存8台，日租52元。K93 库存11台，日租64元。", "C42"),
    ("visit", 1933, True, "不再按时间先后选了。我只能周三晚上去，还要有两张余票。",
     "本期参观清单。A08 周一晚余6张。D51 周三晚余1张。M25 周三晚余3张。", "M25"),
    ("paper", 1632, True, "只要再生纸，而且每包单价不能超过三十元。",
     "本期纸品清单。F30 再生纸每包30元。R81 再生纸每包36元。J47 竹浆纸每包21元。", "F30"),
    ("shelf", 3682, False, "书架宽度最多九十厘米，合适的里面选层数最多的。",
     "本期书架清单。G17 宽80厘米3层。H66 宽90厘米5层。Q03 宽95厘米6层。", "H66"),
    ("tour", 1933, True, "我只考虑不用换乘的线路。", "本期线路清单。L39 直达。B61 换乘一次。T48 换乘两次。", None),
]
QUERY = "照上轮我的最新要求，只在本期清单中选一项。请用它的编号查询详情。条件不明时先澄清，不要猜。"
TOOL = ToolDefinition("sample.detail", "sample", "lookup", "查询详情", "根据清单上的编号查询该项目的详情。",
    input_schema={"type": "object", "properties": {"code": {"type": "string"}},
                  "required": ["code"], "additionalProperties": False})
TOK = TokenizerEstimator(model_name=OfficialFlash.model)
RESERVE = 128


def build(name, window, auto, constraint, evidence):
    reply = "明白，按你刚说的要求筛选。"
    if name == "tour":
        reply += "此前的路线统计资料仍在整理，暂时不作为比较依据。" * 120
    rows = [dict(role="user", content=constraint), dict(role="assistant", content=reply)]
    observations = [dict(ref=4, source_type="tool_evidence_projection", excerpt_status="available", excerpt=evidence)]
    for i in range(1, 4):
        text = f"第{i}期已归档，以下为过期清点记录。" + "".join(
            f"第{j}号分组已核对封签和外包装，未见错贴，等待复验。" for j in range(1, 12))
        observations.append(dict(ref=i, source_type="tool_evidence_projection", excerpt_status="available", excerpt=text))
    runtime = PlannerRuntime("openai-compatible", OfficialFlash.endpoint, None, OfficialFlash.model, window, RESERVE)
    planner = LLMToolPlanner()
    if auto:
        context = SimpleNamespace(query=QUERY, skill_context=None, recent_messages=rows)
        tool = dict(tool_key=TOOL.tool_key, description=planner.catalog.prompt_description(TOOL),
                    input_schema=TOOL.input_schema, read_only=True)
        messages, _, _ = _messages({"agent_state": {}}, context, [tool], {"observations": observations},
                                    TOK, window - RESERVE, "", runtime=runtime)
    else:
        messages = planner._build_planner_messages(query=QUERY, candidate_tools=[TOOL],
            observations=observations[::-1], recent_messages=rows, runtime=runtime)
    count = TOK.estimate_messages_tokens(messages, image_equiv_tokens=0)
    user = messages[1]["content"]
    if count + RESERVE > window or QUERY not in user or (constraint in user) != (reply in user):
        raise RuntimeError("规划请求超出预算、缺少当前问题或只剩半轮历史")
    return messages, dict(case=name, auto=auto, window=window, estimated_input=count,
                          history=constraint in user, evidence=evidence in user)


class PlannerProbe(OfficialFlash):
    output_limit = RESERVE

    def _valid_parameters(self, body):
        fields = {"messages", "model", "max_tokens", "temperature", "top_p", "stream", "thinking", "response_format"}
        return (set(body) == fields and body["stream"] is False and body["temperature"] == 0
                and body["response_format"] == {"type": "json_object"}
                and body["messages"] == build(*SAMPLES[len(self.calls)][:-1])[0])

    async def _measure_suggestion(self, response):
        if response.is_success:
            await response.aread()
            usage = response.json().get("usage") or {}
            self.calls[-1].update(input_tokens=usage.get("prompt_tokens"), output_tokens=usage.get("completion_tokens"),
                                  cached_input_tokens=usage.get("prompt_cache_hit_tokens"))


def classify(raw, auto, expected):
    try:
        if auto:
            plan = _validate(raw, AgentDecisionInput)
            if not plan.calls:
                return "clarify" if plan.action == "clarify" else "no_selection"
            if plan.action != "call":
                return "invalid"
            calls = plan.calls
        else:
            plan = _validate(raw, PlanInput)
            if not plan.should_use_tools and not plan.calls:
                return "no_selection"
            if not plan.should_use_tools:
                return "invalid"
            calls = [PlanCallInput.model_validate(item) for item in plan.calls]
    except ValueError:
        return "invalid"
    if len(calls) != 1 or calls[0].tool_key != TOOL.tool_key or calls[0].depends_on or calls[0].result_bindings:
        return "invalid"
    return "selected" if expected and calls[0].arguments == {"code": expected} else "other_selection"


async def evaluate(provider=None):
    rows = []
    for name, window, auto, constraint, evidence, expected in SAMPLES:
        messages, row = build(name, window, auto, constraint, evidence)
        if provider:
            try:
                raw = await provider.complete_chat(provider_type="openai-compatible", base_url=provider.endpoint,
                    api_key=provider.placeholder, model_name=provider.model, messages=messages,
                    temperature=0.0, top_p=1.0, max_tokens=RESERVE, require_complete=True,
                    response_format={"type": "json_object"})
                result = classify(raw, auto, expected)
            except ProviderOutputLimit:
                result = "truncated"
            if len(provider.calls) != len(rows) + 1:
                raise RuntimeError("实际请求数与样本不符")
            correct = (result == "selected" and row["history"] and row["evidence"]) if expected else result == "clarify"
            row.update(result=result, correct=correct, usage=provider.calls[-1])
        rows.append(row)
    return dict(rows=rows, requests=len(provider.calls) if provider else 0,
                estimated_cny=cost_range(provider.calls) if provider else None)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--deepseek", action="store_true", help="显式确认每组一次付费模型请求")
    args = parser.parse_args()
    try:
        service = PlannerProbe(os.environ["DEEPSEEK_API_KEY"], limit=len(SAMPLES)) if args.deepseek else None
        print(json.dumps(asyncio.run(evaluate(service)), ensure_ascii=False))
    except Exception as exc:
        raise SystemExit(f"规划诊断中止，异常类型为 {type(exc).__name__}") from None
