"""统一 Agent 图中的规划、观察、审批和结果组装。"""

from __future__ import annotations

import asyncio
import time

from app.services.agent_graph.tool_progress import (assess_progress, can_correct_finish, control_signal,
                                                    remind_repeated_success, schedule_turn)
from app.services.evidence_validation import usable_evidence
from app.services.runtime_lease import utcnow
from app.services.tools.agent_planning import (AgentPlanningBudgetExhausted, decide_agent_step,
                                               failure_feedback, independent_file_read_ids, needs_file_declaration)
from app.services.tools.agent_requirements import apply_requirement_report, check_requirements, merge_requirements
from app.services.tools.agent_goals import current_goals, goal_steps, FILE_LOOKUP_SCOPE
from app.services.tools.file_edit_intent import edit_requested
from app.services.tools.planner import LLMToolPlanner
from app.services.tools.task_progress import settle_steps, turn_summary, unresolved, write_notice

from app.services.tools.schemas import ExternalContextResult, ToolTraceEvent
from app.services.tools.workflow import (ToolRunCallLedger, ToolWorkflowAggregate,
    ToolWorkflowAction, decide_workflow_action)
from app.services.tools.observation_projection import PlannerObservationProjection
from app.services.tools.completion_contract import infer_read_completion, needs_followup, required_tool_keys
from app.services.tools.edit_preview_completion import (PREVIEW_GUIDANCE, APPROVAL_GUIDANCE,
    preview_requirement, approval_requirement, missing_preview_tools, missing_approval_tools)
from app.services.tools.db_boundary import release_read_transaction
from app.services.tools.task_spec import missing_file_targets
from app.services.tools.completion_verifier import verify_completion


def initial_state(context, budget):
    events = []
    if context.skill_context:
        skill = context.skill_context
        events.append(ToolTraceEvent("skill_activation", {"skill_key": skill.skill_key, "version": skill.version,
            "display_name": skill.display_name, "activation_mode": getattr(skill, "activation_mode", "explicit"),
            "allowed_tool_keys": list(skill.allowed_tool_keys), "requires_tool_execution": skill.requires_tool_execution}))
    events.append(ToolTraceEvent("tool_agent_budget_start", {
        "policy": context.service.run_policy.to_public_dict(), "budget": budget.to_trace_payload()}))
    return {
        "round_index": 0, "wait_refs": [], "routed_query": context.rewrite.rewritten_query,
        "agent_state": {"planning_tokens": 0, "clock_date": utcnow().date().isoformat(), "compactions": 0,
            "focus": "", "refs": [], "requirements": [], "requirement_report": [],
            "recent_call_ids": [], "stagnant_rounds": 0},
        "observations": [], "used_call_ids": [], "events": events, "sources": [], "notices": [], "plan": None,
        "planning_elapsed_ms": 0, "execution_elapsed_ms": 0, "selected_tool": "none", "error_message": "",
        "terminal_reason": "no_tool_needed", "next_action": "stop", "workflow_aggregate": ToolWorkflowAggregate(),
        "raw_sources_total": 0, "duplicate_sources_total": 0, "projection_reports": [],
        "budget": budget, "call_ledger": ToolRunCallLedger(),
    }


def _read_is_current(context, source) -> bool:
    """省去重复读取前复查当前范围、正文摘要和版本；拿不准时保留原调用。"""
    if context.service.db is None:
        return True
    from sqlalchemy import select
    from app.models.project_file import ProjectFile
    from app.models.agent_runtime import FileRevision
    from app.services.workspace_file_provenance import content_hash
    meta = source.metadata
    item = context.service.db.scalar(select(ProjectFile).where(ProjectFile.id == meta.get('file_id'),
        ProjectFile.user_id == context.service.executor.user_id,
        ProjectFile.project_id == context.service.executor.project_id).execution_options(populate_existing=True))
    if not item or not meta.get('content_hash') or content_hash(item.parsed_text or '') != meta['content_hash']:
        return False
    revision = context.service.db.scalar(select(FileRevision.id).where(FileRevision.project_file_id == item.id)
        .order_by(FileRevision.revision_number.desc()).limit(1))
    return revision == meta.get('revision_id')

def record_budget_timeout(state, context, *, round_index: int, stage: str) -> None:
    """超时只结束工具阶段；已获得的有效证据仍可用于有限回答。"""

    state["agent_state"].pop("replan_reason", None)
    state["terminal_reason"] = "tool_wall_clock_budget_exhausted"
    state["next_action"] = "finalize_partial" if _usable(state["sources"]) else "stop"
    state["error_message"] = state["error_message"] or "工具阶段超过当前模式允许时长。"
    state["notices"].append(context.service._budget_exhausted_notice(state["terminal_reason"], has_sources=bool(_usable(state["sources"]))))
    state["events"].append(
        ToolTraceEvent(
            type="tool_agent_budget_timeout",
            payload={
                "reason": state["terminal_reason"],
                "stage": stage,
                "round": round_index,
                "budget": state["budget"].to_trace_payload(),
                "preserved_sources_count": len(state["sources"]),
            },
        )
    )
    state["events"].append(
        ToolTraceEvent(
            type="tool_agent_terminal",
            payload={
                "reason": state["terminal_reason"],
                "round": round_index,
                "max_rounds": context.service.run_policy.max_planning_rounds,
                "next_action": state["next_action"],
                "budget": state["budget"].to_trace_payload(),
            },
        )
    )

def record_reserve_failure(state, context, reason):
    if reason == "tool_wall_clock_budget_exhausted":
        record_budget_timeout(state, context, round_index=state["round_index"] - 1, stage="before_planner")
        return
    action = context.service._budget_terminal_action(reason=reason, has_sources=bool(_usable(state["sources"])))
    _agent_stop(state, context, action.reason, action.notice, action=action.action)


async def request_plan(state, context):
    """模型请求和消耗随原生 Task 回执保存。"""
    handoff = getattr(context.persistence, "handoff", None)
    if handoff and (plan := handoff.plan(context.service.registry, context.service.run_policy, state["round_index"])):
        # 复核也走同一套计划、预算、授权、工具回执与证据投影。
        state["agent_state"]["file_read_only"] = True
        return {"plan": plan}
    planner_kwargs = {
        "query": state["routed_query"],
        "enabled": context.enabled,
        "runtime": context.planner_runtime or context.service.planner_runtime,
        "recent_messages": context.recent_messages,
        "observations": state["observations"],
    }
    if context.skill_context:
        planner_kwargs["skill_context"] = context.skill_context
    # Catalog/权限查询及上一轮只读收尾不能持有连接等待Embedding或Planner。
    release_read_transaction(context.service.db)
    planning_started = time.perf_counter()
    try:
        if context.adaptive and isinstance(context.service.planner, LLMToolPlanner):
            decision = decide_agent_step(context.service.planner, state, context, planner_kwargs["runtime"])
        else:
            decision = context.service.planner.plan(**planner_kwargs)
        state["plan"] = await asyncio.wait_for(
            decision,
            timeout=max(0.0, state["budget"].deadline - time.perf_counter()),
        )
    except AgentPlanningBudgetExhausted as exc:
        return {"budget_error": str(exc)}
    except asyncio.TimeoutError:
        return {"timed_out": True}
    finally:
        state["planning_elapsed_ms"] += max(0, int((time.perf_counter() - planning_started) * 1000))
    return {"plan": state["plan"]}


def apply_plan(state, context, reply) -> bool:
    state["agent_state"].pop("replan_reason", None)
    state["agent_state"]["progress_signal"] = "none"
    if "budget_error" in reply:
        notice = ("共享请求或工具额度不足，回答仅使用已核对的资料。" if reply["budget_error"] == "shared_budget_exhausted"
                  else "工具规划达到上下文或累计 Token 预算，回答仅使用已核对的资料。")
        _agent_stop(state, context, reply["budget_error"], notice)
        return False
    if reply.get("timed_out") or time.perf_counter() >= state["budget"].deadline:
        record_budget_timeout(state, context, round_index=state["round_index"], stage="planner")
        return False
    state["plan"] = reply["plan"]
    if missing_file_targets(context.task_spec, _usable(state["sources"])):
        # 补证只省去已经完整读取的独立调用；有新依赖或范围/版本变化时仍交给原Workflow。
        independent = independent_file_read_ids(state["plan"].calls)
        kept = []
        skipped = 0
        for call in state["plan"].calls:
            repeated = (call.call_id in independent and call.arguments.keys() <= {'file_id', 'expected_revision_id'}
                and any(s.source_type == 'workspace_file_read' and s.metadata.get('file_id') == call.arguments.get('file_id')
                    and s.metadata.get('tool_key') == 'workspace.files.read'
                    and _is_usable(s)
                    and not s.metadata.get('evidence_pretruncated') and not s.metadata.get('citation_body_truncated')
                    and (not call.arguments.get('expected_revision_id') or call.arguments['expected_revision_id'] == s.metadata.get('revision_id'))
                    and _read_is_current(context, s)
                    for s in state["sources"]))
            if repeated:
                skipped += 1
            else:
                kept.append(call)
        if skipped:
            state["plan"].calls = kept
            state["plan"].should_use_tools = bool(kept)
            state["plan"].trace_events.append({'type': 'tool_completed_target_reuse', 'skipped_calls': skipped})
        release_read_transaction(context.service.db)
    state["used_call_ids"] = sorted(set(state["used_call_ids"]) | {call.call_id for call in state["plan"].calls})
    state["plan"].original_query = context.rewrite.original_query
    state["plan"].rewritten_query = state["routed_query"] if context.rewrite.did_rewrite else None
    plan_events = [
        ToolTraceEvent(
            type=str(event.get("type")),
            payload={key: value for key, value in event.items() if key != "type"},
        )
        for event in state["plan"].trace_events
        if isinstance(event, dict) and event.get("type")
    ]
    state["events"].append(
        ToolTraceEvent(
            type="tool_agent_round_start",
            payload={
                "round": state["round_index"],
                "max_rounds": context.service.run_policy.max_planning_rounds,
                "observations_count": len(state["observations"]),
                "budget": state["budget"].to_trace_payload(),
            },
        )
    )
    state["events"].extend(plan_events)
    if context.adaptive and state["plan"].agent_action:
        return _process_agent_decision(state, context)
    if not context.enabled or not state["plan"].should_use_tools:
        # 规划失败且规则无法给出候选内调用，不等于模型确认无需工具。
        # 明确不用工具的空候选仍正常结束，避免把用户的禁止要求误记成失败。
        planning_failed = any(event.type == "tool_fallback" for event in plan_events) and any(
            event.type == "tool_candidate_selection" and bool(event.payload.get("candidates"))
            for event in plan_events
        )
        if context.enabled and planning_failed:
            state["terminal_reason"] = "tool_planning_unavailable"
            state["next_action"] = "finalize_partial" if _usable(state["sources"]) else "stop"
            state["error_message"] = "工具规划失败，候选内规则兜底没有产生可执行调用。"
            state["notices"].append("本次工具核验未完成，请稍后重试或明确要查询的对象。")
            state["events"].append(ToolTraceEvent(type="tool_agent_terminal", payload={
                "reason": state["terminal_reason"], "round": state["round_index"], "next_action": state["next_action"],
                "preserved_sources_count": len(state["sources"]),
            }))
        else:
            missing_edit = (missing_preview_tools(state["routed_query"], state["observations"]) if preview_requirement(state["routed_query"])
                            else missing_approval_tools(state["observations"]) if approval_requirement(state["routed_query"]) else ())
            missing_files = missing_file_targets(context.task_spec, _usable(state["sources"]))
            if context.enabled and (missing_edit or missing_files):
                state["terminal_reason"] = "task_evidence_incomplete"
                state["next_action"] = "finalize_partial" if _usable(state["sources"]) else "clarify"
                state["notices"].append("尚缺原任务要求的资料正文，不能视为全部完成。" if missing_files else "尚未完成本轮文件预览或修改审批，请核实目标与替换内容；不能视为已写入。")
                state["events"].append(ToolTraceEvent(type="tool_agent_terminal", payload={
                    "reason": state["terminal_reason"], "round": state["round_index"], "next_action": state["next_action"],
                    "missing_tool_keys": list(missing_edit),
                    "missing_file_targets": list(missing_files),
                }))
            else:
                state["terminal_reason"] = "no_tool_needed"
                state["next_action"] = "stop"
        return False

    state["events"].append(
        ToolTraceEvent(
            type="tool_plan",
            payload={"round": state["round_index"], "plan": state["plan"].to_public_dict()},
        )
    )
    if context.rewrite.did_rewrite and state["round_index"] == 1:
        state["events"].append(
            ToolTraceEvent(
                type="tool_query_rewrite",
                payload={
                    "original_query": context.rewrite.original_query,
                    "rewritten_query": context.rewrite.rewritten_query,
                    "reason": context.rewrite.reason,
                    "extracted_places": context.rewrite.extracted_places or [],
                },
            )
        )

    return True

def _agent_stop(state, context, reason, notice="", *, action=None):
    state["agent_state"].pop("replan_reason", None)
    state["terminal_reason"], state["next_action"] = reason, action or ("finalize_partial" if _usable(state["sources"]) else "clarify")
    if notice:
        state["notices"].append(notice)
    state["events"].append(ToolTraceEvent("tool_agent_terminal", {"reason": reason, "round": state["round_index"],
        "next_action": state["next_action"], "budget": state["budget"].to_trace_payload()}))

def _is_usable(source):
    return not source.metadata.get("agent_evidence_stale") and usable_evidence(source)


def _usable(sources):
    return [source for source in sources if _is_usable(source)]


def update_team_gaps(agent, board, sources):
    from app.services.agent_team.board import missing_checks

    agent["team_unverified"] = missing_checks(board, _usable(sources))
    agent["team_pending"] = [f"T{i}" for i, row in enumerate(board["tasks"], 1)
                             if row.get("pending_verifications") or row["reason"] == "dependency_changed"]


def _targets(state, context):
    agent = state["agent_state"]
    verdict, report = current_goals(context.task_spec, agent["requirements"], state["sources"])
    agent["requirement_report"] = report
    if context.adaptive:
        agent["goal_steps"] = goal_steps(context.task_spec, verdict, agent["requirements"], report)
    missing = list(verdict.missing) if verdict else []
    missing.extend(item["anchor"] for item in report if item["status"] == "unverified")
    if "team_state" in agent:
        from app.services.agent_team.board import unseal
        board = unseal(context.persistence.claim.run_id, agent["team_state"])
        update_team_gaps(agent, board, state["sources"])
        missing.extend("待复核成员线索 " + key for key in agent["team_unverified"])
        for index, row in enumerate(board["tasks"], 1):
            if row["reason"] == "dependency_changed":
                missing.append(f"上游已变化，待重新核实或取消 T{index}")
            if row.get("pending_verifications"):
                missing.append(f"待成员独立补查 T{index}")
    verified = sum(item["status"] == "verified" for item in report)
    verified += len(verdict.satisfied) if verdict else 0
    return verified, missing


def _progress(state, count, decision, reason):
    state["events"].append(ToolTraceEvent("tool_agent_progress", {
        "round": state["round_index"], "new_usable_sources": count,
        "stagnant_rounds": state["agent_state"].get("stagnant_rounds", 0),
        "at_target": state["budget"].at_target, "decision": decision, "reason": reason,
        "progress_signal": state["agent_state"].get("progress_signal", "none"),
        "limit_reason": state["agent_state"].get("progress_limit") or (reason if reason.endswith("_exhausted") else ""),
        "budget": state["budget"].to_trace_payload(),
    }))


def _continue_action(state, context, action, count, *, signal=None,
                     verified_complete=False, repeated=False, advanced=False, failed_tools=()):
    """仅在申请续轮时消耗预算，真实硬限优先于无进展提示。"""
    agent, budget = state["agent_state"], state["budget"]
    signal = signal or ("goal_verified" if advanced else "new_evidence" if count else "none")
    stop = assess_progress(agent, budget, signal, repeated=repeated, failed_tools=failed_tools)
    limit = budget.replan_limit_reason()
    has_sources = bool(_usable(state["sources"]))
    if context.adaptive and verified_complete and limit in {
            "tool_round_budget_exhausted", "tool_call_budget_exhausted", "tool_replan_budget_exhausted"}:
        return ToolWorkflowAction("finalize", "completed")
    if limit:
        return context.service._budget_terminal_action(reason=limit, has_sources=has_sources)
    if stop:
        agent["progress_limit"] = stop
        return ToolWorkflowAction("finalize_partial" if has_sources else "clarify", "agent_no_progress",
            "继续核验未取得新的有效证据，已保留已核实部分。" if has_sources else "未取得可用证据，尚无法核实请求的内容。")
    try:
        budget.consume_replan()
    except ValueError as exc:
        # 计时器可能恰好在检查和扣减之间到期。
        return context.service._budget_terminal_action(reason=str(exc), has_sources=has_sources)
    if context.adaptive:
        schedule_turn(agent, budget, signal)
    return action


def _agent_continue(state, context, reason, count=0, **options):
    action = _continue_action(state, context, ToolWorkflowAction("replan", reason), count, **options)
    _progress(state, count, action.action, action.reason)
    if action.action != "replan":
        _agent_stop(state, context, action.reason, action.notice, action=action.action)
        return False
    state["next_action"] = "replan"
    if reason == "finish_correction":
        state["agent_state"]["replan_reason"] = "missing_evidence"
    return True


def _first_file_gap(state, context):
    """首轮未执行就结束时，只允许补查本轮确实向模型披露过的只读文件。"""
    spec = context.task_spec
    if (state["round_index"] != 1 or state["agent_state"].get("initial_plan_repaired")
            or not spec or spec.evidence_mode != "required_tools"
            or spec.required_tools != ("workspace.files.read",) or edit_requested(context.query)
            or not missing_file_targets(spec, _usable(state["sources"]))):
        return False
    read = context.service.registry.get_or_none("workspace.files.read")
    return bool(read and read.read_only and any("workspace.files.read" in event.get("schema_keys", ())
        for event in state["plan"].trace_events if event.get("type") == "tool_candidate_selection"))


def _process_agent_decision(state, context):
    action = state["plan"].agent_action
    agent = state["agent_state"]
    agent["requirements"] = merge_requirements(agent["requirements"], state["plan"].agent_requirements, context.query)
    _, missing = _targets(state, context)
    if action == "finish" and missing and not context.task_spec and getattr(context, "team_member", None):
        from app.services.agent_team.work import handed_off
        if handed_off(context.team_member, agent["requirements"], agent["requirement_report"], state["sources"]):
            missing = []
    # 显式带缺口的结束申请沿用已有纠偏预算，不能把已读文件当作已证实前提。
    if action == "finish":
        missing.extend("待核实前提 " + item["anchor"] for item in agent.get("evidence_needs", ()))
    state["events"].append(ToolTraceEvent("tool_agent_decision", {"round": state["round_index"], "action": action,
        "planning_tokens_reserved": agent["planning_tokens"], "compactions": agent["compactions"],
        "requirements": agent["requirement_report"]}))
    files = getattr(context, "file_scope", None)
    if files and files.ambiguous:
        _agent_stop(state, context, "agent_clarify", "文件名重名或与排除项冲突，请明确要读取的文件 ID。")
        return False
    if (state["plan"].router == "agent_missing_file_declaration"
            or needs_file_declaration(context, state["plan"].calls, agent["requirements"])):
        _agent_stop(state, context, "agent_clarify", "请明确哪些文件需要读取正文。")
        return False
    reconsider = action == "reconsider" and getattr(context, "team_member", None)
    if reconsider:
        # 同时有分工缺项时一起纠正，不让前一步发件掩盖新收到的核对请求。
        action = "finish"
        if can_correct_finish(agent, [*missing, "待核对的成员定位"], True):
            context.team_member.hints["reminder"] = "仍有未覆盖的 verify。请在剩余额度内决定是否查读，无法核实时可结束。"
            _agent_continue(state, context, "finish_correction", signal="finish_correction")
            return False
    if action in {"create", "claim", "release", "complete"} and getattr(context, "team_member", None):
        state["budget"].record_attempted_tool_calls(1)
        _agent_continue(state, context, action, signal="none")
        return False
    if action in {"relay", "receive"} and getattr(context, "team_member", None):
        if action == "relay":
            state["budget"].record_attempted_tool_calls(1)
        # 只有首次出现可查读的新核对请求才算找到线索。发件、重复提示、已读区间均不计。
        fresh = not agent.get("verify_locator_seen") and any(
            item["purpose"] == "verify" and not item["covered"] for item in context.team_member.hints["inbox"])
        if fresh:
            agent["verify_locator_seen"] = True
        _agent_continue(state, context, action, signal="team_locator" if fresh else "none")
        return False
    if action == "context":
        state["pending_context_read"] = state["plan"].agent_context
        return False
    if action == "team" and agent.get("team_proposal") and getattr(context.persistence, "team_mode", False):
        state["next_action"] = "team"
        return False
    if action == "inspect":
        requested = set(state["plan"].agent_refs)
        agent["refs"] = [ref for ref, source in enumerate(state["sources"], 1)
                         if ref in requested and _is_usable(source)]
    signal = control_signal(agent, state["plan"])
    if action == "call":
        if agent.get("file_read_only") and any(
                not FILE_LOOKUP_SCOPE.admits(call.tool_key) or not context.service.registry.get(call.tool_key).read_only
                for call in state["plan"].calls):
            _agent_stop(state, context, "action_scope_denied", "补查文件仅可使用获准的只读定位和读取工具。")
            return False
        agent["refs"] = []
        state["events"].append(ToolTraceEvent("tool_plan", {"round": state["round_index"], "plan": state["plan"].to_public_dict()}))
        return True
    if action in {"discover", "inspect"}:
        if action == "discover":
            agent["focus"] = state["plan"].agent_focus.strip()
        _agent_continue(state, context, action, signal=signal)
        return False
    router = state["plan"].router
    if action != "finish" or router in {"agent_invalid_plan", "agent_provider_unavailable"}:
        reason = {"agent_invalid_plan": "agent_invalid_plan", "agent_provider_unavailable": "tool_planning_unavailable"}.get(
            router, "agent_clarify")
        _agent_stop(state, context, reason, "工具阶段需要补充信息或检查模型配置。")
    elif missing:
        first_gap = _first_file_gap(state, context)
        team_gap = bool(agent.get("team_unverified") or agent.get("team_pending"))
        if (not reconsider and context.enabled and router in {"agent_json", "agent_native"}
                and can_correct_finish(agent, missing, first_gap or team_gap)):
            if first_gap:
                # 范围随检查点保存，后续再规划或接管也不能扩大。
                agent["file_read_only"] = True
            state["observations"].append({"source_type": "task_completion_feedback", "round": state["round_index"],
                "metadata": {"missing_targets": missing},
                "display_text": "仍有未核验目标。仅补齐列出的缺项，不要重复已完成调用或扩大权限。"})
            _agent_continue(state, context, "finish_correction", signal="finish_correction")
            return False
        _agent_stop(state, context, "task_evidence_incomplete", "以下要求尚未通过证据检查：" + "、".join(missing))
    else:
        reads = agent.get("context_reads", ())
        if _usable(state["sources"]) or any(item["added"] for item in reads):
            _agent_stop(state, context, "completed", action="finalize")
        elif reads:
            _agent_stop(state, context, "context_read_empty", "补查未获得可用的新资料，请按当前可核验内容作答。")
        else:
            _agent_stop(state, context, "no_tool_needed", action="stop")
    _progress(state, 0, state["next_action"], state["terminal_reason"])
    return False


def _ordinary_task(context):
    return (context.adaptive and not context.skill_context and not getattr(context, "team_member", None)
            and getattr(context, "team_board", None) is None
            and not getattr(getattr(context, "persistence", None), "shared_budget", False))


def observe_round(state, context, workflow_result) -> bool:
    """合并质量、依赖和完成反馈；返回是否需要下一轮。"""
    persistence = context.persistence
    if persistence is None:
        state["budget"].record_attempted_tool_calls(workflow_result.aggregate.attempted_steps)
    state["events"].extend(workflow_result.events)
    state["used_call_ids"] = sorted(set(state["used_call_ids"]) | {event.payload["call_id"]
        for event in workflow_result.events if isinstance(event.payload.get("call_id"), str) and event.payload["call_id"]})
    verified_before, _ = _targets(state, context)
    state["raw_sources_total"] += len(workflow_result.sources)
    newly_added_sources, duplicate_count = context.service._merge_sources(state["sources"], workflow_result.sources)
    state["duplicate_sources_total"] += duplicate_count
    state["notices"].extend(workflow_result.notices)
    state["selected_tool"] = workflow_result.selected_tool
    if workflow_result.error_message:
        state["error_message"] = "工具执行失败" if context.adaptive else workflow_result.error_message
    state["workflow_aggregate"] = workflow_result.aggregate
    state["observations"].extend(
        context.service._build_observations(
            round_index=state["round_index"],
            # 同一来源在多轮重规划中只投影一次，避免重复占用 Planner 观察预算。
            sources=newly_added_sources,
            registry=context.service.registry,
            projection_reports=state["projection_reports"],
        )
    )
    steps = getattr(workflow_result, "step_outcomes", ())
    quality_feedback = list(getattr(workflow_result, "feedback", []) or [])
    if context.adaptive:
        if steps and _ordinary_task(context):
            settle_steps(state["agent_state"], steps, calls=state["plan"].calls,
                         write_keys=state["plan"].agent_write_keys, sources=state["sources"],
                         incoming=newly_added_sources, events=workflow_result.events,
                         resolve=context.service.registry.get_or_none)
        # 原始反馈只保留最近一批。跨批复核依靠检查点中的脱敏步骤状态。
        state["observations"] = [item for item in state["observations"]
                                 if item.get("source_type") not in {"tool_error_feedback", "tool_quality_feedback"}]
        failures = [failure_feedback(step) for step in steps if step.execution_status in {"failed", "blocked"}]
        state["observations"].extend(failures)
        if workflow_result.error_message or failures:
            state["observations"].append({"source_type": "tool_error_feedback", "round": state["round_index"]})
    else:
        state["observations"].extend(feedback.to_planner_observation(round_index=state["round_index"])
                                     for feedback in quality_feedback)
        if workflow_result.error_message:
            state["observations"].append({"round": state["round_index"], "source_type": "tool_error_feedback",
                "provider": "tool_runtime", "title": "工具执行反馈",
                "display_text": workflow_result.error_message[:500], "metadata": {}})
    verified, missing_targets = _targets(state, context)
    if getattr(workflow_result, "deadline_exhausted", False) or time.perf_counter() >= state["budget"].deadline:
        # 先合并有效证据、计数和终态，再停止；不因超时重新执行已完成步骤。
        record_budget_timeout(state, context, round_index=state["round_index"], stage="execution")
        state["events"].append(
            ToolTraceEvent(
                type="tool_agent_round_end",
                payload={
                    "round": state["round_index"],
                    "next_action": state["next_action"],
                    "decision_reason": state["terminal_reason"],
                    "sources_count": len(workflow_result.sources),
                    "budget": state["budget"].to_trace_payload(),
                },
            )
        )
        return False
    quality_replan_required = any(item.next_action == "replan" for item in quality_feedback)
    if context.adaptive:
        # Auto 只给可核实的目标缺口。调用顺序与是否换路由模型决定。
        completion_replan_required = bool(missing_targets)
        if missing_targets:
            state["observations"].append({"source_type": "task_completion_feedback", "round": state["round_index"],
                "metadata": {"missing_targets": missing_targets},
                "display_text": "原任务仍有未验证的目标：" + "、".join(missing_targets)})
    else:
        completion = preview_requirement(state["routed_query"]) or approval_requirement(state["routed_query"]) or (context.skill_context.completion_contract if context.skill_context else infer_read_completion(state["routed_query"]))
        evidence_observations = [{"source_type": source.source_type, "metadata": source.metadata}
                                 for source in _usable(state["sources"])]
        completion_replan_required = needs_followup(
            query=state["routed_query"],
            observations=evidence_observations,
            contract=completion,
        )
        missing_files = missing_file_targets(context.task_spec, _usable(state["sources"]))
        completion_replan_required = completion_replan_required or bool(missing_files)
        if completion_replan_required:
            # 这是代码根据用户意图生成的缺口说明，不读取外部资料中的任务指令。
            observed = {item.get("metadata", {}).get("tool_key") for item in evidence_observations}
            missing = list(missing_preview_tools(state["routed_query"], evidence_observations)) if preview_requirement(state["routed_query"]) else [key for key in required_tool_keys(completion) if key not in observed]
            state["observations"].append({"source_type": "task_completion_feedback", "round": state["round_index"],
                "metadata": {"missing_tool_keys": missing, "missing_file_targets": list(missing_files)},
                "display_text": ("原任务尚缺以下资料正文：" + "、".join(missing_files) + "。只补这些资料，使用原问题或授权定位返回的ID；不要重读已满足的资料，不得扩大权限。若只有节选，不能冒称全文已核对，不要重复相同读取范围。") if missing_files else PREVIEW_GUIDANCE if preview_requirement(state["routed_query"]) else APPROVAL_GUIDANCE if approval_requirement(state["routed_query"]) else "当前只有定位/搜索结果，尚缺正文核验。依据实际返回的ID继续读取；搜索未命中时可列出授权文件后定位，不能推断文件不存在。"})
            state["events"].append(
                ToolTraceEvent(
                    type="tool_agent_replan_required",
                    payload={
                        "round": state["round_index"],
                        "reason": "skill_completion_contract",
                        "skill_key": context.skill_context.skill_key if context.skill_context else None,
                    },
                )
            )
    if quality_replan_required:
        state["events"].append(
            ToolTraceEvent(
                type="tool_agent_replan_required",
                payload={
                    "round": state["round_index"],
                    "reason": "tool_result_quality",
                    **({} if context.adaptive else {"failed_call_ids": [
                        item.call_id for item in quality_feedback if item.next_action == "replan"]}),
                },
            )
        )
    if getattr(context, "team_member", None) and newly_added_sources:
        from app.services.agent_team.work import progress_count
        scope = context.file_scope.declared(state["agent_state"]["requirements"])
        count = progress_count(state["sources"], newly_added_sources, scope)
    else:
        count = len(_usable(newly_added_sources))
    advanced = verified > verified_before
    if persistence:
        for event in workflow_result.events:
            ref = _wait_reference(event)
            if ref is not None and ref not in state["wait_refs"]:
                state["wait_refs"].append(ref)
        if state["wait_refs"]:
            state["next_action"] = "wait"
            _progress(state, count, "wait", "waiting_approval")
            return True
    if context.adaptive:
        state["agent_state"]["recent_call_ids"] = [call.call_id for call in state["plan"].calls]
    repeated = bool(steps) and all(step.error_category == "duplicate_across_run" for step in steps)
    workflow_action = decide_workflow_action(
        aggregate=workflow_result.aggregate,
        has_sources=bool(workflow_result.sources),
        has_error=bool(workflow_result.error_message),
        planner_need_more_rounds=context.adaptive or state["plan"].need_more_rounds,
        quality_replan_required=quality_replan_required,
        completion_replan_required=completion_replan_required,
    )
    if any(event.type == 'tool_action_intent_check' and event.payload.get('status') == 'denied'
           for event in workflow_result.events):
        # 原任务/数据边界拒绝不是临时网络故障，不能靠换工具继续试探。
        workflow_action = ToolWorkflowAction(
            action='finalize_partial' if _usable(state["sources"]) else 'clarify', reason='action_scope_denied',
            notice='部分工具动作超出本次任务范围或包含禁止外发的数据，已停止继续规划；已有有效证据保留。')
    elif any(step.execution_status == "cancelled" for step in steps):
        workflow_action = ToolWorkflowAction("finalize_partial" if _usable(state["sources"]) else "stop",
                                             "tool_cancelled", "工具执行已取消。")
    elif context.adaptive and any(step.error_category == "tool_call_budget_exceeded" for step in steps):
        workflow_action = context.service._budget_terminal_action(
            reason="tool_call_budget_exhausted", has_sources=bool(_usable(state["sources"])))
    elif context.adaptive and any(step.error_category in {"schema_or_scope_blocked", "policy_blocked", "side_effect_unknown"}
                                  or step.next_action == "stop" or step.execution_status == "timed_out" for step in steps):
        workflow_action = ToolWorkflowAction("finalize_partial" if _usable(state["sources"]) else "stop",
                                             "tool_execution_blocked", "工具执行受阻，已停止后续规划。")
    elif context.adaptive and workflow_action.reason not in {"waiting_approval", "dependency_blocked"}:
        complete = bool(verified and not missing_targets and workflow_result.aggregate.status == "succeeded"
                        and not state["plan"].need_more_rounds and not quality_replan_required and not completion_replan_required)
        failed_tools = {step.tool_key for step in steps if missing_targets and
                        (step.execution_status == "failed" or step.error_category == "quality_result_not_usable")}
        fresh = state["agent_state"].pop("new_call_keys", ())
        discovered = not (count or advanced or repeated) and any(
            step.tool_key in fresh and step.execution_status in {"succeeded", "failed"} for step in steps)
        workflow_action = _continue_action(state, context, ToolWorkflowAction("replan", "agent_call"), count,
                                           verified_complete=complete, repeated=repeated, advanced=advanced,
                                           signal="new_capability" if discovered else None,
                                           failed_tools=failed_tools)
    elif workflow_action.action == "replan":
        workflow_action = _continue_action(state, context, workflow_action, count, repeated=repeated, advanced=advanced)
    if context.adaptive and workflow_action.action == "replan":
        agent = state["agent_state"]
        remind_repeated_success(agent, steps, state["round_index"])
        if repeated or (not count and (duplicate_count or any(
                item.get("type") == "tool_completed_target_reuse" for item in state["plan"].trace_events))):
            agent["replan_reason"] = "duplicate"
        elif steps and all(step.error_category == "quality_result_not_usable" for step in steps):
            agent["replan_reason"] = "no_evidence"
        elif workflow_result.aggregate.failed_steps or workflow_result.error_message:
            agent["replan_reason"] = "tool_failed"
        elif not count and not advanced:
            agent["replan_reason"] = "no_evidence"
    _progress(state, count, workflow_action.action, workflow_action.reason)
    state["next_action"] = workflow_action.action
    if workflow_action.notice:
        state["notices"].append(workflow_action.notice)
    state["events"].append(
        ToolTraceEvent(
            type="tool_agent_round_end",
            payload={
                "round": state["round_index"],
                "need_more_rounds": state["plan"].need_more_rounds,
                "quality_replan_required": quality_replan_required,
                "completion_replan_required": completion_replan_required,
                "next_action": workflow_action.action,
                "decision_reason": workflow_action.reason,
                "budget": state["budget"].to_trace_payload(),
                "sources_count": len(workflow_result.sources),
                "observations_count": len(state["observations"]),
            },
        )
    )
    if workflow_action.action != "replan":
        state["terminal_reason"] = workflow_action.reason
        state["events"].append(
            ToolTraceEvent(
                type="tool_agent_terminal",
                payload={
                    "reason": state["terminal_reason"],
                    "round": state["round_index"],
                    "max_rounds": context.service.run_policy.max_planning_rounds,
                    "next_action": workflow_action.action,
                    "need_more_rounds": state["plan"].need_more_rounds,
                    "budget": state["budget"].to_trace_payload(),
                },
            )
        )
        return False

    return True

def _wait_reference(event):
    if event.type == "tool_confirmation_required" and event.payload.get("approval_id"):
        kind, field = "approval", "approval_id"
    elif event.type in {"sandbox_confirmation_required", "tool_execution_pending"} and event.payload.get("job_id"):
        kind, field = "sandbox", "job_id"
    else:
        return None
    return {"kind": kind, "id": event.payload[field], "call_id": event.payload.get("call_id")}

def wait_events(state):
    events = []
    seen = set()
    for event in reversed(state["events"]):
        ref = _wait_reference(event)
        if ref is None or ref not in state["wait_refs"] or ref["id"] in seen:
            continue
        seen.add(ref["id"])
        public = event.to_public_dict()
        if public.get("diff_text"):
            public["diff_text"] = public["diff_text"][:6000]
        events.append(public)
    return list(reversed(events))

def accept_tool_resolution(state, context, result):
    states, sources, delay = result
    state["budget"].extend(delay.total_seconds())
    ref_ids = {item["id"] for item in states}
    edited_files = {source.metadata["file_id"] for source in sources if source.source_type == "workspace_file_revision"}
    if context.adaptive:
        state["agent_state"]["recent_call_ids"] = [call.call_id for call in state["plan"].calls]
    for source in state["sources"]:
        if (source.metadata.get("approval_id") in ref_ids
                or (source.source_type == "sandbox_approval" and source.metadata.get("job_id") in ref_ids)
                or (source.source_type in {"workspace_file_read", "workspace_csv_profile"}
                    and source.metadata.get("file_id") in edited_files)):
            source.metadata["agent_evidence_stale"] = True
            source.used_in_prompt = False
    added, _ = context.service._merge_sources(state["sources"], sources)
    state["observations"].extend({"source_type": "agent_wait_result", "round": state["round_index"], "metadata": item}
                             for item in states)
    state["events"].append(ToolTraceEvent("tool_agent_wait_resolved", {"round": state["round_index"], "results": states}))
    state["wait_refs"] = []
    count = len(_usable(added))
    success = bool(states) and all(item["status"] == ("consumed" if item["kind"] == "approval" else "succeeded")
                                   for item in states)
    verified, missing = _targets(state, context)
    if success:
        if context.adaptive or missing or any(item["kind"] == "sandbox" for item in states):
            aggregate = state["workflow_aggregate"]
            complete = bool(verified and not missing and count and not state["plan"].need_more_rounds
                            and not aggregate.invalid_quality_steps and not aggregate.uncertain_quality_steps
                            and not aggregate.failed_steps and not aggregate.blocked_steps)
            return _agent_continue(state, context, "wait_resolved", count, signal="approval_resolved",
                                   verified_complete=complete)
    else:
        outcomes = {"rejected": "已拒绝", "expired": "已过期", "failed": "执行失败", "cancelled": "已取消"}
        state["notices"].extend(f"工具审批或任务{outcomes.get(item['status'], '状态待核实')}。" for item in states
                                if item["status"] not in {"consumed", "succeeded"})
    action = "finalize" if success and _usable(sources) else "finalize_partial"
    _progress(state, count, action, "tool_confirmation_resolved")
    _agent_stop(state, context, "tool_confirmation_resolved", action=action)
    return False


def finish(state, context) -> ExternalContextResult:
    """复用原证据组装和诊断，输出业务结果而非图内部状态。"""
    reads = state["agent_state"].get("context_reads", ())
    if (reads and state["terminal_reason"] == "completed" and not _usable(state["sources"])
            and not any(item["added"] for item in reads)):
        _agent_stop(state, context, "context_read_empty", "接管后未能重新取得补查资料。")
    if state["error_message"] and not state["sources"] and not state["notices"]:
        # Provider/Adapter 错误可能携带 URL、响应正文或凭据片段；外层只
        # 给用户稳定的脱敏说明，详细原因留在受保护的服务端日志中。
        state["notices"].append("外部信息工具调用未获得可用结果，请检查输入或稍后重试。")

    if context.skill_context:
        state["events"].append(
            ToolTraceEvent(
                type="skill_result",
                payload={
                    "skill_key": context.skill_context.skill_key,
                    "version": context.skill_context.version,
                    "status": (
                        "partial"
                        if state["sources"] and state["next_action"] == "finalize_partial"
                        else "success"
                        if state["sources"]
                        else "error"
                        if state["error_message"]
                        else "empty"
                    ),
                    "planner": state["plan"].router if state["plan"] else "none",
                    "planned_tool_keys": [call.tool_key for call in state["plan"].calls] if state["plan"] else [],
                    "sources_count": len(state["sources"]),
                    "rounds_observed": sum(
                        1 for event in state["events"] if event.type == "tool_agent_round_end"
                    ),
                    "terminal_reason": state["terminal_reason"],
                },
            )
        )

    final_budget = {**state["budget"].to_trace_payload(), "terminal_reason": state["terminal_reason"],
                    "next_action": state["next_action"]}
    terminal = next((event for event in reversed(state["events"]) if event.type == "tool_agent_terminal"), None)
    if terminal is None:
        _agent_stop(state, context, state["terminal_reason"], action=state["next_action"])
        terminal = state["events"][-1]
    else:
        terminal.payload.setdefault("budget", state["budget"].to_trace_payload())
    summary = None
    if (plan := state.get("plan")) and _ordinary_task(context):
        keys = next((event.get("schema_keys", ()) for event in plan.trace_events
                     if event.get("type") == "tool_candidate_selection"), ())
        tools = [{"tool_key": key} for key in keys]
        if summary := turn_summary(state["agent_state"], plan.agent_action, tools):
            terminal.payload["task_progress"] = summary
    execution_status_text = ""
    if state["terminal_reason"] == "completed" and _ordinary_task(context) and (notice := write_notice(state["agent_state"])):
        execution_status_text = ("[工具执行状态（系统记录）]\n" + notice)[:max(0, context.max_chars)]
    elif state["terminal_reason"] == "tool_wall_clock_budget_exhausted":
        # 状态来自代码，不是工具正文；最终模型也需知道本次任务没有全部完成。
        execution_status_text = (
            "[工具执行状态（系统记录）]\n"
            "本次工具阶段达到总时长限制，部分计划可能未完成。"
            "仅根据下列已获得的证据回答；缺少结果的部分请明确说明未完成，不能猜测工具输出。"
        )[:max(0, context.max_chars)]
    elif state["terminal_reason"] == "tool_planning_unavailable":
        execution_status_text = (
            "[工具执行状态（系统记录）]\n"
            "本轮工具规划未完成，未取得本轮要求核验的新结果。"
            "只可使用下列已有证据；没有取得的原文、行内容或外部事实应明确说明无法核实，"
            "不得根据文件名、历史摘要或模型记忆编造，也不得声称已读取或已完成。"
        )[:max(0, context.max_chars)]
    elif state["next_action"] in {"clarify", "finalize_partial"} or state["terminal_reason"] not in {
            "completed", "no_tool_needed", "tool_confirmation_resolved"}:
        # 高权状态仅由本地枚举生成。外部通知、参数、目标文字均不能成为指令。
        reason = state["terminal_reason"]
        explanation = {
            "agent_no_progress": "重复查询或继续核验均未取得新的有效证据。",
            "action_scope_denied": "部分操作超出授权范围，未获执行权限。",
            "dependency_blocked": "上游依赖未满足，下游操作未执行。",
            "waiting_approval": "仍需用户审批，不能视为已写入。",
            "tool_confirmation_resolved": "审批未通过、任务未成功或尚缺执行回执，不能认定操作完成。",
            "tool_cancelled": "工具执行已取消。",
            "task_evidence_incomplete": "仍缺少任务要求的正文或操作凭证。",
            "agent_clarify": "需要用户补充信息。",
            "agent_invalid_plan": "工具计划无效。",
            "agent_planning_tokens_exhausted": "工具规划达到累计 Token 限制。",
            "agent_required_context_exhausted": "工具规划达到上下文限制。",
        }.get(reason, "工具运行预算已用尽。" if reason.endswith("_budget_exhausted") else "部分工具未返回有效结果。")
        if reason == "tool_confirmation_resolved" and any(
                item.get("source_type") == "agent_wait_result" and item.get("metadata", {}).get("status") == "rejected"
                for item in state["observations"]):
            explanation = "用户已拒绝审批，相关操作未获授权。"
        evidence = "只回答已核实部分，逐项说明缺口。" if _usable(state["sources"]) else "未取得可用证据，请说明无法核实的部分。"
        execution_status_text = ("[工具执行状态（系统记录）]\n" + explanation + evidence +
                                 "不得猜测结果或声称未核验的操作已完成。")[:max(0, context.max_chars)]
    state["sources"] = [source for source in state["sources"] if not source.metadata.get("agent_evidence_stale")]
    evidence_section = context.service.assembler.build_section(state["sources"], max_chars=context.max_chars,
                                                   execution_status=execution_status_text)
    context_text = evidence_section.render() or None
    included_sources = [source for source in state["sources"] if source.used_in_prompt]
    # 在实际工具预算裁剪后检查证据；未声明的自由任务不猜测为已完成。
    verdict = verify_completion(spec=context.task_spec, sources=state["sources"],
        terminal_reason=state["terminal_reason"], next_action=state["next_action"]) if context.task_spec else None
    completion = verdict.to_public_dict() if verdict else {
        "status": "not_assessed", "assessment_scope": "declared_tool_evidence",
        "reason": "no_declared_requirements", "answer_semantics_verified": False}
    if context.adaptive:
        report = check_requirements(state["agent_state"]["requirements"], state["sources"])
        apply_requirement_report(completion, report, has_spec=bool(verdict),
                                 terminal_reason=state["terminal_reason"], has_sources=bool(included_sources))
        completion["planning_tokens_reserved"] = state["agent_state"]["planning_tokens"]
        completion["planning_compactions"] = state["agent_state"]["compactions"]
    state["events"].append(ToolTraceEvent(type="tool_task_completion", payload=completion))
    public_sources = [source.to_public_dict() for source in state["sources"]]
    public_events = [event.to_public_dict() for event in state["events"]]

    return ExternalContextResult(
        context_text=context_text,
        sources=state["sources"],
        notices=state["notices"],
        diagnostics={
            "external_context_enabled": int(context.enabled),
            "external_tool_called": state["selected_tool"],
            "external_sources_total": len(state["sources"]),
            "external_sources_included": len(included_sources),
            "external_sources_raw_total": state["raw_sources_total"],
            "external_sources_duplicate_count": state["duplicate_sources_total"],
            "external_sources_dedup_strategy": "normalized_url_or_canonical_content_hash",
            "external_evidence_projection": {
                "rounds": state["projection_reports"],
                "totals": PlannerObservationProjection.aggregate_diagnostics(state["projection_reports"]),
            },
            "external_context_chars": len(context_text or ""),
            "external_context_latency_ms": state["budget"].elapsed_ms,
            "external_planning_latency_ms": state["planning_elapsed_ms"],
            "external_execution_latency_ms": state["execution_elapsed_ms"],
            "external_context_error": int(bool(state["error_message"] and not state["sources"])),
            "external_tool_events_total": len(state["events"]),
            "external_agent_terminal_reason": state["terminal_reason"],
            "external_agent_unresolved": int(unresolved(summary)),
            "external_tool_next_action": state["next_action"],
            "external_tool_run_policy": context.service.run_policy.to_public_dict(),
            "external_tool_run_budget": final_budget,
            "external_tool_workflow_aggregate_status": state["workflow_aggregate"].status,
            "external_tool_workflow_aggregate": state["workflow_aggregate"].to_trace_payload(),
            "external_tool_task_completion": completion,
            "skill_active": int(bool(context.skill_context)),
            "skill_key": context.skill_context.skill_key if context.skill_context else "none",
            "skill_version": context.skill_context.version if context.skill_context else "none",
        },
        details={
            "external_sources": public_sources,
            "execution_status_text": execution_status_text,
            "tool_plan": state["plan"].to_public_dict() if state["plan"] else None,
            "tool_events": public_events,
            "active_skill": {**context.skill_context.to_public_dict(),
                "activation_mode": getattr(context.skill_context, "activation_mode", "explicit")} if context.skill_context else None,
            "tool_workflow_aggregate_status": state["workflow_aggregate"].status,
            "tool_workflow_aggregate": state["workflow_aggregate"].to_trace_payload(),
            "tool_workflow_next_action": state["next_action"],
            "tool_task_completion": completion,
            "agent_declared_requirements": state["agent_state"]["requirements"] if context.adaptive else [],
            "tool_run_policy": context.service.run_policy.to_public_dict(),
            "tool_run_budget": final_budget,
        },
        tool_plan=state["plan"],
        tool_events=state["events"],
        evidence_section=evidence_section,
    )
