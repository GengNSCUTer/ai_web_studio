"""只向 DeepSeek 官方接口发送内置合成委托。任务、资料和历史均来自临时库。"""

import argparse
import inspect
import json
import os
from pathlib import Path
import sys
from contextlib import asynccontextmanager
from unittest.mock import patch

import httpx
from openai import AsyncOpenAI

if __name__ == "__main__":
    root = Path(__file__).resolve().parents[1]
    sys.path[:0] = [str(root), str(root / "backend")]

from app.services.chat_provider_service import ChatProviderService
from scripts.evaluate_followup import DATASET, replay, score
from scripts.evaluate_followup_learning import evaluate
from scripts.followup_experiment import CONTEXT, OWNER, ScheduledArm, isolated_workspace


def cost_range(rows):
    """按空闲、高峰两档估算人民币费用，缺缓存计数时只给最宽上下界。"""
    low = high = 0
    for row in rows:
        inp, out, hit = (row.get(k) for k in ("input_tokens", "output_tokens", "cached_input_tokens"))
        if inp is None or out is None:
            return None
        if hit is not None and not 0 <= hit <= inp:
            raise ValueError("缓存命中量超出输入总量")
        # 单位为百万 token 的分，避免累加浮点误差。
        low += inp * 100 - (inp if hit is None else hit) * 98 + out * 400
        high += inp * 200 - (hit or 0) * 196 + out * 800
    return [low / 100_000_000, high / 100_000_000]


class OfficialFlash(ChatProviderService):
    model = "deepseek-flash"
    endpoint = "https://api.deepseek.com"
    output_limit = 1024
    thinking_enabled = False
    placeholder = "synthetic"
    fixture_settings = dict(provider_type="openai-compatible", default_model=model, api_base_url=endpoint,
                            api_key=placeholder, max_tokens=output_limit, temperature=0.7, top_p=1.0)

    def __init__(self, key, limit=120):
        super().__init__()
        if not key:
            raise ValueError("请在当前进程中配置 DEEPSEEK_API_KEY")
        self._key = key
        self.limit = limit
        self.calls, self.checks, self.recorded = [], [], 0
        self.failure = self.selected_criteria = None

    def verify(self, options):
        if (options["provider_type"] != "openai-compatible" or options["base_url"] != self.endpoint
                or options["model_name"] != self.model or options["thinking_enabled"]
                or options["max_tokens"] != self.output_limit or options["api_key"] != self.placeholder):
            self.failure = "模型、端点或限额与隔离评测配置不符"
            raise RuntimeError(self.failure)

    @staticmethod
    def _build_openai_extra_body(**kwargs):
        body = ChatProviderService._build_openai_extra_body(**kwargs)
        # 仅为旧版归档补齐相同的思考和用量设置。新版原样使用生产适配器。
        if "json_mode" not in inspect.signature(ChatProviderService.stream_chat_events).parameters:
            body.update(thinking={"type": "disabled"}, stream_options={"include_usage": True})
        return body

    def begin_suggestion(self, criteria):
        self.selected_criteria = list(criteria)

    def end_suggestion(self):
        self.selected_criteria = None
        if self.failure:
            raise RuntimeError(self.failure)
        if len(self.calls) != self.recorded + 1:
            raise RuntimeError("每次提炼应且只应产生一个请求")
        self.recorded += 1
        return dict(requests=1, **self.calls[-1])

    def _valid_parameters(self, body):
        if self.selected_criteria is None:
            return (body.get("stream") is True and body.get("temperature") == 0.7
                    and body.get("stream_options") == {"include_usage": True})
        messages = body.get("messages", [])
        return (body.get("stream") is False and body.get("temperature") == 0
                and body.get("response_format") == {"type": "json_object"}
                and [m.get("role") for m in messages] == ["system", "user"]
                and json.loads(messages[1]["content"]) == self.selected_criteria)

    async def _authorize(self, request):
        body = json.loads(request.content)
        if (self.failure or len(self.calls) >= self.limit
                or request.method != "POST" or str(request.url) != self.endpoint + "/chat/completions"
                or body.get("model") != self.model
                or body.get("thinking") != {"type": "enabled" if self.thinking_enabled else "disabled"}
                or body.get("max_tokens") != self.output_limit or body.get("top_p") != 1.0
                or body.get("tools") or not self._valid_parameters(body)):
            self.failure = "请求超出官方合成评测的限定范围或用量上限"
            raise RuntimeError(self.failure)
        self.calls.append(dict(json_mode=body.get("response_format") == {"type": "json_object"}))
        request.headers["Authorization"] = "Bearer " + self._key

    async def _measure_suggestion(self, response):
        # 非流式接口只返回完成文本，在传输边界记下用量，不保留响应正文。
        if self.selected_criteria is not None and response.is_success:
            await response.aread()
            usage = response.json().get("usage") or {}
            self.calls[-1].update(input_tokens=usage.get("prompt_tokens"), output_tokens=usage.get("completion_tokens"),
                                  cached_input_tokens=usage.get("prompt_cache_hit_tokens"))

    @asynccontextmanager
    async def _openai_client(self, **_):
        # SDK 只持有占位值。核对实际请求参数和完整地址之后才加授权头。
        async with httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=90,
                                     event_hooks={"request": [self._authorize],
                                                  "response": [self._measure_suggestion]}) as transport:
            async with AsyncOpenAI(base_url=self.endpoint, api_key=self.placeholder, http_client=transport,
                                   max_retries=0) as client:
                try:
                    yield client
                except Exception as exc:
                    self.failure = f"官方请求未成功，已停止本批次（{type(exc).__name__}）"
                    raise

    def record(self, recorder):
        if self.failure:
            raise RuntimeError(self.failure)
        attempts = self.calls[self.recorded:]
        if len(attempts) != recorder.requests:
            raise RuntimeError("实际请求数和模型答复数不一致")
        for call, attempt in zip(attempts, recorder.attempts, strict=True):
            call.update(attempt)
            attempt["json_mode"] = call["json_mode"]
        self.recorded = len(self.calls)
        self.checks.append(["".join(parts) for parts in recorder.responses])


def run(provider, suite, rounds, answers=None, first_round=1):
    """预期答案始终由回放器判分，不能由命令行指定其他输入文件。"""
    if answers:
        answers.parent.mkdir(parents=True, exist_ok=True)
        answers.touch(mode=0o600, exist_ok=False)
    if suite == "suggested":
        report = evaluate(live=True, provider=provider, suggested=True)
    elif suite in ("learning", "preferences"):
        report = evaluate(live=True, provider=provider, preferences=suite == "preferences")
    else:
        rows, counts = [], []
        path = DATASET.with_name("personal_followup_transfer_v1.json") if suite == "transfer" else DATASET
        dataset = json.loads(path.read_text(encoding="utf-8"))
        with patch.dict(os.environ, AIWS_PERSONAL_USER_ID=OWNER, AIWS_PERSONAL_FOLLOWUP="1"):
            for number in range(first_round, first_round + rounds):
                with isolated_workspace(provider) as sessions:
                    arm = ScheduledArm(sessions, "C", True, provider)
                    batch = replay(dataset, "C", arm=arm, round_number=number)
                rows.extend(batch)
                counts.append(score(batch))
        report = dict(dataset=dataset["name"], rounds=rounds, rows=rows, counts={"C": counts}, recheck=True)
    checked = (row for row in report["rows"] if row["run_status"] != "skipped")
    for row, replies in zip(checked, provider.checks, strict=True):
        cached = [a.get("cached_input_tokens") for a in row["attempts"]]
        row["cached_input_tokens"] = sum(cached) if None not in cached else None
        row.pop("criteria", None)
        row.pop("reason", None)
        if answers:
            with answers.open("a", encoding="utf-8") as stream:
                metadata = {k: row[k] for k in ("round", "case_id", "case", "enabled") if k in row}
                print(json.dumps(dict(**metadata, answers=replies), ensure_ascii=False), file=stream)
    if suite == "suggested":
        drafts = report["suggestions"]
        attempts = [attempt for row in report["rows"] for attempt in row["attempts"]]
        report.update(suggestion_temperature=0.0, suggestion_requests=len(drafts),
                      followup_requests=len(attempts), suggestion_cny=cost_range(drafts),
                      followup_cny=cost_range(attempts))
    report.update(mode="live", suite=suite, model=provider.model, max_tokens=provider.output_limit,
                  context_window=CONTEXT, thinking=False, sampling=dict(temperature=0.7, top_p=1.0),
                  warmup_requests=0, requests=len(provider.calls), estimated_cny=cost_range(provider.calls))
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--deepseek", action="store_true", required=True, help="显式确认调用官方付费接口")
    parser.add_argument("--suite", required=True, choices=("followup", "learning", "transfer", "preferences", "suggested"))
    parser.add_argument("--rounds", type=int, choices=(1, 2, 3))
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--answers", type=Path, help="仅本地留存合成答复，不含推理")
    args = parser.parse_args()
    args.rounds = args.rounds or (1 if args.suite in ("transfer", "preferences", "suggested") else 3)
    if args.suite in ("transfer", "preferences", "suggested") and args.rounds != 1:
        parser.error("独立留出题本只跑一轮")
    if args.suite == "learning" and args.rounds != 3:
        parser.error("个人方法固定各三轮")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("x", encoding="utf-8") as output:
        result = run(OfficialFlash(os.environ.get("DEEPSEEK_API_KEY")), args.suite, args.rounds, args.answers)
        print(json.dumps(result, allow_nan=False, indent=2), file=output)
    print(json.dumps({key: result[key] for key in ("counts", "requests", "estimated_cny")}, ensure_ascii=False))
