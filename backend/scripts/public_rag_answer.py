"""仅用固定 SQuAD 原题及本次检索前五段回答，模型看不到参考答案。"""
import argparse
import asyncio
from collections import Counter
from contextlib import nullcontext
import json
import logging
import os
from pathlib import Path
import re
import stat
import statistics
import string
from time import perf_counter
from types import SimpleNamespace
from unittest.mock import patch

import httpx

from app.services.knowledge_e2e_evaluation_service import (
    audit_citations, build_answer_messages, parse_generated_answer,
)
from backend.scripts import public_rag as rag
from scripts import evaluate_followup_deepseek as flash

RUNTIME = Path(__file__).resolve().parents[2] / ".runtime"
LIMIT = 60
INSTRUCTION = (
    " Give the shortest contiguous English span from the evidence that answers the question. "
    "Put only that span in answer, without explanation or inline references. Cite the supporting "
    'passage in citations, for example {"answer":"a short span","citations":["KB2"]}. '
    'If unsupported return {"answer":"","citations":[]}.'
)


def tokens(answer):
    text = answer.lower().translate(str.maketrans("", "", string.punctuation))
    return re.sub(r"\b(a|an|the)\b", " ", text).split()


def scores(answer, references):
    predicted = tokens(answer)
    em, f1 = 0, 0.
    for reference in references:
        gold = tokens(reference)
        em = max(em, int(predicted == gold))
        overlap = sum((Counter(predicted) & Counter(gold)).values())
        if overlap:
            f1 = max(f1, 2 * overlap / (len(predicted) + len(gold)))
    return em, f1


def answer_match(answer, references, em, f1):
    """评分后区分答案边界和内容错误；不把参考答案传入请求。"""
    if not answer:
        return "empty"
    if em:
        return "exact"
    if not f1:
        return "no_overlap"
    predicted = tokens(answer)
    for reference in references:
        gold = tokens(reference)
        if gold and any(predicted[i:i + len(gold)] == gold for i in range(len(predicted) - len(gold) + 1)):
            return "extra_context"
    return "partial_overlap"


def prepare(dataset, retrieval, evidence, libraries):
    docs, cases = rag.prepare(libraries, dataset)
    texts = {f"{title}/{i}": text for library in docs.values() for title, article in library.items()
             for i, text in enumerate(article.split("\n\n"))}
    answers = {q["id"]: [a["text"] for a in q["answers"]] for article in dataset["data"]
               for paragraph in article["paragraphs"] for q in paragraph["qas"]}
    prepared = []
    for row, (domain, qid, target, question) in zip(retrieval["rows"], cases, strict=True):
        if (row["id"], row["target"], row["domain"]) != (qid, target, domain) or len(row["top5"]) > 5:
            raise ValueError("题目或来源数量不符")
        sources = []
        for i, item in enumerate(row["top5"], 1):
            ref = item["ref"]
            label = f"KB{i}"
            if item != dict(ref=ref, label=f"[{label}]", truncated=False):
                raise ValueError("标签不符或原文已截断")
            title, index = ref.rsplit("/", 1)
            sources.append(dict(label=label, chunk_id=ref, file_name=title + ".md",
                                chunk_index=int(index), content=texts[ref]))
        if evidence is not None and evidence[qid] != [dict(s, text=texts[s["ref"]]) for s in row["top5"]]:
            raise ValueError("原始证据与上游段落不符")
        messages = build_answer_messages(query=question, sources=sources, extractive=True)
        messages[0]["content"] += INSTRUCTION
        prepared.append((domain, qid, target, messages, sources, answers[qid]))
    if len(prepared) != LIMIT:
        raise ValueError("样本数不符")
    return prepared


def score(raw, target, sources, references):
    parsed = parse_generated_answer(raw)
    payload = parsed["raw_json"]
    answer = parsed["answer"] if payload is None else str(payload.get("answer") or "").strip()
    citations = parsed["citations"]
    if payload and isinstance(payload.get("citations"), list):
        for item in payload["citations"]:
            label = str(item).strip().upper().strip("[]")
            if label and not re.fullmatch(r"(KB|SOURCE|S)\d+", label):
                citations.append(label)
    audit = audit_citations(citations=citations, source_map={s["label"]: s for s in sources},
                            ground_truth_chunk_ids=[target])
    em, f1 = scores(answer, references) if answer else (0, 0.)
    hit = bool(audit["ground_truth_citation_count"])
    in_cited = bool(answer) and any(s["label"] in citations and answer in s.get("content", "") for s in sources)
    return dict(em=em, f1=f1, gold_cited=hit, exact_and_cited=bool(em and hit),
                answer_match=answer_match(answer, references, em, f1), verbatim_in_cited=in_cited,
                citations=audit["citation_count"], invalid=len(audit["invalid_citations"]),
                abstained=not answer, json_parsed=payload is not None)


def summarize_attempt(raw, target, sources, answers, finish, usage):
    metrics = score(raw, target, sources, answers)
    measured = "input_tokens" in usage and "output_tokens" in usage
    stopped = finish == "stop"
    strict = bool(metrics["exact_and_cited"] and not metrics["invalid"] and metrics["json_parsed"]
                  and stopped and measured)
    return dict(metrics, stopped=stopped, measured=measured, strict_success=strict, **usage)


def summary(rows):
    result = {k: statistics.mean(r[k] for r in rows) for k in ("em", "f1", "gold_cited", "exact_and_cited", "strict_success")}
    total = sum(r["citations"] for r in rows)
    invalid = sum(r["invalid"] for r in rows)
    # 历史报告未保存答案原文，无法补算这两项。
    if all("answer_match" in r and "verbatim_in_cited" in r for r in rows):
        result["answer_matches"] = dict(Counter(r["answer_match"] for r in rows))
        result["verbatim_in_cited"] = sum(r["verbatim_in_cited"] for r in rows)
    return dict(result, questions=len(rows), invalid_citation_rate=invalid / total if total else None,
                invalid_citations=invalid, total_citations=total,
                questions_with_invalid=sum(bool(r["invalid"]) for r in rows),
                non_stop=sum(not r["stopped"] for r in rows), missing_usage=sum(not r["measured"] for r in rows),
                abstained=sum(r["abstained"] for r in rows), non_json=sum(not r["json_parsed"] for r in rows),
                median_ms=statistics.median(r["ms"] for r in rows),
                **{k: sum(r[k] for r in rows) for k in ("input_tokens", "output_tokens", "cached_input_tokens")
                   if all(k in r for r in rows)})


async def evaluate(provider, cases, checkpoint=None):
    rows = []
    for domain, qid, target, messages, sources, answers in cases:
        start = perf_counter()
        parts, usage = [], {}
        finish = None
        async for event in provider.stream_chat_events(
                provider_type="openai-compatible", base_url=provider.endpoint, api_key=provider.placeholder,
                model_name=provider.model, messages=messages, temperature=.7, top_p=1.,
                max_tokens=provider.output_limit, thinking_enabled=False, json_mode=True):
            if event.type == "answer_delta":
                parts.append(event.text)
            elif event.type == "provider_usage":
                usage = {k: event.data[k] for k in ("input_tokens", "output_tokens", "cached_input_tokens")
                         if k in event.data}
            elif event.type == "provider_finish":
                finish = event.data["finish_reason"]
        if len(provider.calls) != len(rows) + 1 or not provider.calls[-1]["json_mode"]:
            raise RuntimeError("请求数量或 JSON 格式不符")
        rows.append(dict(id=qid, domain=domain, ms=round((perf_counter() - start)*1000, 1),
                         **summarize_attempt("".join(parts), target, sources, answers, finish, usage)))
        if checkpoint:
            print(json.dumps(rows[-1]), file=checkpoint, flush=True)
    return dict(model=provider.model, requests=len(provider.calls), overall=summary(rows),
                domains={d: summary([r for r in rows if r["domain"] == d]) for d in sorted({r["domain"] for r in rows})},
                rows=rows)


def simulate(request):
    """离线只替代网络层，保留授权检查、SDK 流解析及计量。"""
    body = json.loads(request.content)
    if body["response_format"] != {"type": "json_object"}:
        raise RuntimeError("未启用 JSON")
    chunk = dict(choices=[dict(index=0, delta=dict(content='{"answer":"test","citations":["KB1"]}'),
                               finish_reason="stop")], usage=dict(prompt_tokens=12, completion_tokens=9))
    return httpx.Response(200, headers={"Content-Type": "text/event-stream"},
                          text="data: " + json.dumps(chunk) + "\n\ndata: [DONE]\n\n")


def mock_network():
    def client(**kwargs):
        return httpx.AsyncClient(transport=httpx.MockTransport(simulate), **kwargs)

    return patch.object(flash, "httpx", SimpleNamespace(AsyncClient=client))


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--mock", type=Path, help="本地 SQuAD v1.1 语料")
    mode.add_argument("--live", action="store_true")
    parser.add_argument("--key-fd", type=int)
    parser.add_argument("--manifest", type=Path)
    parser.add_argument("--retrieval", type=Path, help="对应清单的真实检索报告")
    parser.add_argument("--evidence", type=Path, help="额外校验保存的原文证据")
    args = parser.parse_args()
    if not args.live and not args.mock:
        print(f"仅预览，真实调用上限 {LIMIT} 次。")
        return
    if not args.manifest or not args.retrieval:
        parser.error("执行回答需要 --manifest 和 --retrieval")
    logging.disable(logging.CRITICAL)
    try:
        retrieval = json.loads(args.retrieval.read_bytes())
        if retrieval["mock"] is not False:
            raise ValueError("需要真实检索报告")
        libraries = rag.validate_manifest(json.loads(args.manifest.read_bytes()))
        if args.live:
            if not args.key_fd or args.key_fd <= 2 or not stat.S_ISFIFO(os.fstat(args.key_fd).st_mode):
                parser.error("凭据仅可由匿名管道传入")
            key = os.read(args.key_fd, 2048).decode("ascii").strip()
            os.close(args.key_fd)
            dataset = httpx.get(rag.DATA_URL, trust_env=False, timeout=60).raise_for_status().json()
            network = nullcontext()
        else:
            key = "fixture"
            dataset = json.loads(args.mock.read_bytes())
            network = mock_network()
        evidence = json.loads(args.evidence.read_bytes()) if args.evidence else None
        cases = prepare(dataset, retrieval, evidence, libraries)
        progress = (RUNTIME / "public-rag-answer-progress.jsonl").open("x") if args.live else nullcontext()
        with network, progress as checkpoint:
            report = asyncio.run(evaluate(flash.OfficialFlash(key, limit=LIMIT), cases, checkpoint))
        print(json.dumps(dict(mock=bool(args.mock), **report), indent=2))
    except Exception as exc:
        if not args.live:
            raise
        raise SystemExit(type(exc).__name__) from None


if __name__ == "__main__":
    main()
