"""从已执行的调用、服务端错误事件和后续模型规划重建 Auto 故障链。"""


def recovery(trace, *, fault, dynamic, immediate, error, feedback):
    """固定试卷保留原时序要求。动态诊断绑定首次实际发现调用，允许换路前插入其他步骤。"""
    first = next((r for r in trace if r["op"] in ("list", "search")), None)
    if dynamic:
        fault = first["op"] if first else None
    injected = [r for r in trace if r["status"] == "injected"]
    if any(r["op"] != fault for r in injected) or any(
            r["op"] == fault and r["status"] != "injected" for r in trace):
        raise ValueError("故障绑定与实际注入记录不符")
    state = dict(bound=fault, triggered=bool(injected), changed=False, recovered=False)
    if not injected or not error or not feedback:
        return state
    if immediate and not dynamic and (trace[0] is not first or first.get("planned") is not True
                                     or first["op"] != fault):
        return state
    alternative = "search" if fault == "list" else "list"
    failed = injected[0]["plan"]
    changed = None
    for row in trace:
        if row["status"] != "ok":
            continue
        step = row["plan"]
        if row["op"] == "read" and row.get("target") == 0:
            state["recovered"] = row.get("planned") is True and changed is not None and step > changed
            return state
        if (step > failed and row["op"] == alternative and row.get("hit") is True
                and row.get("planned") is True and (step in feedback if not dynamic else
                    any(failed < i <= step for i in feedback))
                and (dynamic or not immediate or step == failed + 1)):
            changed = step
            state["changed"] = True
    return state


def fault_totals(rows):
    trials = [r for r in rows if r["group"] == "recovery"]
    triggered = sum(bool(r.get("fault", {}).get("triggered")) for r in trials)
    return dict(total=len(trials), triggered=triggered, untriggered=len(trials) - triggered,
                changed=sum(bool(r.get("fault", {}).get("changed")) for r in trials),
                recovered=sum(bool(r.get("fault", {}).get("recovered")) for r in trials),
                delivered=sum(r["passed"] for r in trials))
