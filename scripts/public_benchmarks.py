"""离线核对公开题本与实测报告。仅 --export 读取四个公开数据缓存。"""

import argparse
from collections import Counter
import json
from pathlib import Path
import tempfile

ROOT = Path(__file__).resolve().parents[1]
EVALS = ROOT / "backend/evals"
RUNTIME = ROOT / ".runtime"
LATEST = {"bfcl": "bfcl_planning", "hotpot": "hotpot_review", "memory": "memory_coverage",
          "rag": "rag_retrieval", "rag_answer": "rag_extractive"}
GROUPS = {
    "bfcl": dict.fromkeys(("simple_python", "multiple", "parallel", "parallel_multiple", "irrelevance"), 24),
    "hotpot": {f"{kind}_{mode}": 20 for kind in ("bridge", "comparison") for mode in ("natural", "fault")},
    "memory": dict.fromkeys(("knowledge-update", "multi-session", "single-session-user", "temporal-reasoning"), 10),
    "rag": dict.fromkeys(("history", "science", "geography", "technology"), 15),
}


def read(path):
    def unique(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError(f"{path.name} 存在重复键")
        return obj

    return json.loads(path.read_bytes(), object_pairs_hook=unique)


def index(rows, name):
    by_id = {}
    for row in rows:
        key = row["id"]
        if not isinstance(key, str) or not key or key in by_id:
            raise ValueError(f"{name} 题号为空或重复 {key}")
        by_id[key] = row
    return by_id


def group(name, row):
    if name == "hotpot":
        return row["kind"] + ("_fault" if row["fault"] else "_natural")
    return row["domain" if name == "rag" else "category"]


def specs(name, manifest):
    if name == "rag":
        rows = [dict(id=qid, domain=domain, target=f"{title}/{i}")
                for domain, articles in manifest["libraries"].items()
                for title, article in articles.items() for qid, i in article["questions"].items()]
    else:
        rows = manifest["rows"]
    if name == "hotpot":
        for row in rows:
            if type(row["fault"]) is not bool or sorted(row["order"]) != list(range(10)):
                raise ValueError(f"HotpotQA 分组或附件顺序有误 {row['id']}")
    if Counter(group(name, r) for r in rows) != GROUPS[name]:
        raise ValueError(f"{name} 分层数量不符")
    return index(rows, name)


def check_rows(name, expected, rows, *, answer=False):
    actual = index(rows, name)
    if actual.keys() != expected.keys():
        raise ValueError(f"{name} 缺题 {expected.keys() - actual.keys()} 多题 {actual.keys() - expected.keys()}")
    for i, (key, spec) in enumerate(expected.items()):
        row = actual[key]
        if (group(name, row) != group(name, spec)
                or name == "rag" and not answer and row["target"] != spec["target"]
                or name == "hotpot" and row["index"] != i):
            raise ValueError(f"{name} 分层或题目错配 {key}")
        if (row.get("result") in ("not_run", "stopped", "skipped") or row.get("status") in ("not_run", "skipped")
                or name == "bfcl" and not row.get("usage")
                or name == "hotpot" and not row["requests"]
                or name == "memory" and not row["mode"]
                or name == "rag" and not answer and not row["calls"]):
            raise ValueError(f"{name} 未执行 {key}")
    return actual


def audit(manifests, reports):
    lines = []
    for name in GROUPS:
        manifest = manifests[name]
        expected = specs(name, manifest)
        report = reports[name]
        if name == "bfcl" and report["requests"] != len(expected):
            raise ValueError("BFCL 实测请求不完整")
        if name in ("bfcl", "memory") and report["revision"] != manifest["revision"]:
            raise ValueError(f"{name} 版本不符")
        if name == "hotpot" and (report["revision"] not in manifest["source"] or report["mode"] != "deepseek"):
            raise ValueError("HotpotQA 版本或模式不符")
        if name == "rag":
            answer = reports["rag_answer"]
            if report["mock"] or answer["mock"] or answer["requests"] != len(expected):
                raise ValueError("RAG 实测请求不完整")
            views = [("前五", report, "recall_at_5"), ("严格回答", answer, "strict_success")]
        elif name == "memory":
            views = [(mode + " 全命中", report[mode], "full") for mode in ("lexical", "hybrid")]
        else:
            views = [("通过", report, "passed")]
        for label, view, metric in views:
            rows = check_rows(name, expected, view["rows"], answer=metric == "strict_success")
            hits = Counter()
            for key, r in rows.items():
                if name == "bfcl":
                    hit = r["result"] == "pass"
                elif name == "memory":
                    hit = r["hits"] == r["evidence"] > 0
                elif metric == "recall_at_5":
                    hit = 0 < r["after"] <= 5
                else:
                    hit = r[metric]
                hits[group(name, expected[key])] += int(hit)
            groups = view[{"hotpot": "groups", "rag": "domains"}.get(name, "by_category")]
            for category, count in [*GROUPS[name].items(), ("总计", len(expected))]:
                total = category == "总计"
                value = hits.total() if total else hits[category]
                summary = view.get("summary", view.get("overall", view)) if total else groups[category]
                if name == "rag":
                    score = summary["after"] if metric == "recall_at_5" else summary
                    ok = summary["questions"] == count and score[metric] == value / count
                else:
                    ok = summary["total"] == count and summary[metric] == value
                if not ok:
                    raise ValueError(f"{name} {label} {category} 报告汇总不符")
                lines.append(f"{name} {label} {category} {value}/{count}")
    return lines


def materialize(manifests, base):
    from scripts import public_bfcl as bfcl, public_hotpot as hotpot, public_memory as memory
    from backend.scripts import public_rag as rag

    def save(name, authors, pairs):
        folder = base / name
        folder.mkdir()
        meta = {k: v for k, v in manifests[name].items() if k not in ("rows", "libraries")}
        meta["authors"] = authors
        (folder / "source.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n")
        with (folder / "questions.jsonl").open("w") as questions, (folder / "gold.jsonl").open("w") as gold:
            for (qid, spec), (key, inputs, target) in zip(specs(name, manifests[name]).items(), pairs, strict=True):
                if qid != key:
                    raise ValueError(f"{name} 导出题号不符 {qid}")
                for file, record in ((questions, inputs), (gold, dict(group=group(name, spec), **target))):
                    print(json.dumps(dict(id=qid, **record), ensure_ascii=False), file=file)

    def functions():
        manifest, selected = bfcl.sample()
        if manifest != manifests["bfcl"]:
            raise ValueError("BFCL 缓存与清单不符")
        for spec, item, gold in selected:
            messages, _ = bfcl.build(item)
            payload = json.loads(messages[1]["content"])
            yield spec["id"], dict(question=payload["task"], tools=payload["tools"]), dict(ground_truth=gold)

    def workspace():
        if manifests["hotpot"]["source"] != hotpot.URL:
            raise ValueError("HotpotQA 来源不符")
        rows = read(hotpot.CACHE / "sample.json")
        for spec in manifests["hotpot"]["rows"]:
            task = hotpot.example(rows[spec["id"]], spec)
            files = [dict(id=task.file_id(title), file_name=title + ".md", text=text) for title, text in task.files]
            yield spec["id"], dict(question=task.query, files=files), dict(
                answer=task.answer, evidence=task.facts, fault=task.fault)

    def histories():
        manifest, cases = memory.sample(read(memory.CACHE / "oracle.json"))
        if manifest != manifests["memory"]:
            raise ValueError("LongMemEval 缓存与清单不符")
        for case, history in zip(cases, memory.histories(cases), strict=True):
            wanted = {f"{i}-{j}" for i, session in enumerate(case["haystack_sessions"])
                      for j, turn in enumerate(session) if turn["role"] == "user" and turn.get("has_answer")}
            records = [dict(title=title, date=date.isoformat(), text=text) for _, date, text, title in history]
            evidence = [title for key, _, _, title in history if key in wanted]
            yield case["question_id"], dict(question=case["question"], memories=records), dict(
                answer=case["answer"], evidence=evidence)

    def retrieval():
        dataset = read(RUNTIME / "public-rag-pinned.json")
        docs, cases = rag.prepare(manifests["rag"]["libraries"], dataset)
        answers = {q["id"]: [a["text"] for a in q["answers"]] for article in dataset["data"]
                   for p in article["paragraphs"] for q in p["qas"]}
        with (base / "rag/corpus.jsonl").open("w") as corpus:
            for domain, articles in docs.items():
                for title, text in articles.items():
                    for i, paragraph in enumerate(text.split("\n\n")):
                        print(json.dumps(dict(id=f"{title}/{i}", domain=domain, text=paragraph),
                                         ensure_ascii=False), file=corpus)
        for _, qid, target, question in cases:
            yield qid, dict(question=question), dict(answers=answers[qid], evidence=[target])

    save("bfcl", "Yan et al., Berkeley Function Calling Leaderboard", functions())
    save("hotpot", "Yang et al., Wikipedia contributors", workspace())
    save("memory", "Wu et al., LongMemEval", histories())
    save("rag", manifests["rag"]["authors"], retrieval())


def load_reports(*, previous=False):
    # 两批共用题本和核对规则。缺报告时直接失败，不能用另一批填空。
    return {name: read(EVALS / "results/public" / f"{name if previous else filename}.json")
            for name, filename in LATEST.items()}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--export", action="store_true", help="从已准备的公开缓存重建本地题本")
    parser.add_argument("--previous", action="store_true", help="核对上一组固定报告，默认核对最新复测")
    args = parser.parse_args()
    manifests = {k: read(EVALS / f"public/{k}.json") for k in GROUPS}
    try:
        lines = audit(manifests, load_reports(previous=args.previous))
    except (OSError, KeyError, TypeError, ValueError) as exc:
        parser.error(f"公开题核对失败 {exc}")
    print("上一组固定报告" if args.previous else "最新复测报告")
    print(*lines, sep="\n")
    print("Agent 240 题，RAG 60 题，共 300 题。同题多模式只计一次。")
    if args.export:
        folder = RUNTIME / "public-suite"
        folder.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=folder) as temp:
            path = Path(temp)
            materialize(manifests, path)
            output = path.with_name("suite-" + path.name)
            path.rename(output)
        print(output)


if __name__ == "__main__":
    main()
