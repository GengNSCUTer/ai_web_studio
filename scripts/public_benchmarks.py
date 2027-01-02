"""离线核对公开题本与实测报告。仅 --export 读取四个公开数据缓存。"""

import argparse
from collections import Counter
import json
from pathlib import Path
import tempfile
import sys

ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))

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


def audit(manifests, reports, *, names=None):
    lines = []
    for name in names or GROUPS:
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
                    if hit:
                        stopped = r["category"] == "irrelevance"
                        if (stopped and (r["calls"] or r["action"] not in ("finish", "clarify"))
                                or not stopped and (r["action"] != "call" or not r["calls"]
                                                    or r.get("gold_match") is not True or r.get("schema_invalid") is not False)):
                            raise ValueError(f"BFCL 首步通过记录不符 {key}")
                elif name == "memory":
                    if r["mode"] != label.split()[0] or not 0 <= r["hits"] <= r["evidence"]:
                        raise ValueError(f"LongMemEval 模式或证据数不符 {key}")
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
                if name == "memory":
                    subset = [row for row in rows.values() if total or row["category"] == category]
                    ok = ok and all(summary[key] == sum(row[key] for row in subset)
                                    for key in ("hits", "evidence", "injected"))
                if not ok:
                    raise ValueError(f"{name} {label} {category} 报告汇总不符")
                lines.append(f"{name} {label} {category} {value}/{count}")
            if name == "memory":
                lines.append(f"  证据 {summary['hits']}/{summary['evidence']}，注入 {summary['injected']} 条")
    return lines


def audit_followup(dataset, report):
    """按同一委托的先后时点复核已结算动作、引文和实际待看卡片。"""
    from scripts.evaluate_followup import _score_case, score

    if (report["dataset"] != dataset["name"] or report["suite"] != "followup" or report["mode"] != "live"
            or report["rounds"] != 1 or report["model"] != "deepseek-flash"):
        raise ValueError("跟进题本、轮次或模型不符")
    rows = iter(report["rows"])
    seen = set()
    for track in dataset["tracks"]:
        prior = set()
        corrected = False
        for i, step in enumerate(track["steps"], 1):
            key = f"{track['id']}:D{i}"
            row = next(rows, None)
            corrected |= any(change["action"] == "revise" for change in step["feedback"])
            if (not row or key in seen or row["case_id"] != key or row["strategy"] != "C" or row["round"] != 1
                    or row["track"] != track["id"] or row["split"] != track["split"] or row["at"] != step["at"]
                    or row["corrected"] is not corrected or row["run_status"] != "succeeded"):
                raise ValueError(f"跟进时点缺失、重复或结算不符 {key}")
            seen.add(key)
            attempts = row["attempts"]
            complete = bool(step["events"]) and all(e.get("text") and not e.get("error") for e in step["events"])
            if (row["input_complete"] is not complete or row["requests"] != len(attempts)
                    or row["actual"] not in ("notify", "quiet", "prepare", "incomplete", "superseded")
                    or row["actual"] in ("notify", "prepare") and row["proposal"] != row["actual"]
                    or row["retries"] != max(0, len(attempts) - 1) or len(attempts) > 2
                    or bool(attempts) != complete or row["proposal"] != (attempts[-1]["proposal"] if attempts else None)
                    or any(a["json_mode"] is not True or not a["input_tokens"] or not a["output_tokens"] for a in attempts)
                    or any(row[k] != sum(a[k] for a in attempts) for k in ("input_tokens", "output_tokens"))
                    or type(row["inbox_count"]) is not int or row["inbox_count"] != row["visible_messages"]
                    or row["inbox_count"] != int(row["actual"] == "notify")):
                raise ValueError(f"跟进请求或待看卡片不符 {key}")
            result = _score_case(step["expected"], row, step["events"], prior)
            for field in ("expected", "required_citations", "evidence_ids", "violations", "duplicate", "valid", "missing"):
                if row[field] != result[field]:
                    raise ValueError(f"跟进评分不符 {key} {field}")
            if row["actual"] == "notify":
                prior.add(f"D{i}")
    counts = score(report["rows"])
    if (next(rows, None) is not None or counts["requests"] != report["requests"]
            or report["counts"] != {"C": [counts]}):
        raise ValueError("跟进条数、请求或汇总不符")
    return counts


def _resume_lines(report, summary):
    thinking = report["implementation"] == "resume_thinking"
    mode = "低强度思考" if thinking else "默认"
    outcome = report["outcome_summary"]
    lines = []
    for label, counts in (("严格判分", summary), ("结果诊断（非官方）", outcome)):
        tools = counts["by_category"]["miss_func"]
        args = counts["by_category"]["miss_param"]
        lines.append(f"  {mode} · {label} · 会话 {counts['passed']}/{counts['total']}，"
                     f"交互轮 {counts['passed_turns']}/{counts['turns']}，"
                     f"恢复工具后通过 {tools['resume_passed']}/{tools['total']}，"
                     f"补参后通过 {args['resume_passed']}/{args['total']}")
    lines.append(f"  结果诊断中应停时正常结束且无调用 {summary['no_call_stops']}/{sum(summary['stop_actions'].values())}，"
                 f"仅严格判分通过 {outcome['strict_only']} 轮，仅结果诊断通过 {outcome['outcome_only']} 轮")
    return lines


def agent_lines():
    from scripts.public_bfcl_report import drift_diagnostics, execution_diagnostics, extra_write_diagnostics, verify

    root = EVALS / "results/public"
    names = ("bfcl", "memory")
    manifests = {k: read(EVALS / f"public/{k}.json") for k in names}
    reports = {k: read(root / f"{LATEST[k]}.json") for k in names}
    lines = ["离线复核 · BFCL 首步规划与 LongMemEval 证据检索"]
    lines.extend(audit(manifests, reports, names=names))
    manifest = read(EVALS / "public/bfcl_multi.json")
    if manifest["revision"] != manifests["bfcl"]["revision"]:
        raise ValueError("BFCL 两组题本的上游版本不符")
    cases = sum(len(manifests[k]["rows"]) for k in names)
    total = cases + len(manifest["rows"])
    turns = cases + sum(row["turns"] for row in manifest["rows"])

    def drift_lines(rows):
        data = drift_diagnostics(rows)
        onset, carried, resumed = data["onset"], data["carried"], data["resumed"]
        return [
            f"  新偏差 {onset['state']} 段，起始轮漏调 {onset['missing_call']}、澄清 {onset['clarify']}、"
            f"报错 {onset['tool_error']}。按连续偏差轮数统计段数，已复原 {data['restored']}，场末未复原 {data['unresolved']}",
            f"  承接偏差时有未报错读 {carried['read']} 轮、未报错写 {carried['write']} 轮、"
            f"调用完全匹配 {carried['exact']} 轮、通过 {carried['passed']} 轮",
            f"  承接轮中工具恢复 {carried['miss_func']}、补参 {carried['miss_param']}、其他 {carried['other']} 轮",
            f"  恢复工具后有未报错调用 {resumed['miss_func']} 轮，补参后有未报错调用 {resumed['miss_param']} 轮",
        ]

    batches = (("bfcl_multi_before", "9738c63"), ("bfcl_multi_intermediate", "argument_validation"),
               ("bfcl_multi", "working_tree"), ("bfcl_multi_workspace", "2516a67"),
               ("bfcl_multi_preflight", "action_preflight"), ("bfcl_multi_stateful", "stateful_prompt"),
               ("bfcl_multi_planning", "stateful_planning"), ("bfcl_multi_continuation", "continuation_check"),
               ("bfcl_multi_flow_before", "c21f44e"), ("bfcl_multi_flow_first", "business_rejection"),
               ("bfcl_multi_flow_second", "ordered_preconditions"),
               ("bfcl_multi_flow_third", "resume_instructions"),
               ("bfcl_multi_flow_final", "failure_feedback"),
               ("bfcl_multi_flow_replay", "9254d4f"),
               ("bfcl_multi_flow_progress", "task_progress"),
               ("bfcl_multi_flow_renewed", "renewed_tools"),
               ("bfcl_multi_flow_recovery", "task_recovery"),
               ("bfcl_multi_flow_reconciliation", "reconciliation"),
               ("bfcl_multi_flow_resume", "resume"),
               ("bfcl_multi_flow_resume_thinking", "resume_thinking"))
    for filename, implementation in batches:
        report = read(root / f"{filename}.json")
        if report["implementation"] != implementation:
            raise ValueError("BFCL 多轮执行版本错配")
        summary = verify(report, manifest, archived=True)
        lines.extend([
            f"BFCL 多轮 {implementation} · 会话 {summary['passed']}/{summary['total']}，"
            f"交互轮 {summary['passed_turns']}/{summary['turns']}，调用完全匹配 {summary['exact_turns']} 轮，"
            f"规划请求 {report['requests']} 次，工具调用 {summary['calls']} 次",
            f"  状态一致 {summary['state_turns']}/{summary['turns']} 轮，"
            f"会话末状态一致 {summary['final_state_passed']}/{summary['total']}",
            f"  预算耗尽 {summary['exhausted']} 轮，意外写入 {summary['issues'].get('unexpected_write', 0)} 轮，"
            f"写调用 {summary['writes']} 次，同轮同名重复写调用 {summary['repeated_write_names']} 次",
            f"  应停时通过 {summary['stopped']}/{sum(summary['stop_actions'].values())}，"
            f"应停仍写 {summary['write_on_stop']} 轮，末次动作 {summary['stop_actions']}",
            f"  补充信息后通过 {summary['resume_passed']}，停下和恢复均通过 {summary['stop_resume_passed']}，"
            f"失败原因（可重叠）{summary['issues']}",
        ])
        if implementation in ("resume", "resume_thinking"):
            lines.extend(_resume_lines(report, summary))
        if implementation not in ("9738c63", "argument_validation", "working_tree"):
            detail = execution_diagnostics(report["rows"])
            repeated = detail["same_write"]
            lines.extend([
                f"  规划拒绝（含已纠正）{summary['rejected']}，同参重复写 {sum(repeated.values())} 次 {repeated}",
                f"  各会话首个失败轮的标记（可重叠）{detail['first_flags']}，"
                f"上轮状态不符且本轮仅状态不符 {detail['carried']} 轮",
            ])
        if filename.startswith("bfcl_multi_flow"):
            if "diagnostics" not in report:
                raise ValueError("缺少 BFCL 分步诊断")
            d = report["diagnostics"]
            groups = summary["by_category"]
            resumes = [b for row in report["rows"] for a, b in zip(row["scores"], row["scores"][1:])
                       if not a["expected"]]
            writes = extra_write_diagnostics(report["rows"])
            errors = [t for row in report["rows"] for t in row["scores"] if t["failed"]]
            lines.extend([
                f"  恢复工具后通过 {groups['miss_func']['resume_passed']}/{groups['miss_func']['total']}，"
                f"补参后通过 {groups['miss_param']['resume_passed']}/{groups['miss_param']['total']}，"
                f"恢复轮澄清 {sum(t['action'] == 'clarify' for t in resumes)}/{len(resumes)}，"
                f"恢复轮未调用 {sum(not t['actual'] for t in resumes)}/{len(resumes)}",
                f"  含额外模拟写的轮次中，至少 {writes['failed']} 轮含报错的额外写，"
                f"至少 {writes['not_failed']} 轮含未报错的额外写，分类可重叠，"
                f"{writes['uncertain']} 轮分类不全，{writes['aligned']} 轮状态一致",
                f"  报错后轮末状态一致 {sum(t['state_ok'] for t in errors)}/{len(errors)} 轮，仍按报错计失分",
                f"  业务报错 {d['errors']} 次，记为成功 {d['succeeded']} 次，写回执 {d['receipt']} 次，"
                f"可解锁 {d['unlocks']} 次。直接后继 {d['dependents']} 条依赖边，执行 {d['executed']}，阻断 {d['blocked']}",
                f"  报错后同参重试，状态有变 {d['retry_changed']} 次，未变 {d['retry_unchanged']} 次，"
                f"重试仍失败 {d['retry_failed']} 次",
                f"  承接上轮错误状态 {d['entered_drift']} 轮，重新对齐 {d['realigned']} 轮，"
                f"调用未严格匹配但状态一致 {d['inexact_state_ok']} 轮",
                f"  停与恢复均过 {d['stop_resume']}，仅停对 {d['stop_miss']}，"
                f"仅恢复对 {d['miss_resume']}，均未过 {d['miss_miss']}",
            ])
            lines.extend(drift_lines(report["rows"]))
    lines.append(f"公开样本 {total} 个，共 {turns} 个问题或交互轮。相同题目的不同版本与模式只计一次。")
    holdout = read(root / "bfcl_multi_holdout.json")
    if holdout["seed"] != 20270102:
        raise ValueError("BFCL 独立组抽样种子不符")
    followups = [read(root / f"bfcl_multi_holdout_flow{suffix}.json")
                 for suffix in ("", "_recovery", "_reconciliation", "_resume", "_resume_thinking")]
    if any("diagnostics" not in run for run in followups):
        raise ValueError("缺少 BFCL 独立组分步诊断")
    versions = ("2516a67", "continuation_check", "failure_feedback", "task_recovery", "reconciliation",
                "resume", "resume_thinking")
    for implementation, report in zip(versions, [*holdout["runs"], *followups], strict=True):
        if report["implementation"] != implementation:
            raise ValueError("BFCL 独立组执行版本错配")
        summary = verify(report, holdout["manifest"], holdout_of=manifest, archived=True)
        detail = execution_diagnostics(report["rows"])
        lines.append(f"BFCL 独立组另列 {implementation} · 会话 {summary['passed']}/{summary['total']}，"
                     f"交互轮 {summary['passed_turns']}/{summary['turns']}，规划请求 {report['requests']} 次，"
                     f"应停仍写 {summary['write_on_stop']} 轮，同参重复写 {sum(detail['same_write'].values())} 次")
        if implementation in ("resume", "resume_thinking"):
            lines.extend(_resume_lines(report, summary))
        if "diagnostics" in report:
            lines.extend(drift_lines(report["rows"]))
    dataset = read(EVALS / "personal_followup_v1.json")
    personal = read(EVALS / "results/personal_followup_inbox.json")
    counts = audit_followup(dataset, personal)
    incomplete = sum(row["actual"] == "incomplete" for row in personal["rows"])
    lines.extend([
        f"合成个人跟进另列 · {len(dataset['tracks'])} 条连续委托，{counts['total']} 个时点，"
        f"请求 {counts['requests']} 次，合格 {counts['valid']}/{counts['total']}",
        f"  命中 {counts['hits']}/{counts['required']}，误报 {counts['false_positives']}，漏报 {counts['missed']}，"
        f"重复 {counts['duplicates']}，静默 {counts['quiet_correct']}/{counts['quiet_required']}，"
        f"失效 {counts['superseded_correct']}/{counts['superseded_required']}，待看不符 {counts['inbox_mismatches']}",
        f"  待核 {counts['prepared']}，检查不完整 {incomplete}，改口后合格 {counts['corrected_valid']}/{counts['corrected']}",
    ])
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
    parser.add_argument("--agent", action="store_true", help="单独复算工具、长期记忆和个人跟进")
    parser.add_argument("--export", action="store_true", help="从已准备的公开缓存重建本地题本")
    parser.add_argument("--previous", action="store_true", help="核对上一组固定报告，默认核对最新复测")
    args = parser.parse_args()
    if args.agent and (args.export or args.previous):
        parser.error("--agent 已包含多轮对照，请单独使用")
    try:
        if args.agent:
            print(*agent_lines(), sep="\n")
            return
        manifests = {k: read(EVALS / f"public/{k}.json") for k in GROUPS}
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
