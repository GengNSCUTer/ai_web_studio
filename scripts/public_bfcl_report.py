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


def verify(report, manifest, *, files_only=False, holdout_of=None):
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
    if (report["benchmark"] != "BFCL_v4_multi_turn" or report["revision"] != manifest["revision"]
            or report["model"] != "deepseek-flash" or report["max_rounds"] != 4 or report["max_tokens"] != 1024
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
    return summary
