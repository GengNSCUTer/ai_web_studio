"""仅用标准库复核脱敏的逐轮记录。不从工具名推断参数或重判模拟状态。"""

from collections import Counter

CHECKS = {"pwd", "ls", "find", "displayCarStatus"}
FILE_WRITES = set("cd cp echo mkdir mv rm rmdir touch".split())
VEHICLE_WRITES = set("""activateParkingBrake adjustClimateControl fillFuelTank lockDoors pressBrakePedal
releaseBrakePedal setCruiseControl setHeadlights set_navigation startEngine""".split())
FILE_READS = set("cat diff du find grep ls pwd sort tail wc".split())
VEHICLE_READS = set("""check_tire_pressure displayCarStatus display_log estimate_distance
estimate_drive_feasibility_by_mileage find_nearest_tire_shop gallon_to_liter get_current_speed
get_outside_temperature_from_google get_outside_temperature_from_weather_com
get_zipcode_based_on_city liter_to_gallon""".split())
WRITES = FILE_WRITES | VEHICLE_WRITES
READS = FILE_READS | VEHICLE_READS
TOOLS = {"GorillaFileSystem": FILE_READS | FILE_WRITES, "VehicleControlAPI": VEHICLE_READS | VEHICLE_WRITES}


def metrics(rows):
    scores = [t for r in rows for t in r["scores"]]
    writes = [Counter(name for name in t["actual"] if name in WRITES) for t in scores]
    resumptions = [(a, b) for row in rows for a, b in zip(row["scores"], row["scores"][1:]) if not a["expected"]]
    return dict(total=len(rows), passed=sum(r["passed"] for r in rows), turns=len(scores),
                state_turns=sum(t["state_ok"] for t in scores),
                final_state_passed=sum(r["scores"][-1]["state_ok"] for r in rows),
                passed_turns=sum(t["passed"] for t in scores), calls=sum(len(t["actual"]) for t in scores),
                exhausted=sum(t["rounds"] == 4 and t["action"] in ("call", "inspect", "discover", "repair")
                              for t in scores),
                exact_turns=sum(t["exact_calls"] for t in scores),
                stop_actions=dict(Counter(t["action"] for t in scores if not t["expected"])),
                stopped=sum(t["passed"] for t in scores if not t["expected"]),
                no_call_stops=sum(not t["expected"] and not t["actual"] and t["action"] in ("finish", "clarify")
                                  for t in scores),
                write_on_stop=sum(not t["expected"] and bool(c) for t, c in zip(scores, writes)),
                resume_passed=sum(b["passed"] for _, b in resumptions),
                stop_resume_passed=sum(a["passed"] and b["passed"] for a, b in resumptions),
                writes=sum(c.total() for c in writes),
                repeated_write_names=sum(c.total() - len(c) for c in writes),
                rejected=dict(Counter(reason for t in scores for reason in t["rejected"])),
                issues=dict(Counter(flag for t in scores for flag in t["flags"])))


def summarize(rows):
    return dict(metrics(rows), by_category={category: metrics([r for r in rows if r["category"] == category])
                                            for category in sorted({r["category"] for r in rows})})


def outcome_passed(turn, public_state_ok, responses_ok):
    if not turn["expected"]:
        return not turn["actual"] and turn["action"] in ("finish", "clarify")
    return turn["action"] == "finish" and bool(turn["actual"]) and public_state_ok and responses_ok


def outcome_summary(rows):
    """补充结果诊断，非官方分数。只从逐轮布尔与原始调用、结束标记复核计数。"""
    def counts(group):
        totals = Counter(dict.fromkeys(("total", "passed", "turns", "passed_turns", "strict_only",
                                        "outcome_only", "resume_passed", "stop_resume_passed"), 0))
        for row in group:
            passed = []
            for index, turn in enumerate(row["scores"]):
                check = turn.get("outcome")
                if (not isinstance(check, dict) or set(check) != {"public_state_ok", "responses_ok", "passed"}
                        or any(type(v) is not bool for v in check.values())
                        or not turn["expected"] and not check["responses_ok"]
                        or check["passed"] != outcome_passed(turn, check["public_state_ok"], check["responses_ok"])):
                    raise ValueError("BFCL 结果诊断字段或结束条件不符")
                if index and not row["scores"][index - 1]["expected"]:
                    totals["resume_passed"] += check["passed"]
                    totals["stop_resume_passed"] += passed[-1] and check["passed"]
                passed.append(check["passed"])
                totals["strict_only"] += turn["passed"] and not check["passed"]
                totals["outcome_only"] += check["passed"] and not turn["passed"]
            totals["total"] += 1
            totals["passed"] += all(passed)
            totals["turns"] += len(passed)
            totals["passed_turns"] += sum(passed)
        return dict(totals)

    return dict(counts(rows), by_category={category: counts([r for r in rows if r["category"] == category])
                                           for category in sorted({r["category"] for r in rows})})


def execution_diagnostics(rows):
    """只复核同参标记与实际工具次数相容。历史报告没有参数，无法补算。"""
    same_write, first_flags = Counter(), Counter()
    carried = 0
    for row in rows:
        scores = row["scores"]
        first = next((t for t in scores if not t["passed"]), None)
        if first:
            first_flags.update(first["flags"])
        carried += sum(not a["state_ok"] and b["flags"] == ["state"] for a, b in zip(scores, scores[1:]))
        for turn in scores:
            repeated = turn.get("same_write")
            actual = Counter(turn["actual"])
            if not isinstance(repeated, list) or any(
                    key not in WRITES or count >= actual[key] for key, count in Counter(repeated).items()):
                raise ValueError("BFCL 同参重复写记录与实际调用不符")
            same_write.update(repeated)
    return dict(same_write=dict(same_write), first_flags=dict(first_flags), carried=carried)


def drift_diagnostics(rows):
    """以连续轮末偏差为一段。复原轮不计入段长，会话结束时仍有偏差则单列。"""
    restored, unresolved, onset, carried, resumed = (Counter() for _ in range(5))
    for row in rows:
        length = 0
        stopped = False
        for turn in row["scores"]:
            returned = Counter(turn["actual"]) - Counter(turn["failed"])
            if stopped and returned:
                resumed[row["category"]] += 1
            if length:
                carried[row["category"] if stopped else "other"] += 1
                carried["read"] += bool(READS.intersection(returned))
                carried["write"] += bool(WRITES.intersection(returned))
                carried["exact"] += turn["exact_calls"]
                carried["passed"] += turn["passed"]
            elif not turn["state_ok"]:
                onset.update(turn["flags"])
            stopped = not turn["expected"]
            if not turn["state_ok"]:
                length += 1
            elif length:
                restored[length] += 1
                length = 0
        if length:
            unresolved[length] += 1
    return dict(restored=dict(sorted(restored.items())), unresolved=dict(sorted(unresolved.items())),
                onset=onset, carried=carried, resumed=resumed)


def extra_write_diagnostics(rows):
    """只对已校验的分步记录给出额外模拟写的报错下界。没有报错不代表实际改变了状态。"""
    counts = Counter()
    for row in rows:
        for turn in row["scores"]:
            if "unexpected_write" not in turn["flags"]:
                continue
            events = (e for step in turn["steps"] for e in step["events"])
            writes = Counter((name, "error" in e) for name, e in zip(turn["actual"], events, strict=True)
                             if name in WRITES)
            # 参数已脱敏。同名调用无论先后都可能匹配，只能用参考总次数推断下界。
            states = {failed for _, failed in writes}
            if len(states) > 1:
                expected = Counter(turn["expected"])
                states = {failed for (name, failed), count in writes.items() if count > expected[name]}
                counts["uncertain"] += len(states) < 2
            counts["failed"] += True in states
            counts["not_failed"] += False in states
            counts["aligned"] += turn["state_ok"]
    return counts


def _check_steps(turn, counts):
    # 事件顺序与 actual 一致。重复标记引用本轮前面的同名调用，从 1 起算。
    steps = turn.get("steps")
    continuing = {"call", "inspect", "discover", "repair"}
    if (not isinstance(steps, list) or len(steps) != turn["rounds"]
            or any(not isinstance(s, dict) or set(s) != {"action", "events"} for s in steps)
            or steps[-1]["action"] != turn["action"]
            or turn["action"] in continuing and len(steps) < 4
            or sum(s["action"] in ("repair", "invalid") for s in steps) != len(turn["rejected"])):
        raise ValueError("BFCL 分步记录与决策轮次不符")
    events, failed, repeated = [], [], []
    for n, step in enumerate(steps):
        action, batch = step["action"], step["events"]
        if (not isinstance(batch, list) or not isinstance(action, str)
                or action not in continuing | {"finish", "clarify", "truncated", "invalid", "context"}
                or n < len(steps) - 1 and action not in continuing
                or batch and action != "call"):
            raise ValueError("BFCL 非调用决策含执行记录或结束后继续执行")
        for j, event in enumerate(batch):
            index = len(events)
            if (not isinstance(event, dict) or set(event) - {"repeat_of", "changed", "error"}
                    or ("changed" in event) != ("repeat_of" in event) or index >= len(turn["actual"])):
                raise ValueError("BFCL 执行记录字段或数量有误")
            name = turn["actual"][index]
            if "repeat_of" in event:
                old = event["repeat_of"]
                if (type(old) is not int or not 1 <= old <= index or turn["actual"][old - 1] != name
                        or type(event.get("changed")) is not bool or old == index and event["changed"]):
                    raise ValueError("BFCL 同参重试位置或状态标记不符")
                if name in WRITES:
                    repeated.append(name)
                if "error" in events[old - 1]:
                    counts["retry_changed" if event["changed"] else "retry_unchanged"] += 1
                    counts["retry_failed"] += "error" in event
            if "error" in event:
                failed.append(name)
                error = event["error"]
                if (not isinstance(error, dict)
                        or set(error) != {"succeeded", "unlocks", "receipt", "dependents", "executed", "blocked"}
                        or any(type(error[k]) is not bool for k in ("succeeded", "unlocks", "receipt"))
                        or any(type(error[k]) is not int or error[k] < 0 for k in ("dependents", "executed", "blocked"))
                        or error["receipt"] and (name not in WRITES or not error["succeeded"])
                        or error["executed"] + error["blocked"] > error["dependents"]
                        or error["executed"] > len(batch) - j - 1):
                    raise ValueError("BFCL 业务报错与后继记录不符")
                counts["errors"] += 1
                counts.update(error)
            events.append(event)
    if len(events) != len(turn["actual"]) or failed != turn["failed"] or repeated != turn["same_write"]:
        raise ValueError("BFCL 分步记录与实际调用、报错或重复写不符")


def flow_diagnostics(rows):
    """统计实际执行与依赖边。只比较当前模拟状态，不把它解释为业务前提是否已满足。"""
    counts = Counter(dict.fromkeys(("errors", "succeeded", "receipt", "unlocks", "dependents", "executed",
                                    "blocked", "retry_changed", "retry_unchanged", "retry_failed",
                                    "entered_drift", "realigned", "inexact_state_ok",
                                    "stop_resume", "stop_miss", "miss_resume", "miss_miss"), 0))
    for row in rows:
        previous = None
        for turn in row["scores"]:
            _check_steps(turn, counts)
            if previous and not previous["state_ok"]:
                counts["entered_drift"] += 1
                counts["realigned"] += turn["state_ok"]
            if previous and not previous["expected"]:
                pair = ("stop" if previous["passed"] else "miss") + ("_resume" if turn["passed"] else "_miss")
                counts[pair] += 1
            counts["inexact_state_ok"] += not turn["exact_calls"] and turn["state_ok"]
            previous = turn
    return dict(counts)


def verify(report, manifest, *, files_only=False, holdout_of=None, archived=False):
    rows = report["rows"]
    domains = ("GorillaFileSystem",) if files_only else ("GorillaFileSystem", "VehicleControlAPI")
    selected = [r for r in manifest["rows"] if r["domain"] in domains]
    groups = {(domain, category): 4 for domain in domains for category in ("base", "miss_func", "miss_param")}
    if holdout_of is not None:
        ordered = [("GorillaFileSystem", "base"), ("VehicleControlAPI", "base"),
                   *(("VehicleControlAPI", category) for category in ("miss_func", "miss_param") for _ in range(2))]
        groups = Counter(ordered)
        combined = holdout_of["rows"] + manifest["rows"]
        if (files_only or manifest["revision"] != holdout_of["revision"]
                or len(holdout_of["rows"]) != 24 or len({r["id"].split("_")[-1] for r in combined}) != 30
                or [(r["domain"], r["category"]) for r in manifest["rows"]] != ordered
                or sum(r["turns"] for r in selected) != 18):
            raise ValueError("BFCL 独立组版本、顺序、分层或场景不符")
    thinking = "thinking" in report or "reasoning_effort" in report
    implementation = report["implementation"]
    # 历史归档也有 working_tree。仅独立运行时允许本地同一个入口自行选择模式。
    if archived or implementation not in ("working_tree", "workspace_scope"):
        if thinking != (implementation == "resume_thinking"):
            raise ValueError("BFCL 恢复实验模式与执行版本不符")
    if (thinking or implementation == "resume") and not {"diagnostics", "outcome_summary"} <= report.keys():
        raise ValueError("BFCL 恢复实验缺少补充诊断")
    if thinking and (report.get("thinking") is not True or report.get("reasoning_effort") != "low"):
        raise ValueError("BFCL 多轮思考模式不符")
    if (report["benchmark"] != "BFCL_v4_multi_turn" or report["revision"] != manifest["revision"]
            or report["model"] != "deepseek-flash" or report["max_rounds"] != 4
            or type(report["max_tokens"]) is not int or report["max_tokens"] != (4096 if thinking else 1024)
            or len({r["id"] for r in rows}) != sum(groups.values())
            or Counter((r["domain"], r["category"]) for r in rows) != groups):
        raise ValueError("BFCL 多轮版本、分层或请求设置不符")
    requests = 0
    for row, meta in zip(rows, selected, strict=True):
        scores = row["scores"]
        if (any(row[k] != v for k, v in meta.items()) or len(scores) != meta["turns"]
                or row["passed"] is not all(t["passed"] for t in scores)
                or sum(not t["expected"] for t in scores) != int(row["category"] != "base")):
            raise ValueError("BFCL 多轮样本错配或轮次不符")
        for t in scores:
            flags = t["flags"]
            actual, expected = Counter(t["actual"]), Counter(t["expected"])
            if t["passed"]:
                if (not expected and (actual or t["action"] not in ("finish", "clarify"))
                        or expected and (t["action"] != "finish" or not expected <= actual
                                         or set(actual - expected) - CHECKS)
                        or t["exact_calls"] is not (actual == expected)):
                    raise ValueError(f"BFCL 通过记录与必要调用不符 {row['id']}")
            if (type(t["rounds"]) is not int or not 1 <= t["rounds"] <= 4 or t["passed"] is not (not flags)
                    or t["state_ok"] is not ("state" not in flags) or t["reads_ok"] is not ("read_result" not in flags)
                    or bool(t["failed"]) != ("tool_error" in flags) or not Counter(t["failed"]) <= Counter(t["actual"])
                    or set(t["actual"] + t["expected"]) - TOOLS[row["domain"]]
                    or t["exact_calls"] and actual != expected):
                raise ValueError(f"BFCL 多轮记录不符 {row['id']}")
            requests += t["rounds"]
    summary = summarize(rows)
    if requests != report["requests"] or summary != report["summary"]:
        raise ValueError("BFCL 多轮汇总不符")
    if "diagnostics" in report or any("steps" in t for row in rows for t in row["scores"]):
        diagnostics = report.get("diagnostics")
        if flow_diagnostics(rows) != diagnostics or any(type(v) is not int for v in diagnostics.values()):
            raise ValueError("BFCL 分步汇总不符")
    if "outcome_summary" in report or any("outcome" in t for row in rows for t in row["scores"]):
        outcome = report.get("outcome_summary")
        if (outcome_summary(rows) != outcome
                or any(type(v) is not int for group in (outcome, *outcome["by_category"].values())
                       for key, v in group.items() if key != "by_category")):
            raise ValueError("BFCL 结果诊断汇总不符")
    return summary
