"""根据已授权的目录、证据与验收结果判断进展，状态随图检查点保存。"""

from __future__ import annotations

from app.services.tools.run_policy import ToolRunBudget


def control_signal(agent, plan) -> str:
    """只记录实际披露的定义和首次命中的授权键，不能靠改写检索词刷新进展。"""
    seen = set(agent.get("seen_schema_keys", ()))
    disclosed = {key for event in plan.trace_events if event.get("type") == "tool_candidate_selection"
                 for key in event.get("schema_keys", ())}
    # 窗口变化、复用和弱相关项也可能带来新定义，只有实际展开的首选命中算发现。
    matches = {key for event in plan.trace_events if event.get("type") == "tool_candidate_selection"
               for key in event.get("focus_schema_keys", ())}
    fresh = (disclosed & matches) - seen
    after_search = agent.pop("pending_discovery", False) and bool(fresh)
    seen.update(disclosed)
    signal = "none"
    agent.pop("new_call_keys", None)
    if plan.agent_action == "discover":
        keys = set(agent.pop("discovered_keys", ()))
        if keys - seen or after_search:
            signal = "new_capability"
        seen.update(keys)
        agent["pending_discovery"] = True
    elif plan.agent_action == "call" and after_search:
        if used := fresh.intersection(call.tool_key for call in plan.calls):
            agent["new_call_keys"] = sorted(used)
            signal = "new_capability"
    elif plan.agent_action == "inspect":
        previous = set(agent.get("inspected_refs", ()))
        refs = set(agent["refs"])
        if refs - previous:
            signal = "first_inspection"
        agent["inspected_refs"] = sorted(previous | refs)
    agent["seen_schema_keys"] = sorted(seen)
    return signal


def remind_repeated_success(agent, steps, round_index):
    """参照 DSH repeat-tool-reminder，只在相邻成功调用无进展时提示，不干预调度。"""
    previous = agent.pop("successful_calls", None)
    if not steps or any(step.execution_status != "succeeded" or not step.call_fingerprint for step in steps):
        return
    # 调用 ID 与并发完成次序无关。复用执行器已按实际参数计算的指纹，不向模型披露。
    calls = sorted(step.call_fingerprint for step in steps)
    agent["successful_calls"] = [round_index, calls]
    if previous == [round_index - 1, calls] and agent.get("progress_signal") == "none":
        agent["progress_hint"] = ("连续两轮工具和参数相同，调用成功但没有新增可用证据。"
                                  "请先检查已有结果，仍有缺项时改用不同参数或其他获准途径，否则结束或澄清。")


def can_correct_finish(agent, missing, first_gap: bool) -> bool:
    """再次纠正前要求仍缺的目标严格减少，不采信模型更换的锚点措辞。"""
    gaps = set(missing)
    previous = agent.get("corrected_gaps")
    if previous is None:
        # 旧检查点没有当时的缺项清单，不能重新领取同一次纠错。
        if agent.get("finish_corrected") or not (first_gap or agent.get("last_progress")):
            return False
    elif not agent.get("last_progress") or not gaps < set(previous):
        return False
    if previous is not None:
        agent["next_turn_reason"] = "fewer_gaps"
    agent["corrected_gaps"] = sorted(gaps)
    return True


PRODUCTIVE = frozenset({"goal_verified", "new_evidence", "approval_resolved"})


def schedule_turn(agent, budget, signal):
    """只在确实可以续轮之后记录阶段切换，留到下一次规划前生效。"""
    if budget.at_target and not agent.get("target_crossed") and signal in PRODUCTIVE:
        agent["target_crossed"] = True
        agent["next_turn_reason"] = "progress_at_target"


def begin_turn(agent, completed_rounds):
    """仅清除暂存的检索焦点与查阅选择。核验、反馈、权限和累计消耗均沿用。"""
    if not (reason := agent.pop("next_turn_reason", None)):
        return
    steps = agent.get("goal_steps", ())
    verified = sum(item["status"] == "verified" for item in steps)
    agent.update(goal_turn=agent.get("goal_turn", 1) + 1, turn_offset=completed_rounds,
                 previous_turn={"reason": reason, "verified": verified, "unverified": len(steps) - verified},
                 focus="", refs=[])


def assess_progress(agent, budget: ToolRunBudget, signal: str, *, repeated: bool, failed_tools=()) -> str | None:
    """返回停止原因。探查可以推进规划，但只有连续取得实际成果才追加时间。"""
    policy = budget.policy
    agent["progress_signal"] = signal
    agent["progress_hint"] = ""
    agent["progress_limit"] = ""
    if signal == "finish_correction":
        agent["last_progress"] = False
        return None
    progressed = signal != "none"
    agent["last_progress"] = progressed
    stagnant = 0 if progressed else agent.get("stagnant_rounds", 0) + 1
    agent["stagnant_rounds"] = stagnant
    if signal in PRODUCTIVE:
        agent["productive_rounds"] = agent.get("productive_rounds", 0) + 1
        agent["route_credit"] = True
        if agent["productive_rounds"] >= policy.productive_threshold:
            budget.grant_time_for_progress()
    elif not progressed:
        agent["productive_rounds"] = 0
    if progressed:
        return None

    agent["progress_hint"] = ("尚无新增证据，请核对上轮结果，换用能补齐缺项的方法。"
                              if stagnant == 1 else "连续未取得进展。仅尝试尚未核实的可行路径，否则结束或澄清。")
    seen = set(agent.get("failed_tool_keys", ()))
    fresh_failure = bool(set(failed_tools) - seen)
    if failed_tools:
        agent["failed_tool_keys"] = sorted(seen | set(failed_tools))
    if repeated and stagnant >= policy.duplicate_limit:
        return "duplicate_calls"
    if policy.mode == "auto" and budget.remaining_wall_clock_ms <= budget.round_cost_ms:
        return "insufficient_round_time"
    if budget.at_target or stagnant >= policy.stagnant_limit:
        # 有过实质进展且仍有具体缺口时，首次失败的工具可换路一次。改参数不算换路。
        if (policy.mode == "auto" and not repeated and fresh_failure and agent.get("route_credit")
                and stagnant <= policy.stagnant_limit and budget.can_replan()):
            agent["route_credit"] = False
            agent["progress_signal"] = "change_route"
            agent["progress_hint"] = "仍有明确缺项。请用不同的授权方法核实，无法补齐时结束或澄清。"
            return None
        if stagnant >= policy.stagnant_limit:
            return "stagnant_rounds"
        # 语义召回只能在下一轮看到结果。最多给一次探索机会，不为其追加时间。
        if agent.get("pending_discovery") and not agent.get("discovery_grace_used") and stagnant == 1:
            agent["discovery_grace_used"] = True
            return None
        return "no_progress_at_target"
    return None
