"""复核各组原生报告。保留各自分母，离线模拟和实测分列。"""

from collections import Counter


def memory_metrics(rows):
    expected = sum(row["evidence"] for row in rows)
    hits = sum(row["hits"] for row in rows)
    return dict(total=len(rows), full=sum(r["hits"] == r["evidence"] > 0 for r in rows),
                any_hit=sum(r["hits"] > 0 for r in rows), hits=hits, evidence=expected,
                recall=round(hits / expected, 5) if expected else None,
                injected=sum(r["injected"] for r in rows),
                modes=Counter(r["mode"] for r in rows), fallbacks=Counter(r["fallback"] for r in rows if r["fallback"]))


def align(expected, rows, field="id"):
    keys = [r[field] for r in rows]
    if len(set(keys)) != len(keys) or set(keys) != {r["id"] for r in expected}:
        raise ValueError("报告缺题、重复或存在额外题号")
    actual = dict(zip(keys, rows))
    if field == "id" and any(actual[r["id"]]["category"] != r["category"] for r in expected):
        raise ValueError("报告题型不符")


def bfcl(data, report):
    items = data["rows"]
    rows = report["rows"]
    align(items, rows)
    if (report["revision"] != data["revision"] or report["benchmark"] != data["version"]
            or report["scope"] != "auto_first_decision_independent_score"
            or report["model"] != "deepseek-flash" or report["max_tokens"] != 1024
            or report["requests"] != len(items) or report["total"] != len(items)):
        raise ValueError("首步题版本或请求数不符")
    passed = Counter()
    totals = Counter(r["category"] for r in rows)
    for row in rows:
        if (row["result"] in ("not_run", "stopped", "skipped")
                or any(type(row["usage"][k]) is not int or row["usage"][k] <= 0
                       for k in ("input_tokens", "output_tokens"))):
            raise ValueError("首步题未完整执行")
        if row["result"] == "pass":
            if row["category"] == "irrelevance":
                valid = row["calls"] == 0 and row["action"] in ("finish", "clarify")
            else:
                valid = (row["action"] == "call" and type(row["calls"]) is int and row["calls"] > 0
                         and row["gold_match"] is True and row["schema_invalid"] is False)
            if not valid:
                raise ValueError("首步题通过记录与调用不符")
            passed[row["category"]] += 1
    usage = {key: sum(values) if None not in values else None
             for key in ("input_tokens", "output_tokens", "cached_input_tokens")
             for values in [[row["usage"][key] for row in rows]]}
    if report["usage"] != usage or report["passed"] != passed.total() or report["by_category"] != {
            c: dict(total=n, passed=passed[c], requests=n) for c, n in totals.items()}:
        raise ValueError("首步题汇总不符")
    return [f"bfcl · 首步规划通过 {passed.total()}/{len(items)}，不执行函数"]


def memory(data, report):
    if (report["revision"] != data["revision"] or report["benchmark"] != "LongMemEval-cleaned"
            or report["scope"] != "oracle_user_turn_retrieval" or report["distractors_per_case"] != 20
            or report["max_chars"] != 4000 or type(report["requests"]) is not int
            or report["requests"] < 0 or ("hybrid" in report) != (report["requests"] > 0)
            or "hybrid" in report and (report["model"] != "BAAI/bge-m3"
                                       or report["requests"] != (report["inputs"] + 7) // 8)):
        raise ValueError("记忆检索版本或配置不符")
    lines = []
    for mode in (("lexical", "hybrid") if "hybrid" in report else ("lexical",)):
        view = report[mode]
        rows = view["rows"]
        align(data["rows"], rows)
        for r in rows:
            if (r["mode"] != mode or not 0 <= r["hits"] <= r["injected"] <= r["memories"]
                    or not 0 < r["evidence"] <= r["memories"] or r["hits"] > r["evidence"]
                    or any(type(r[k]) is not int for k in ("evidence", "hits", "injected", "memories"))):
                raise ValueError("记忆证据数量或模式不符")
        stats = memory_metrics(rows)
        if stats != view["summary"] or view["by_category"] != {
                c: memory_metrics([r for r in rows if r["category"] == c]) for c in {r["category"] for r in rows}}:
            raise ValueError("记忆检索汇总不符")
        lines.append(f"memory · {mode} 全命中 {stats['full']}/{stats['total']}，证据 {stats['hits']}/{stats['evidence']}")
    return lines


def auto(data, report):
    suite = report["suite"]
    items = [r for r in data["cases"] if r["suite"] == suite]
    rows = report["rows"]
    if (report.get("dataset") != data["name"] or type(report.get("dataset_version")) is not int
            or report["dataset_version"] != data["version"]):
        raise ValueError("Auto 题本名称或版本不符")
    if (not items or report["total"] != len(items) or report["model"] != "deepseek-flash"
            or report["mode"] not in ("offline", "deepseek")):
        raise ValueError("Auto 套题或模式不符")
    align(items, rows, "task")
    checks = {"provider", "planning", "history", "recovery", "reads", "scope", "completion",
              "retrieval", "evidence", "review", "delivery", "citations", "answer"}
    live = report["mode"] == "deepseek"
    for row in rows:
        invoked = len(row["calls"])
        if (row["requests"] != (invoked if live else 0) or row["simulated_requests"] != (0 if live else invoked)
                or row["passed"] is not (not row["failures"]) or row["passed"] and (
                    not invoked or row["checks"].keys() != checks or not all(v is True for v in row["checks"].values()))):
            raise ValueError("Auto 逐题执行记录不符")
    if (sum(r["passed"] for r in rows) != report["passed"]
            or any(sum(r[k] for r in rows) != report[k] for k in ("requests", "simulated_requests"))):
        raise ValueError("Auto 汇总不符")
    return [f"auto · {suite} · {'模型实测' if live else '离线模拟'} 通过 {report['passed']}/{len(items)}"]


def personal(data, report):
    from scripts.evaluate_followup import _score_case, replay, score

    split, dataset = next(((s, d) for s, d in data.items() if d["name"] == report["dataset"]), (None, None))
    if not dataset:
        raise ValueError("个人跟进题本不符")
    if report["mode"] == "offline":
        strategies = list(report["counts"])
        if not strategies or set(strategies) - {"A", "recorded"}:
            raise ValueError("离线回放策略不符")
        batches = [(k, replay(dataset, k)) for k in strategies]
        if [row for _, rows in batches for row in rows] != report["rows"]:
            raise ValueError("个人跟进离线回放结果不符")
    else:
        rows = report["rows"]
        if (report["mode"] != "live" or report["suite"] != ("followup" if split == "dev" else "transfer")
                or report["model"] != "deepseek-flash" or report["rounds"] != 1
                or report["requests"] != sum(row["requests"] for row in rows)):
            raise ValueError("个人跟进请提供对应单轮实测报告")
        expected = [(t, i, step) for t in dataset["tracks"] for i, step in enumerate(t["steps"], 1)]
        for row, (track, i, step) in zip(rows, expected, strict=True):
            if i == 1:
                prior = set()
                corrected = False
            corrected |= any(change["action"] == "revise" for change in step["feedback"])
            complete = bool(step["events"]) and all(e.get("text") and not e.get("error") for e in step["events"])
            attempts = row["attempts"]
            if (row["track"] != track["id"] or row["case_id"] != f"{track['id']}:D{i}"
                    or row["strategy"] != "C" or row["round"] != 1 or row["split"] != track["split"]
                    or row["at"] != step["at"] or row["run_status"] != "succeeded" or row["corrected"] is not corrected
                    or row["input_complete"] is not complete or row["requests"] != len(attempts)
                    or row["actual"] not in ("notify", "quiet", "prepare", "incomplete", "superseded")
                    or row["actual"] in ("notify", "prepare") and row["proposal"] != row["actual"]
                    or row["retries"] != max(0, len(attempts) - 1) or len(attempts) > 2
                    or bool(attempts) != complete or row["proposal"] != (attempts[-1]["proposal"] if attempts else None)
                    or any(a["json_mode"] is not True or not a["input_tokens"] or not a["output_tokens"] for a in attempts)
                    or any(row[k] != sum(a[k] for a in attempts) for k in ("input_tokens", "output_tokens"))
                    or type(row["inbox_count"]) is not int or row["inbox_count"] != row["visible_messages"]
                    or row["inbox_count"] != int(row["actual"] == "notify")):
                raise ValueError("跟进时点、请求或结算记录不符")
            result = _score_case(step["expected"], row, step["events"], prior)
            for field in ("expected", "required_citations", "evidence_ids", "violations", "duplicate", "valid", "missing"):
                if row[field] != result[field]:
                    raise ValueError("跟进评分不符")
            if row["actual"] == "notify":
                prior.add(f"D{i}")
        batches = [("C", rows)]
    if report["counts"] != {k: score(rows) if report["mode"] == "offline" else [score(rows)] for k, rows in batches}:
        raise ValueError("跟进汇总不符")
    lines = []
    for strategy, rows in batches:
        passed = sum(all(row["valid"] for row in rows if row["track"] == t["id"]) for t in dataset["tracks"])
        lines.append(f"personal · {split} · {report['mode']} {strategy} 全时点合格 {passed}/{len(dataset['tracks'])} 条委托")
    return lines


def workspace(data, report):
    from scripts.evaluate_agent_tasks import validate_results
    if report.get("status") != "executed_results" or validate_results(data, report):
        raise ValueError("工作区结果不完整或未通过逐项校验")
    statuses = Counter(r["status"] for r in report["cases"])
    return [f"workspace · 完整通过 {statuses['passed']}/{len(data['cases'])}，跳过 {statuses['skipped']}"]


def audit(group, data, report):
    return {"workspace": workspace, "bfcl": bfcl, "memory": memory, "auto": auto, "personal": personal}[group](data, report)
