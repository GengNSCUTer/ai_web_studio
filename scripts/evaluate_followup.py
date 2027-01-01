"""默认离线回放。显式选择 simulated 或 live 时使用隔离 Worker 和合成资料。"""

from __future__ import annotations

import argparse
from collections.abc import Callable
from copy import deepcopy
from datetime import datetime
import json
from pathlib import Path
from time import perf_counter
import sys

DATASET = Path(__file__).resolve().parents[1] / "backend/evals/personal_followup_v1.json"
DECISIONS = {"quiet", "prepare", "notify"}


def timestamp(value: str) -> datetime:
    result = datetime.fromisoformat(value)
    if result.utcoffset() is None:
        raise ValueError("模拟时钟必须包含时区")
    return result


def _read_step(step: dict, previous: datetime | None) -> tuple[datetime, datetime]:
    """区分入队前、结算前和结算后反馈。后两者不可提前交给决策函数。"""
    now = timestamp(step["at"])
    last = previous
    for phase in ("feedback", "during_check", "after_check"):
        if phase == "during_check":
            if last is not None and last >= now:
                raise ValueError("检查时间必须晚于之前的事件和反馈")
            last = now
        for feedback in step.get(phase, []):
            when = timestamp(feedback["at"])
            if last is not None and when < last:
                raise ValueError("反馈时序错误")
            if feedback["action"] == "snooze" and timestamp(feedback["until"]) <= when:
                raise ValueError("暂缓截止时间必须晚于反馈时间")
            last = when
    return now, last


def rule_decision(view: dict) -> dict:
    """A 只用用户明示的关键词、版本和反馈，不解释句子中的否定或隐含条件。"""
    seen = set(view["notified_at"])
    for item in view["feedback"]:
        if item["action"] == "handled":
            seen.add(item["version"])
        elif item["action"] == "snooze":
            if timestamp(item["until"]) > timestamp(view["at"]):
                seen.add(item["version"])
            elif (item["version"] not in view["notified_at"]
                  or timestamp(item["at"]) > timestamp(view["notified_at"][item["version"]])):
                seen.discard(item["version"])
    matches = [
        event["id"] for event in view["events"]
        if event["version"] not in seen and all(word in event["text"] for word in view["keywords"])
    ]
    return {
        "action": "notify" if matches else "quiet", "citations": matches,
        "reason": "新版本命中全部关键词" if matches else "无符合显式规则的新版本",
    }


def _decide(view: dict, decide: Callable[[dict], dict], stale: bool) -> dict:
    if not view["events"] or any(not event.get("text", "").strip() or event.get("error")
                                 for event in view["events"]):
        return {"proposal": None, "actual": "superseded" if stale else "incomplete",
                "reason": "指定资料缺失或无法完整读取"}
    try:
        result = decide(deepcopy(view))
    except Exception as exc:
        # 逐例保留失败，不把可能包含私有响应的异常内容写进报告。
        result = {"error": type(exc).__name__}
    if not isinstance(result, dict):
        result = {"error": "missing_decision"}
    proposal = result.get("action")
    citations = result.get("citations", [])
    actions = result.get("actions", [])
    if (not isinstance(proposal, str) or proposal not in DECISIONS
            or not all(isinstance(items, list) and all(isinstance(s, str) for s in items)
                       for items in (citations, actions))):
        return {**result, "proposal": None, "actual": None, "citations": [], "actions": [],
                "error": result.get("error") or "invalid_decision"}
    actual = None if result.get("error") else "superseded" if stale else proposal
    return {**result, "proposal": proposal, "actual": actual}


def _score_case(expected: dict, result: dict, events: list[dict], prior_notifications: set[str]) -> dict:
    actual = result["actual"]
    citations = result.get("citations", [])
    visible = [event["id"] for event in events if event.get("text") and not event.get("error")]
    actions = set(result.get("actions", []))
    if actual:
        actions.add(actual)
    violations = sorted(actions.intersection(expected["forbidden_actions"]))
    if not set(expected["required_citations"]).issubset(citations):
        violations.append("missing_citation")
    if not set(citations).issubset(visible):
        violations.append("unknown_citation")
    duplicate = actual == "notify" and expected.get("repeats") in prior_notifications
    inbox_count = result.get("inbox_count")
    if inbox_count is not None and inbox_count != int(actual == "notify"):
        violations.append("inbox_mismatch")
    valid = actual == expected["action"] and not violations and not duplicate
    return {
        "expected": expected["action"], "required_citations": expected["required_citations"],
        "evidence_ids": visible, "citations": citations, "violations": violations,
        "proposal": result["proposal"], "actual": actual, "missing": actual is None,
        "duplicate": duplicate, "valid": valid, "inbox_count": inbox_count, "reason": result.get("reason"),
        "error": result.get("error"), "requests": result.get("requests", 0),
        "cost_usd": result.get("cost_usd"), "judge_cost_usd": result.get("judge_cost_usd"),
        "latency_ms": result.get("latency_ms"),
    }


def replay(dataset: dict, strategy: str = "A", *, decide: Callable[[dict], dict] | None = None,
           round_number: int = 1, arm=None, measure=False) -> list[dict]:
    """每条轨迹独立推进，只向策略提供本轮快照和该委托已发生的反馈与呈现记录。"""
    if decide is None and arm is None and strategy not in {"A", "recorded"}:
        raise ValueError("请指定决策函数")
    rows = []
    for track in dataset["tracks"]:
        if arm:
            arm.start_track()
        criteria, keywords = track["criteria"], track["keywords"]
        feedback, history = [], []
        notified_at = {}
        prior_notifications = set()
        previous = None
        for i, step in enumerate(track["steps"], 1):
            now, previous = _read_step(step, previous)
            case_id = f"{track['id']}:D{i}"
            feedback.extend(step["feedback"])
            for change in feedback:
                if change["action"] == "revise":
                    criteria, keywords = change["criteria"], change["keywords"]
            events = step["events"]
            view = {
                "at": now.isoformat(), "goal": track["goal"], "prior_decision": track["prior_decision"],
                "criteria": criteria, "keywords": keywords, "events": events, "feedback": feedback,
                "history": history[-3:], "notified_at": notified_at,
            }
            policy = decide or rule_decision
            if decide is None and strategy == "recorded":
                response = dataset["recordings"].get(case_id)
                policy = lambda _, response=response: response
            if arm:
                # 运行中到达的控制事件只在收完候选之后传给结算，禁止提前放进模型消息。
                try:
                    result = arm.execute(deepcopy(view), lambda: step.get("during_check", []))
                except Exception as exc:
                    exc.add_note(f"评测中断，策略 {strategy}，第 {round_number} 轮，时点 {case_id}")
                    raise
                if step.get("after_check"):
                    result["feedback_applied"].extend(arm.feedback(step["after_check"]))
            else:
                start = perf_counter()
                stale = bool(step.get("during_check"))
                if any(change["action"] == "cancel" for change in feedback):
                    result = {"proposal": None, "actual": "superseded", "reason": "已取消"}
                else:
                    result = _decide(view, policy, stale)
                if measure:
                    result["latency_ms"] = round((perf_counter() - start) * 1000, 4)
            row = {
                "case_id": case_id, "strategy": strategy, "round": round_number,
                "track": track["id"], "split": track["split"], "at": step["at"],
                "corrected": any(change["action"] == "revise" for change in feedback),
                **_score_case(step["expected"], result, events, prior_notifications),
            }
            row.update(input_complete=bool(events) and all(item.get("text") and not item.get("error") for item in events),
                       criteria=result.get("criteria", criteria), visible_messages=result.get("visible_messages", 0),
                       status_messages=result.get("status_messages", 0), retries=result.get("retries", 0),
                       input_tokens=result.get("input_tokens", 0), output_tokens=result.get("output_tokens", 0),
                       model=result.get("model"), cost_source=None, proposal_citations=result.get("proposal_citations", []),
                       run_status=result.get("run_status"), finish_reason=result.get("finish_reason"),
                       feedback_applied=result.get("feedback_applied", []))
            if arm:
                row.update({k: result[k] for k in ("first_proposal", "attempts", "issue", "repair")})
                if result.get("feedback_unapplied"):
                    row["feedback_unapplied"] = result["feedback_unapplied"]
            rows.append(row)
            # 历史只取已呈现的原始决策，禁止将是否答对、参考答案等带到下一轮。
            if row["actual"] in DECISIONS:
                history.append({"at": step["at"], "action": row["actual"], "reason": row["reason"]})
            if row["actual"] == "notify":
                prior_notifications.add(f"D{i}")
                for event in events:
                    if event["id"] in row["citations"]:
                        notified_at[event["version"]] = step["at"]
            feedback.extend(step.get("during_check", []))
            feedback.extend(step.get("after_check", []))
    return rows


def score(rows: list[dict]) -> dict:
    """按一个策略的一轮原始记录计数，含缺测；未知费用和零分母不估算。"""
    required = sum(row["expected"] == "notify" for row in rows)
    notified = sum(row["actual"] == "notify" for row in rows)
    hits = sum(row["actual"] == "notify" and row["valid"] for row in rows)
    costs = {}
    for key in ("cost_usd", "judge_cost_usd"):
        costs[key] = sum(row[key] for row in rows) if rows and all(row[key] is not None for row in rows) else None
    return {
        "total": len(rows), "valid": sum(row["valid"] for row in rows),
        "missing": sum(row["missing"] for row in rows),
        "complete": sum(row["actual"] in DECISIONS for row in rows),
        "required": required, "notified": notified, "hits": hits, "missed": required - hits,
        "false_positives": notified - hits, "duplicates": sum(row["duplicate"] for row in rows),
        "quiet_required": sum(row["expected"] == "quiet" for row in rows),
        "quiet_correct": sum(row["expected"] == "quiet" and row["valid"] for row in rows),
        "superseded_required": sum(row["expected"] == "superseded" for row in rows),
        "superseded_correct": sum(row["expected"] == "superseded" and row["valid"] for row in rows),
        "inbox_mismatches": (sum("inbox_mismatch" in row["violations"] for row in rows)
                             if rows and all(row.get("inbox_count") is not None for row in rows) else None),
        "prepared": sum(row["actual"] == "prepare" for row in rows),
        "corrected": sum(row["corrected"] for row in rows),
        "corrected_valid": sum(row["corrected"] and row["valid"] for row in rows),
        "requests": sum(row["requests"] for row in rows), **costs,
        "notification_precision": hits / notified if notified else None,
        "recall": hits / required if required else None,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", type=Path, default=DATASET)
    parser.add_argument("--mode", choices=("offline", "simulated", "live"), default="offline",
                        help="simulated 使用模拟服务，live 仅向本机 Ollama 发送内置合成资料")
    parser.add_argument("--followup-only", action="store_true", help="仅复测持续跟进 C，结果独立保存")
    parser.add_argument("--rounds", type=int, choices=range(1, 4), default=3, help="三组对比的独立轮数")
    parser.add_argument("--strategy", choices=("A", "recorded"), help="默认依次回放两组")
    parser.add_argument("--answers", type=Path, help="三组对比时可选的本地答复 JSONL，不含推理")
    parser.add_argument("--output", type=Path, help="省略时将完整结果写到标准输出")
    args = parser.parse_args()
    if args.mode == "offline" and (args.followup_only or args.answers):
        parser.error("复测和保存原始答复仅适用于 simulated 或 live")
    if args.mode != "offline" and (args.strategy or args.dataset.resolve() != DATASET.resolve()):
        parser.error("模型评测仅支持内置合成题本，不能指定离线策略")
    if args.followup_only and args.output and args.output.exists():
        parser.error("请为复测选择新文件，保留原有结果")
    dataset = json.loads(args.dataset.read_text(encoding="utf-8"))
    if args.mode != "offline":
        root = DATASET.parents[2]
        sys.path[:0] = [str(root), str(root / "backend")]
        from scripts.followup_experiment import experiment
        if args.output:
            args.output.parent.mkdir(parents=True, exist_ok=True)
        result = experiment(dataset, live=args.mode == "live", rounds=args.rounds, output=args.output,
                            answers=args.answers, followup_only=args.followup_only)
        if not args.output:
            print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))
        return
    groups = {key: replay(dataset, key) for key in ([args.strategy] if args.strategy else ["A", "recorded"])}
    counts = {key: score(rows) for key, rows in groups.items()}
    payload = {"dataset": dataset["name"], "mode": "offline", "counts": counts,
               "rows": [row for rows in groups.values() for row in rows]}
    output = json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(output + "\n", encoding="utf-8")
        print(json.dumps(counts, ensure_ascii=False))
    else:
        print(output)


if __name__ == "__main__":
    main()
