"""统一 Agent 图中的规划、观察、审批和结果组装。"""

from __future__ import annotations

import asyncio
import time

from app.services.runtime_lease import utcnow
from app.services.tools.agent_planning import AgentPlanningBudgetExhausted, decide_agent_step
from app.services.tools.agent_requirements import check_requirements, merge_requirements
from app.services.tools.planner import LLMToolPlanner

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
            "display_name": skill.display_name, "activation_mode": "explicit",
            "allowed_tool_keys": list(skill.allowed_tool_keys), "requires_tool_execution": skill.requires_tool_execution}))
    events.append(ToolTraceEvent("tool_agent_budget_start", {
        "policy": context.service.run_policy.to_public_dict(), "budget": budget.to_trace_payload()}))
    return {
        "round_index": 0, "wait_refs": [], "routed_query": context.rewrite.rewritten_query,
        "agent_state": {"planning_tokens": 0, "clock_date": utcnow().date().isoformat(), "compactions": 0,
            "focus": "", "refs": [], "control_history": [], "requirements": [], "requirement_report": [],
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

    state["terminal_reason"] = "tool_wall_clock_budget_exhausted"
    state["next_action"] = "finalize_partial" if state["sources"] else "stop"
    state["error_message"] = state["error_message"] or "工具阶段超过当前模式允许时长。"
    state["notices"].append(context.service._budget_exhausted_notice(state["terminal_reason"], has_sources=bool(state["sources"])))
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

def reserve_round(state, context) -> bool:
    """在模型调用前记录本轮预算，便于接管时继续同一个已分配的轮次。"""
    state["round_index"] = state["budget"].planning_rounds_used + 1
    try:
        state["budget"].begin_round()
    except ValueError as exc:
        state["terminal_reason"] = str(exc)
        if state["terminal_reason"] == "tool_wall_clock_budget_exhausted":
            record_budget_timeout(state, context, round_index=state["round_index"] - 1, stage="before_planner")
            return False
        if context.adaptive:
            _agent_stop(state, context, state["terminal_reason"], context.service._budget_exhausted_notice(state["terminal_reason"], has_sources=bool(state["sources"])))
            return False
        state["next_action"] = "stop"
        state["notices"].append(context.service._budget_exhausted_notice(state["terminal_reason"], has_sources=bool(state["sources"])))
        state["events"].append(
            ToolTraceEvent(
                type="tool_agent_terminal",
                payload={
                    "reason": state["terminal_reason"],
                    "round": state["round_index"] - 1,
                    "max_rounds": context.service.run_policy.max_planning_rounds,
                    "next_action": state["next_action"],
                    "budget": state["budget"].to_trace_payload(),
                },
            )
        )
        return False
    return True

async def request_plan(state, context):
    """模型请求和消耗随原生 Task 回执保存。"""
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
    if "budget_error" in reply:
        _agent_stop(state, context, reply["budget_error"], "工具规划达到上下文或累计 Token 预算，回答仅使用已核对的资料。")
        return False
    if reply.get("timed_out") or time.perf_counter() >= state["budget"].deadline:
        record_budget_timeout(state, context, round_index=state["round_index"], stage="planner")
        return False
    state["plan"] = reply["plan"]
    if missing_file_targets(context.task_spec, state["sources"]):
        # 补证只省去已经完整读取的独立调用；有新依赖或范围/版本变化时仍交给原Workflow。
        depended = {key for call in state["plan"].calls for key in call.depends_on}
        depended.update(binding.source_call_id for call in state["plan"].calls for binding in call.result_bindings)
        kept = []
        skipped = 0
        for call in state["plan"].calls:
            repeated = (call.tool_key == 'workspace.files.read' and call.call_id not in depended
                and not call.result_bindings and not call.arguments.get('start_line')
                and not call.arguments.get('max_lines')
                and any(s.source_type == 'workspace_file_read' and s.metadata.get('file_id') == call.arguments.get('file_id')
                    and s.metadata.get('tool_key') == 'workspace.files.read'
                    and s.used_in_prompt and s.display_text.strip() and not s.metadata.get('empty_reason')
                    and s.metadata.get('quality_status', 'valid') == 'valid'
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
    used_ids = set(state["used_call_ids"])
    state["plan"] = context.service._scope_plan_call_ids(state["plan"], state["round_index"], used_ids)
    state["used_call_ids"] = sorted(used_ids)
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
            state["next_action"] = "finalize_partial" if state["sources"] else "stop"
            state["error_message"] = "工具规划失败，候选内规则兜底没有产生可执行调用。"
            state["notices"].append("本次工具核验未完成，请稍后重试或明确要查询的对象。")
            state["events"].append(ToolTraceEvent(type="tool_agent_terminal", payload={
                "reason": state["terminal_reason"], "round": state["round_index"], "next_action": state["next_action"],
                "preserved_sources_count": len(state["sources"]),
            }))
        else:
            missing_edit = (missing_preview_tools(state["routed_query"], state["observations"]) if preview_requirement(state["routed_query"])
                            else missing_approval_tools(state["observations"]) if approval_requirement(state["routed_query"]) else ())
            missing_files = missing_file_targets(context.task_spec, state["sources"])
            if context.enabled and (missing_edit or missing_files):
                state["terminal_reason"] = "task_evidence_incomplete"
                state["next_action"] = "finalize_partial" if state["sources"] else "clarify"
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
    state["terminal_reason"], state["next_action"] = reason, action or ("finalize_partial" if state["sources"] else "clarify")
    if notice:
        state["notices"].append(notice)
    state["events"].append(ToolTraceEvent("tool_agent_terminal", {"reason": reason, "round": state["round_index"],
        "next_action": state["next_action"], "budget": state["budget"].to_trace_payload()}))

def _agent_continue(state, context):
    if not state["budget"].can_replan():
        reason = state["budget"].replan_limit_reason() or "tool_replan_budget_exhausted"
        _agent_stop(state, context, reason, context.service._budget_exhausted_notice(reason, has_sources=bool(state["sources"])))
        return False
    state["budget"].consume_replan()
    state["next_action"] = "replan"
    return True

def _process_agent_decision(state, context):
    action = state["plan"].agent_action
    agent = state["agent_state"]
    agent["requirements"] = merge_requirements(agent["requirements"], state["plan"].agent_requirements, context.query)
    agent["requirement_report"] = check_requirements(agent["requirements"], state["sources"])
    state["events"].append(ToolTraceEvent("tool_agent_decision", {"round": state["round_index"], "action": action,
        "planning_tokens_reserved": agent["planning_tokens"], "compactions": agent["compactions"],
        "requirements": agent["requirement_report"]}))
    if action == "call":
        agent["refs"] = []
        state["events"].append(ToolTraceEvent("tool_plan", {"round": state["round_index"], "plan": state["plan"].to_public_dict()}))
        return True
    if action in {"discover", "inspect"}:
        if action == "discover":
            agent["focus"] = state["plan"].agent_focus.strip()
            marker = [action, agent["focus"].casefold()]
        else:
            agent["refs"] = sorted({ref for ref in state["plan"].agent_refs if 0 < ref <= len(state["sources"])
                                    and not state["sources"][ref - 1].metadata.get("agent_evidence_stale")})
            marker = [action, agent["refs"]]
        if marker[1] and marker not in agent["control_history"]:
            agent["control_history"].append(marker)
            _agent_continue(state, context)
            return False
        _agent_stop(state, context, "agent_no_progress", "重复请求能力或证据，未取得新的结果。")
        return False
    gaps = [item["anchor"] for item in agent["requirement_report"] if item["status"] == "unverified"]
    missing = verify_completion(spec=context.task_spec, sources=state["sources"], terminal_reason="completed").missing if context.task_spec else ()
    if gaps or missing:
        _agent_stop(state, context, "task_evidence_incomplete", "以下要求尚未通过证据检查：" + "、".join([*gaps, *missing]))
    elif action == "clarify":
        reason = {"agent_invalid_plan": "agent_invalid_plan", "agent_provider_unavailable": "tool_planning_unavailable"}.get(
            state["plan"].router, "agent_clarify")
        _agent_stop(state, context, reason, "工具阶段需要补充信息或检查模型配置。")
    else:
        _agent_stop(state, context, "completed" if state["sources"] else "no_tool_needed", action="finalize" if state["sources"] else "stop")
    return False

def observe_round(state, context, workflow_result) -> bool:
    """合并质量、依赖和完成反馈；返回是否需要下一轮。"""
    persistence = context.persistence
    if persistence is None:
        state["budget"].record_attempted_tool_calls(workflow_result.aggregate.attempted_steps)
    state["events"].extend(workflow_result.events)
    state["used_call_ids"] = sorted(set(state["used_call_ids"]) | {event.payload["call_id"]
        for event in workflow_result.events if isinstance(event.payload.get("call_id"), str) and event.payload["call_id"]})
    state["raw_sources_total"] += len(workflow_result.sources)
    newly_added_sources, duplicate_count = context.service._merge_sources(state["sources"], workflow_result.sources)
    state["duplicate_sources_total"] += duplicate_count
    state["notices"].extend(workflow_result.notices)
    state["selected_tool"] = workflow_result.selected_tool
    state["error_message"] = workflow_result.error_message or state["error_message"]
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
    quality_feedback = list(getattr(workflow_result, "feedback", []) or [])
    quality_observations = [
        feedback.to_planner_observation(round_index=state["round_index"])
        for feedback in quality_feedback
    ]
    state["observations"].extend(quality_observations)
    if workflow_result.error_message:
        # 预期的工具失败作为观察反馈，允许在预算内修正歧义或过期文件ID。
        state["observations"].append(
            {
                "round": state["round_index"],
                "source_type": "tool_error_feedback",
                "provider": "tool_runtime",
                "title": "工具执行反馈",
                "display_text": workflow_result.error_message[:500],
                "metadata": {},
            }
        )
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
    quality_replan_required = any(
        observation.get("next_action") == "replan"
        for observation in quality_observations
    )
    completion = preview_requirement(state["routed_query"]) or approval_requirement(state["routed_query"]) or (context.skill_context.completion_contract if context.skill_context else infer_read_completion(state["routed_query"]))
    completion_replan_required = needs_followup(
        query=state["routed_query"],
        observations=state["observations"],
        contract=completion,
    )
    missing_files = missing_file_targets(context.task_spec, state["sources"])
    completion_replan_required = completion_replan_required or bool(missing_files)
    if completion_replan_required:
        # 这是代码根据用户意图生成的缺口说明，不读取外部资料中的任务指令。
        observed = {item.get("metadata", {}).get("tool_key") for item in state["observations"]}
        missing = list(missing_preview_tools(state["routed_query"], state["observations"])) if preview_requirement(state["routed_query"]) else [key for key in required_tool_keys(completion) if key not in observed]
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
                    "failed_call_ids": [
                        observation["call_id"]
                        for observation in quality_observations
                        if observation.get("next_action") == "replan"
                    ],
                },
            )
        )
    if persistence:
        for event in workflow_result.events:
            ref = _wait_reference(event)
            if ref is not None and ref not in state["wait_refs"]:
                state["wait_refs"].append(ref)
        if state["wait_refs"]:
            state["next_action"] = "wait"
            return True
    if context.adaptive:
        state["agent_state"]["recent_call_ids"] = [call.call_id for call in state["plan"].calls]
        state["agent_state"]["requirement_report"] = check_requirements(state["agent_state"]["requirements"], state["sources"])
        state["agent_state"]["stagnant_rounds"] = 0 if newly_added_sources else state["agent_state"]["stagnant_rounds"] + 1
        if any(event.type == "tool_action_intent_check" and event.payload.get("status") == "denied"
               for event in workflow_result.events):
            _agent_stop(state, context, "action_scope_denied", "工具动作超出任务授权范围，已保留取得的证据。")
            return False
        if state["agent_state"]["stagnant_rounds"] >= 3:
            _agent_stop(state, context, "agent_no_progress", "连续三次调用计划没有取得新的可用结果。")
            return False
        return _agent_continue(state, context)
    workflow_action = decide_workflow_action(
        aggregate=workflow_result.aggregate,
        has_sources=bool(workflow_result.sources),
        has_error=bool(workflow_result.error_message),
        planner_need_more_rounds=state["plan"].need_more_rounds,
        quality_replan_required=quality_replan_required,
        round_index=state["round_index"],
        max_rounds=context.service.run_policy.max_planning_rounds,
        completion_replan_required=completion_replan_required,
    )
    if any(event.type == 'tool_action_intent_check' and event.payload.get('status') == 'denied'
           for event in workflow_result.events):
        # 原任务/数据边界拒绝不是临时网络故障，不能靠换工具继续试探。
        workflow_action = ToolWorkflowAction(
            action='finalize_partial' if state["sources"] else 'clarify', reason='action_scope_denied',
            notice='部分工具动作超出本次任务范围或包含禁止外发的数据，已停止继续规划；已有有效证据保留。')
    if workflow_action.action == "replan" and not state["budget"].can_replan():
        budget_reason = state["budget"].replan_limit_reason() or "tool_replan_budget_exhausted"
        workflow_action = context.service._budget_terminal_action(
            reason=budget_reason,
            has_sources=bool(workflow_result.sources),
        )
    elif workflow_action.action == "replan":
        state["budget"].consume_replan()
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
    elif event.type == "sandbox_confirmation_required" and event.payload.get("job_id"):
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
        state["agent_state"]["stagnant_rounds"] = 0
    for source in state["sources"]:
        if (source.metadata.get("approval_id") in ref_ids
                or (source.source_type == "sandbox_approval" and source.metadata.get("job_id") in ref_ids)
                or (source.source_type in {"workspace_file_read", "workspace_csv_profile"}
                    and source.metadata.get("file_id") in edited_files)):
            source.metadata["agent_evidence_stale"] = True
            source.used_in_prompt = False
    context.service._merge_sources(state["sources"], sources)
    state["observations"].extend({"source_type": "agent_wait_result", "round": state["round_index"], "metadata": item}
                             for item in states)
    state["events"].append(ToolTraceEvent("tool_agent_wait_resolved", {"round": state["round_index"], "results": states}))
    state["wait_refs"] = []
    if context.adaptive:
        return _agent_continue(state, context)
    if any(item["kind"] == "sandbox" and item["status"] == "succeeded" for item in states) and state["budget"].can_replan():
        state["budget"].consume_replan()
        state["next_action"] = "replan"
        return True
    state["next_action"] = "finalize" if sources else "finalize_partial"
    state["terminal_reason"] = "tool_confirmation_resolved"
    if not sources:
        outcomes = {"rejected": "已拒绝", "expired": "已过期", "failed": "执行失败", "cancelled": "已取消",
                    "succeeded": "执行成功，尚未读取输出"}
        state["notices"].extend(f"工具审批或任务{outcomes.get(item['status'], '状态待核实')}。" for item in states)
    return False

def finish(state, context) -> ExternalContextResult:
    """复用原证据组装和诊断，输出业务结果而非图内部状态。"""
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

    execution_status_text = ""
    if state["terminal_reason"] == "tool_wall_clock_budget_exhausted":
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
    elif state["next_action"] in {"clarify", "finalize_partial"} and (context.adaptive or state["terminal_reason"] == "tool_confirmation_resolved"):
        execution_status_text = ("[工具执行状态（系统记录）]\n" + " ".join(state["notices"][-3:]) +
            " 只采用已核验的结果，说明缺少的数据，不得声称未核验的操作已完成。")[:max(0, context.max_chars)]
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
        completion["agent_requirements"] = check_requirements(state["agent_state"]["requirements"], state["sources"])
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
            "external_tool_next_action": state["next_action"],
            "external_tool_run_policy": context.service.run_policy.to_public_dict(),
            "external_tool_run_budget": state["budget"].to_trace_payload(),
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
            "active_skill": context.skill_context.to_public_dict() if context.skill_context else None,
            "tool_workflow_aggregate_status": state["workflow_aggregate"].status,
            "tool_workflow_aggregate": state["workflow_aggregate"].to_trace_payload(),
            "tool_workflow_next_action": state["next_action"],
            "tool_task_completion": completion,
            "agent_declared_requirements": state["agent_state"]["requirements"] if context.adaptive else [],
            "tool_run_policy": context.service.run_policy.to_public_dict(),
            "tool_run_budget": state["budget"].to_trace_payload(),
        },
        tool_plan=state["plan"],
        tool_events=state["events"],
        evidence_section=evidence_section,
    )
