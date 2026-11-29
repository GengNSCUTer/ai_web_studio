"""同步工具循环的业务步骤；编排器只决定步骤之间的跳转。"""

from __future__ import annotations

import asyncio
import time

from app.services.runtime_lease import utcnow
from app.services.tools.agent_planning import AgentPlanningBudgetExhausted, decide_agent_step
from app.services.tools.agent_requirements import check_requirements, merge_requirements
from app.services.tools.planner import LLMToolPlanner

from app.services.tools.action_guard import ActionScope, ToolActionGuard
from app.services.tools.schemas import ExternalContextResult, ToolTraceEvent
from app.services.tools.run_policy import ToolRunBudget
from app.services.tools.workflow import (ToolRunCallLedger, ToolWorkflowAggregate,
    ToolWorkflowAction, ToolWorkflowService, decide_workflow_action)
from app.services.tools.observation_projection import PlannerObservationProjection
from app.services.tools.completion_contract import infer_read_completion, needs_followup, required_tool_keys
from app.services.tools.edit_preview_completion import (PREVIEW_GUIDANCE, APPROVAL_GUIDANCE,
    preview_requirement, approval_requirement, missing_preview_tools, missing_approval_tools)
from app.services.tools.db_boundary import release_read_transaction
from app.services.tools.task_spec import build_task_spec, missing_file_targets
from app.services.tools.completion_verifier import verify_completion


class SyncToolRun:
    """每次执行独占的业务对象，可从LangGraph持久状态重建。"""

    def _read_is_current(self, source) -> bool:
        """省去重复读取前复查当前范围、正文摘要和版本；拿不准时保留原调用。"""
        if self.service.db is None:
            return True
        from sqlalchemy import select
        from app.models.project_file import ProjectFile
        from app.models.agent_runtime import FileRevision
        from app.services.workspace_file_provenance import content_hash
        meta = source.metadata
        item = self.service.db.scalar(select(ProjectFile).where(ProjectFile.id == meta.get('file_id'),
            ProjectFile.user_id == self.service.executor.user_id,
            ProjectFile.project_id == self.service.executor.project_id).execution_options(populate_existing=True))
        if not item or not meta.get('content_hash') or content_hash(item.parsed_text or '') != meta['content_hash']:
            return False
        revision = self.service.db.scalar(select(FileRevision.id).where(FileRevision.project_file_id == item.id)
            .order_by(FileRevision.revision_number.desc()).limit(1))
        return revision == meta.get('revision_id')

    def __init__(self, service, *, query, enabled, max_chars, recent_messages=None,
                 planner_runtime=None, skill_context=None, budget=None, allow_external=True):
        self.service = service
        self.query, self.enabled, self.max_chars = query, enabled, max_chars
        self.recent_messages = recent_messages
        self.planner_runtime, self.skill_context = planner_runtime, skill_context
        self.task_spec = build_task_spec(query=query, skill_context=skill_context)
        self.round_index = 0
        self.adaptive = service.run_policy.mode == "auto"
        self.agent_state = {"planning_tokens": 0, "clock_date": utcnow().date().isoformat(), "compactions": 0,
            "focus": "", "refs": [], "control_history": [], "requirements": [], "requirement_report": [],
            "recent_call_ids": [], "stagnant_rounds": 0}
        self.wait_refs = []
        selected = (frozenset(skill_context.allowed_tool_keys) if skill_context and
                    (self.adaptive or skill_context.source_kind.startswith("market_")) else frozenset())
        self.service.executor.action_guard = ToolActionGuard(ActionScope(self.query, selected, allow_external, self.adaptive))
        self.rewrite = self.service.query_rewriter.rewrite(query=self.query, recent_messages=self.recent_messages)
        self.routed_query = self.rewrite.rewritten_query
        self.observations: list[dict] = []
        self.used_call_ids: set[str] = set()
        self.events: list[ToolTraceEvent] = []
        if self.skill_context:
            self.events.append(
                ToolTraceEvent(
                    type="skill_activation",
                    payload={
                        "skill_key": self.skill_context.skill_key,
                        "version": self.skill_context.version,
                        "display_name": self.skill_context.display_name,
                        "activation_mode": "explicit",
                        "allowed_tool_keys": list(self.skill_context.allowed_tool_keys),
                        "requires_tool_execution": self.skill_context.requires_tool_execution,
                    },
                )
            )
        self.sources = []
        self.notices: list[str] = []
        self.last_plan = None
        self.planning_elapsed_ms = 0
        self.execution_elapsed_ms = 0
        self.selected_tool = "none"
        self.error_message = ""
        self.terminal_reason = "no_tool_needed"
        self.next_action = "stop"
        self.workflow_aggregate = ToolWorkflowAggregate()
        self.raw_sources_total = 0
        self.duplicate_sources_total = 0
        self.projection_reports: list[dict] = []
        self.budget = budget if budget is not None else ToolRunBudget(policy=self.service.run_policy)
        self.call_ledger = ToolRunCallLedger()
        self.events.append(
            ToolTraceEvent(
                type="tool_agent_budget_start",
                payload={"policy": self.service.run_policy.to_public_dict(), "budget": self.budget.to_trace_payload()},
            )
        )

    def record_budget_timeout(self, *, round_index: int, stage: str) -> None:
        """超时只结束工具阶段；已获得的有效证据仍可用于有限回答。"""

        self.terminal_reason = "tool_wall_clock_budget_exhausted"
        self.next_action = "finalize_partial" if self.sources else "stop"
        self.error_message = self.error_message or "工具阶段超过当前模式允许时长。"
        self.notices.append(self.service._budget_exhausted_notice(self.terminal_reason, has_sources=bool(self.sources)))
        self.events.append(
            ToolTraceEvent(
                type="tool_agent_budget_timeout",
                payload={
                    "reason": self.terminal_reason,
                    "stage": stage,
                    "round": round_index,
                    "budget": self.budget.to_trace_payload(),
                    "preserved_sources_count": len(self.sources),
                },
            )
        )
        self.events.append(
            ToolTraceEvent(
                type="tool_agent_terminal",
                payload={
                    "reason": self.terminal_reason,
                    "round": round_index,
                    "max_rounds": self.service.run_policy.max_planning_rounds,
                    "next_action": self.next_action,
                    "budget": self.budget.to_trace_payload(),
                },
            )
        )

    def reserve_round(self) -> bool:
        """在模型调用前记录本轮预算，便于接管时继续同一个已分配的轮次。"""
        self.round_index = self.budget.planning_rounds_used + 1
        try:
            self.budget.begin_round()
        except ValueError as exc:
            self.terminal_reason = str(exc)
            if self.terminal_reason == "tool_wall_clock_budget_exhausted":
                self.record_budget_timeout(round_index=self.round_index - 1, stage="before_planner")
                return False
            if self.adaptive:
                self._agent_stop(self.terminal_reason, self.service._budget_exhausted_notice(self.terminal_reason, has_sources=bool(self.sources)))
                return False
            self.next_action = "stop"
            self.notices.append(self.service._budget_exhausted_notice(self.terminal_reason, has_sources=bool(self.sources)))
            self.events.append(
                ToolTraceEvent(
                    type="tool_agent_terminal",
                    payload={
                        "reason": self.terminal_reason,
                        "round": self.round_index - 1,
                        "max_rounds": self.service.run_policy.max_planning_rounds,
                        "next_action": self.next_action,
                        "budget": self.budget.to_trace_payload(),
                    },
                )
            )
            return False
        return True

    async def plan_round(self) -> bool:
        """调用Planner并处理结果。本轮预算已经由上一个图节点分配。"""
        planner_kwargs = {
            "query": self.routed_query,
            "enabled": self.enabled,
            "runtime": self.planner_runtime or self.service.planner_runtime,
            "recent_messages": self.recent_messages,
            "observations": self.observations,
        }
        if self.skill_context:
            planner_kwargs["skill_context"] = self.skill_context
        # Catalog/权限查询及上一轮只读收尾不能持有连接等待Embedding或Planner。
        release_read_transaction(self.service.db)
        planning_started = time.perf_counter()
        try:
            if self.adaptive and isinstance(self.service.planner, LLMToolPlanner):
                from app.services.chat_tool_runtime import current_tool_persistence
                decision = decide_agent_step(self.service.planner, self, planner_kwargs["runtime"], current_tool_persistence.get())
            else:
                decision = self.service.planner.plan(**planner_kwargs)
            self.plan = await asyncio.wait_for(
                decision,
                timeout=max(0.0, self.budget.deadline - time.perf_counter()),
            )
        except AgentPlanningBudgetExhausted as exc:
            self._agent_stop(str(exc), "工具规划达到上下文或累计 Token 预算，回答仅使用已核对的资料。")
            return False
        except asyncio.TimeoutError:
            self.record_budget_timeout(round_index=self.round_index, stage="planner")
            return False
        finally:
            self.planning_elapsed_ms += max(0, int((time.perf_counter() - planning_started) * 1000))
        # 同步处理或取消清理可能越过截止时间，不能将晚到的计划记成正常结束。
        if time.perf_counter() >= self.budget.deadline:
            self.record_budget_timeout(round_index=self.round_index, stage="planner")
            return False
        if missing_file_targets(self.task_spec, self.sources):
            # 补证只省去已经完整读取的独立调用；有新依赖或范围/版本变化时仍交给原Workflow。
            depended = {key for call in self.plan.calls for key in call.depends_on}
            depended.update(binding.source_call_id for call in self.plan.calls for binding in call.result_bindings)
            kept = []
            skipped = 0
            for call in self.plan.calls:
                repeated = (call.tool_key == 'workspace.files.read' and call.call_id not in depended
                    and not call.result_bindings and not call.arguments.get('start_line')
                    and not call.arguments.get('max_lines')
                    and any(s.source_type == 'workspace_file_read' and s.metadata.get('file_id') == call.arguments.get('file_id')
                        and s.metadata.get('tool_key') == 'workspace.files.read'
                        and s.used_in_prompt and s.display_text.strip() and not s.metadata.get('empty_reason')
                        and s.metadata.get('quality_status', 'valid') == 'valid'
                        and not s.metadata.get('evidence_pretruncated') and not s.metadata.get('citation_body_truncated')
                        and (not call.arguments.get('expected_revision_id') or call.arguments['expected_revision_id'] == s.metadata.get('revision_id'))
                        and self._read_is_current(s)
                        for s in self.sources))
                if repeated:
                    skipped += 1
                else:
                    kept.append(call)
            if skipped:
                self.plan.calls = kept
                self.plan.should_use_tools = bool(kept)
                self.plan.trace_events.append({'type': 'tool_completed_target_reuse', 'skipped_calls': skipped})
            release_read_transaction(self.service.db)
        self.plan = self.service._scope_plan_call_ids(self.plan, self.round_index, self.used_call_ids)
        self.last_plan = self.plan
        self.plan.original_query = self.rewrite.original_query
        self.plan.rewritten_query = self.routed_query if self.rewrite.did_rewrite else None
        plan_events = [
            ToolTraceEvent(
                type=str(event.get("type")),
                payload={key: value for key, value in event.items() if key != "type"},
            )
            for event in self.plan.trace_events
            if isinstance(event, dict) and event.get("type")
        ]
        self.events.append(
            ToolTraceEvent(
                type="tool_agent_round_start",
                payload={
                    "round": self.round_index,
                    "max_rounds": self.service.run_policy.max_planning_rounds,
                    "observations_count": len(self.observations),
                    "budget": self.budget.to_trace_payload(),
                },
            )
        )
        self.events.extend(plan_events)
        if self.adaptive and self.plan.agent_action:
            return self._process_agent_decision()
        if not self.enabled or not self.plan.should_use_tools:
            # 规划失败且规则无法给出候选内调用，不等于模型确认无需工具。
            # 明确不用工具的空候选仍正常结束，避免把用户的禁止要求误记成失败。
            planning_failed = any(event.type == "tool_fallback" for event in plan_events) and any(
                event.type == "tool_candidate_selection" and bool(event.payload.get("candidates"))
                for event in plan_events
            )
            if self.enabled and planning_failed:
                self.terminal_reason = "tool_planning_unavailable"
                self.next_action = "finalize_partial" if self.sources else "stop"
                self.error_message = "工具规划失败，候选内规则兜底没有产生可执行调用。"
                self.notices.append("本次工具核验未完成，请稍后重试或明确要查询的对象。")
                self.events.append(ToolTraceEvent(type="tool_agent_terminal", payload={
                    "reason": self.terminal_reason, "round": self.round_index, "next_action": self.next_action,
                    "preserved_sources_count": len(self.sources),
                }))
            else:
                missing_edit = (missing_preview_tools(self.routed_query, self.observations) if preview_requirement(self.routed_query)
                                else missing_approval_tools(self.observations) if approval_requirement(self.routed_query) else ())
                missing_files = missing_file_targets(self.task_spec, self.sources)
                if self.enabled and (missing_edit or missing_files):
                    self.terminal_reason = "task_evidence_incomplete"
                    self.next_action = "finalize_partial" if self.sources else "clarify"
                    self.notices.append("尚缺原任务要求的资料正文，不能视为全部完成。" if missing_files else "尚未完成本轮文件预览或修改审批，请核实目标与替换内容；不能视为已写入。")
                    self.events.append(ToolTraceEvent(type="tool_agent_terminal", payload={
                        "reason": self.terminal_reason, "round": self.round_index, "next_action": self.next_action,
                        "missing_tool_keys": list(missing_edit),
                        "missing_file_targets": list(missing_files),
                    }))
                else:
                    self.terminal_reason = "no_tool_needed"
                    self.next_action = "stop"
            return False

        self.events.append(
            ToolTraceEvent(
                type="tool_plan",
                payload={"round": self.round_index, "plan": self.plan.to_public_dict()},
            )
        )
        if self.rewrite.did_rewrite and self.round_index == 1:
            self.events.append(
                ToolTraceEvent(
                    type="tool_query_rewrite",
                    payload={
                        "original_query": self.rewrite.original_query,
                        "rewritten_query": self.rewrite.rewritten_query,
                        "reason": self.rewrite.reason,
                        "extracted_places": self.rewrite.extracted_places or [],
                    },
                )
            )

        return True

    @property
    def planning_token_limit(self):
        # 允许多次使用完整窗口，同时持久核算失败与恢复前已经发送的请求。
        return 4 * (self.planner_runtime.max_input_tokens if self.planner_runtime else 8192)

    async def charge_planning(self, tokens, persistence):
        total = self.agent_state["planning_tokens"] + tokens
        if persistence:
            total = await asyncio.to_thread(persistence.reserve_planning_tokens, tokens, self.planning_token_limit)
        if total is None or total > self.planning_token_limit:
            raise AgentPlanningBudgetExhausted("agent_planning_tokens_exhausted")
        self.agent_state["planning_tokens"] = total

    def _agent_stop(self, reason, notice="", *, action=None):
        self.terminal_reason, self.next_action = reason, action or ("finalize_partial" if self.sources else "clarify")
        if notice:
            self.notices.append(notice)
        self.events.append(ToolTraceEvent("tool_agent_terminal", {"reason": reason, "round": self.round_index,
            "next_action": self.next_action, "budget": self.budget.to_trace_payload()}))

    def _agent_continue(self):
        if not self.budget.can_replan():
            reason = self.budget.replan_limit_reason() or "tool_replan_budget_exhausted"
            self._agent_stop(reason, self.service._budget_exhausted_notice(reason, has_sources=bool(self.sources)))
            return False
        self.budget.consume_replan()
        self.next_action = "replan"
        return True

    def _process_agent_decision(self):
        action = self.plan.agent_action
        state = self.agent_state
        state["requirements"] = merge_requirements(state["requirements"], self.plan.agent_requirements, self.query)
        state["requirement_report"] = check_requirements(state["requirements"], self.sources)
        self.events.append(ToolTraceEvent("tool_agent_decision", {"round": self.round_index, "action": action,
            "planning_tokens_reserved": state["planning_tokens"], "compactions": state["compactions"],
            "requirements": state["requirement_report"]}))
        if action == "call":
            state["refs"] = []
            self.events.append(ToolTraceEvent("tool_plan", {"round": self.round_index, "plan": self.plan.to_public_dict()}))
            return True
        if action in {"discover", "inspect"}:
            if action == "discover":
                state["focus"] = self.plan.agent_focus.strip()
                marker = [action, state["focus"].casefold()]
            else:
                state["refs"] = sorted({ref for ref in self.plan.agent_refs if 0 < ref <= len(self.sources)
                                        and not self.sources[ref - 1].metadata.get("agent_evidence_stale")})
                marker = [action, state["refs"]]
            if marker[1] and marker not in state["control_history"]:
                state["control_history"].append(marker)
                self._agent_continue()
                return False
            self._agent_stop("agent_no_progress", "重复请求能力或证据，未取得新的结果。")
            return False
        gaps = [item["anchor"] for item in state["requirement_report"] if item["status"] == "unverified"]
        missing = verify_completion(spec=self.task_spec, sources=self.sources, terminal_reason="completed").missing if self.task_spec else ()
        if gaps or missing:
            self._agent_stop("task_evidence_incomplete", "以下要求尚未通过证据检查：" + "、".join([*gaps, *missing]))
        elif action == "clarify":
            reason = {"agent_invalid_plan": "agent_invalid_plan", "agent_provider_unavailable": "tool_planning_unavailable"}.get(
                self.plan.router, "agent_clarify")
            self._agent_stop(reason, "工具阶段需要补充信息或检查模型配置。")
        else:
            self._agent_stop("completed" if self.sources else "no_tool_needed", action="finalize" if self.sources else "stop")
        return False

    async def execute_round(self, *, dispatch=None) -> bool:
        """执行当前计划；超时保留既有证据，取消继续向上传递。"""
        workflow_kwargs = {
            "plan": self.plan,
            "query": self.routed_query,
            "call_ledger": self.call_ledger,
        }
        # 保持测试替身和旧扩展 Workflow 的最小 `run(plan, query,
        # call_ledger)` 协议。正式 ToolWorkflowService 才接受并执行
        # Policy 的单计划调用/并发额度，不能靠替身绕过生产路径。
        if isinstance(self.service.workflow, ToolWorkflowService):
            from app.services.chat_tool_runtime import current_tool_persistence
            persistence = current_tool_persistence.get()
            workflow_kwargs.update(
                {
                    "max_tool_calls": min(
                        self.service.run_policy.max_calls_per_plan,
                        # 恢复计划包含已提交调用；其重放不占外部请求额度，逐调用由PG重新计数。
                        self.service.run_policy.max_calls_per_plan if persistence else self.budget.remaining_tool_calls,
                    ),
                    "max_parallel_calls": self.service.run_policy.max_parallel_calls,
                    "deadline": self.budget.deadline,
                    "dispatch": dispatch,
                }
            )
        execution_started = time.perf_counter()
        try:
            if isinstance(self.service.workflow, ToolWorkflowService):
                # 正式 Workflow 在截止时间内收集部分结果；外层不再次整体取消它。
                self.workflow_result = await self.service.workflow.run(**workflow_kwargs)
            else:
                self.workflow_result = await asyncio.wait_for(
                    self.service.workflow.run(**workflow_kwargs),
                    timeout=max(0.0, self.budget.deadline - time.perf_counter()),
                )
        except asyncio.TimeoutError:
            self.record_budget_timeout(round_index=self.round_index, stage="execution")
            return False
        finally:
            self.execution_elapsed_ms += max(0, int((time.perf_counter() - execution_started) * 1000))

        return True

    def observe_round(self) -> bool:
        """合并质量、依赖和完成反馈；返回是否需要下一轮。"""
        from app.services.chat_tool_runtime import current_tool_persistence
        persistence = current_tool_persistence.get()
        if persistence is None:
            self.budget.record_attempted_tool_calls(self.workflow_result.aggregate.attempted_steps)
        self.events.extend(self.workflow_result.events)
        self.used_call_ids.update(event.payload["call_id"] for event in self.workflow_result.events
            if isinstance(event.payload.get("call_id"),str) and event.payload["call_id"])
        self.raw_sources_total += len(self.workflow_result.sources)
        newly_added_sources, duplicate_count = self.service._merge_sources(self.sources, self.workflow_result.sources)
        self.duplicate_sources_total += duplicate_count
        self.notices.extend(self.workflow_result.notices)
        self.selected_tool = self.workflow_result.selected_tool
        self.error_message = self.workflow_result.error_message or self.error_message
        self.workflow_aggregate = self.workflow_result.aggregate
        self.observations.extend(
            self.service._build_observations(
                round_index=self.round_index,
                # 同一来源在多轮重规划中只投影一次，避免重复占用 Planner 观察预算。
                sources=newly_added_sources,
                registry=self.service.registry,
                projection_reports=self.projection_reports,
            )
        )
        quality_feedback = list(getattr(self.workflow_result, "feedback", []) or [])
        quality_observations = [
            feedback.to_planner_observation(round_index=self.round_index)
            for feedback in quality_feedback
        ]
        self.observations.extend(quality_observations)
        if self.workflow_result.error_message:
            # 预期的工具失败作为观察反馈，允许在预算内修正歧义或过期文件ID。
            self.observations.append(
                {
                    "round": self.round_index,
                    "source_type": "tool_error_feedback",
                    "provider": "tool_runtime",
                    "title": "工具执行反馈",
                    "display_text": self.workflow_result.error_message[:500],
                    "metadata": {},
                }
            )
        if getattr(self.workflow_result, "deadline_exhausted", False) or time.perf_counter() >= self.budget.deadline:
            # 先合并有效证据、计数和终态，再停止；不因超时重新执行已完成步骤。
            self.record_budget_timeout(round_index=self.round_index, stage="execution")
            self.events.append(
                ToolTraceEvent(
                    type="tool_agent_round_end",
                    payload={
                        "round": self.round_index,
                        "next_action": self.next_action,
                        "decision_reason": self.terminal_reason,
                        "sources_count": len(self.workflow_result.sources),
                        "budget": self.budget.to_trace_payload(),
                    },
                )
            )
            return False
        quality_replan_required = any(
            observation.get("next_action") == "replan"
            for observation in quality_observations
        )
        completion = preview_requirement(self.routed_query) or approval_requirement(self.routed_query) or (self.skill_context.completion_contract if self.skill_context else infer_read_completion(self.routed_query))
        completion_replan_required = needs_followup(
            query=self.routed_query,
            observations=self.observations,
            contract=completion,
        )
        missing_files = missing_file_targets(self.task_spec, self.sources)
        completion_replan_required = completion_replan_required or bool(missing_files)
        if completion_replan_required:
            # 这是代码根据用户意图生成的缺口说明，不读取外部资料中的任务指令。
            observed = {item.get("metadata", {}).get("tool_key") for item in self.observations}
            missing = list(missing_preview_tools(self.routed_query, self.observations)) if preview_requirement(self.routed_query) else [key for key in required_tool_keys(completion) if key not in observed]
            self.observations.append({"source_type": "task_completion_feedback", "round": self.round_index,
                "metadata": {"missing_tool_keys": missing, "missing_file_targets": list(missing_files)},
                "display_text": ("原任务尚缺以下资料正文：" + "、".join(missing_files) + "。只补这些资料，使用原问题或授权定位返回的ID；不要重读已满足的资料，不得扩大权限。若只有节选，不能冒称全文已核对，不要重复相同读取范围。") if missing_files else PREVIEW_GUIDANCE if preview_requirement(self.routed_query) else APPROVAL_GUIDANCE if approval_requirement(self.routed_query) else "当前只有定位/搜索结果，尚缺正文核验。依据实际返回的ID继续读取；搜索未命中时可列出授权文件后定位，不能推断文件不存在。"})
            self.events.append(
                ToolTraceEvent(
                    type="tool_agent_replan_required",
                    payload={
                        "round": self.round_index,
                        "reason": "skill_completion_contract",
                        "skill_key": self.skill_context.skill_key if self.skill_context else None,
                    },
                )
            )
        if quality_replan_required:
            self.events.append(
                ToolTraceEvent(
                    type="tool_agent_replan_required",
                    payload={
                        "round": self.round_index,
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
            for event in self.workflow_result.events:
                ref = self._wait_reference(event)
                if ref is not None and ref not in self.wait_refs:
                    self.wait_refs.append(ref)
            if self.wait_refs:
                self.next_action = "wait"
                return True
        if self.adaptive:
            self.agent_state["recent_call_ids"] = [call.call_id for call in self.plan.calls]
            self.agent_state["requirement_report"] = check_requirements(self.agent_state["requirements"], self.sources)
            self.agent_state["stagnant_rounds"] = 0 if newly_added_sources else self.agent_state["stagnant_rounds"] + 1
            if any(event.type == "tool_action_intent_check" and event.payload.get("status") == "denied"
                   for event in self.workflow_result.events):
                self._agent_stop("action_scope_denied", "工具动作超出任务授权范围，已保留取得的证据。")
                return False
            if self.agent_state["stagnant_rounds"] >= 3:
                self._agent_stop("agent_no_progress", "连续三次调用计划没有取得新的可用结果。")
                return False
            return self._agent_continue()
        workflow_action = decide_workflow_action(
            aggregate=self.workflow_result.aggregate,
            # 自定义 Workflow 可能未填充 aggregate；正式 Workflow 的 sources
            # 已经由质量门筛选，这个参数只用于兼容测试和扩展实现。
            has_sources=bool(self.workflow_result.sources),
            has_error=bool(self.workflow_result.error_message),
            planner_need_more_rounds=self.plan.need_more_rounds,
            quality_replan_required=quality_replan_required,
            round_index=self.round_index,
            max_rounds=self.service.run_policy.max_planning_rounds,
            completion_replan_required=completion_replan_required,
        )
        if any(event.type == 'tool_action_intent_check' and event.payload.get('status') == 'denied'
               for event in self.workflow_result.events):
            # 原任务/数据边界拒绝不是临时网络故障，不能靠换工具继续试探。
            workflow_action = ToolWorkflowAction(
                action='finalize_partial' if self.sources else 'clarify', reason='action_scope_denied',
                notice='部分工具动作超出本次任务范围或包含禁止外发的数据，已停止继续规划；已有有效证据保留。')
        if workflow_action.action == "replan" and not self.budget.can_replan():
            budget_reason = self.budget.replan_limit_reason() or "tool_replan_budget_exhausted"
            workflow_action = self.service._budget_terminal_action(
                reason=budget_reason,
                has_sources=bool(self.workflow_result.sources),
            )
        elif workflow_action.action == "replan":
            self.budget.consume_replan()
        self.next_action = workflow_action.action
        if workflow_action.notice:
            self.notices.append(workflow_action.notice)
        self.events.append(
            ToolTraceEvent(
                type="tool_agent_round_end",
                payload={
                    "round": self.round_index,
                    "need_more_rounds": self.plan.need_more_rounds,
                    "quality_replan_required": quality_replan_required,
                    "completion_replan_required": completion_replan_required,
                    "next_action": workflow_action.action,
                    "decision_reason": workflow_action.reason,
                    "budget": self.budget.to_trace_payload(),
                    "sources_count": len(self.workflow_result.sources),
                    "observations_count": len(self.observations),
                },
            )
        )
        if workflow_action.action != "replan":
            self.terminal_reason = workflow_action.reason
            self.events.append(
                ToolTraceEvent(
                    type="tool_agent_terminal",
                    payload={
                        "reason": self.terminal_reason,
                        "round": self.round_index,
                        "max_rounds": self.service.run_policy.max_planning_rounds,
                        "next_action": workflow_action.action,
                        "need_more_rounds": self.plan.need_more_rounds,
                        "budget": self.budget.to_trace_payload(),
                    },
                )
            )
            return False

        return True

    @staticmethod
    def _wait_reference(event):
        if event.type == "tool_confirmation_required" and event.payload.get("approval_id"):
            kind, field = "approval", "approval_id"
        elif event.type == "sandbox_confirmation_required" and event.payload.get("job_id"):
            kind, field = "sandbox", "job_id"
        else:
            return None
        return {"kind": kind, "id": event.payload[field], "call_id": event.payload.get("call_id")}

    def wait_events(self):
        events = []
        seen = set()
        for event in reversed(self.events):
            ref = self._wait_reference(event)
            if ref is None or ref not in self.wait_refs or ref["id"] in seen:
                continue
            seen.add(ref["id"])
            public = event.to_public_dict()
            if public.get("diff_text"):
                public["diff_text"] = public["diff_text"][:6000]
            events.append(public)
        return list(reversed(events))

    def accept_tool_resolution(self, persistence, result):
        states, sources, delay = result
        self.budget.started_at += delay.total_seconds()
        persistence.wall_deadline += delay
        ref_ids = {item["id"] for item in states}
        edited_files = {source.metadata["file_id"] for source in sources if source.source_type == "workspace_file_revision"}
        if self.adaptive:
            self.agent_state["recent_call_ids"] = [call.call_id for call in self.plan.calls]
            self.agent_state["stagnant_rounds"] = 0
        for source in self.sources:
            if (source.metadata.get("approval_id") in ref_ids
                    or (source.source_type == "sandbox_approval" and source.metadata.get("job_id") in ref_ids)
                    or (source.source_type in {"workspace_file_read", "workspace_csv_profile"}
                        and source.metadata.get("file_id") in edited_files)):
                source.metadata["agent_evidence_stale"] = True
                source.used_in_prompt = False
        self.service._merge_sources(self.sources, sources)
        self.observations.extend({"source_type": "agent_wait_result", "round": self.round_index, "metadata": item}
                                 for item in states)
        self.events.append(ToolTraceEvent("tool_agent_wait_resolved", {"round": self.round_index, "results": states}))
        self.wait_refs = []
        if self.adaptive:
            return self._agent_continue()
        if any(item["kind"] == "sandbox" and item["status"] == "succeeded" for item in states) and self.budget.can_replan():
            self.budget.consume_replan()
            self.next_action = "replan"
            return True
        self.next_action = "finalize" if sources else "finalize_partial"
        self.terminal_reason = "tool_confirmation_resolved"
        if not sources:
            outcomes = {"rejected": "已拒绝", "expired": "已过期", "failed": "执行失败", "cancelled": "已取消",
                        "succeeded": "执行成功，尚未读取输出"}
            self.notices.extend(f"工具审批或任务{outcomes.get(item['status'], '状态待核实')}。" for item in states)
        return False

    def finish(self) -> ExternalContextResult:
        """复用原证据组装和诊断，输出业务结果而非图内部状态。"""
        if self.error_message and not self.sources and not self.notices:
            # Provider/Adapter 错误可能携带 URL、响应正文或凭据片段；外层只
            # 给用户稳定的脱敏说明，详细原因留在受保护的服务端日志中。
            self.notices.append("外部信息工具调用未获得可用结果，请检查输入或稍后重试。")

        if self.skill_context:
            self.events.append(
                ToolTraceEvent(
                    type="skill_result",
                    payload={
                        "skill_key": self.skill_context.skill_key,
                        "version": self.skill_context.version,
                        "status": (
                            "partial"
                            if self.sources and self.next_action == "finalize_partial"
                            else "success"
                            if self.sources
                            else "error"
                            if self.error_message
                            else "empty"
                        ),
                        "planner": self.last_plan.router if self.last_plan else "none",
                        "planned_tool_keys": [call.tool_key for call in self.last_plan.calls] if self.last_plan else [],
                        "sources_count": len(self.sources),
                        "rounds_observed": sum(
                            1 for event in self.events if event.type == "tool_agent_round_end"
                        ),
                        "terminal_reason": self.terminal_reason,
                    },
                )
            )

        execution_status_text = ""
        if self.terminal_reason == "tool_wall_clock_budget_exhausted":
            # 状态来自代码，不是工具正文；最终模型也需知道本次任务没有全部完成。
            execution_status_text = (
                "[工具执行状态（系统记录）]\n"
                "本次工具阶段达到总时长限制，部分计划可能未完成。"
                "仅根据下列已获得的证据回答；缺少结果的部分请明确说明未完成，不能猜测工具输出。"
            )[:max(0, self.max_chars)]
        elif self.terminal_reason == "tool_planning_unavailable":
            execution_status_text = (
                "[工具执行状态（系统记录）]\n"
                "本轮工具规划未完成，未取得本轮要求核验的新结果。"
                "只可使用下列已有证据；没有取得的原文、行内容或外部事实应明确说明无法核实，"
                "不得根据文件名、历史摘要或模型记忆编造，也不得声称已读取或已完成。"
            )[:max(0, self.max_chars)]
        elif self.next_action in {"clarify", "finalize_partial"} and (self.adaptive or self.terminal_reason == "tool_confirmation_resolved"):
            execution_status_text = ("[工具执行状态（系统记录）]\n" + " ".join(self.notices[-3:]) +
                " 只采用已核验的结果，说明缺少的数据，不得声称未核验的操作已完成。")[:max(0, self.max_chars)]
        self.sources = [source for source in self.sources if not source.metadata.get("agent_evidence_stale")]
        evidence_section = self.service.assembler.build_section(self.sources, max_chars=self.max_chars,
                                                       execution_status=execution_status_text)
        context_text = evidence_section.render() or None
        included_sources = [source for source in self.sources if source.used_in_prompt]
        # 在实际工具预算裁剪后检查证据；未声明的自由任务不猜测为已完成。
        verdict = verify_completion(spec=self.task_spec, sources=self.sources,
            terminal_reason=self.terminal_reason, next_action=self.next_action) if self.task_spec else None
        completion = verdict.to_public_dict() if verdict else {
            "status": "not_assessed", "assessment_scope": "declared_tool_evidence",
            "reason": "no_declared_requirements", "answer_semantics_verified": False}
        if self.adaptive:
            completion["agent_requirements"] = check_requirements(self.agent_state["requirements"], self.sources)
            completion["planning_tokens_reserved"] = self.agent_state["planning_tokens"]
            completion["planning_compactions"] = self.agent_state["compactions"]
        self.events.append(ToolTraceEvent(type="tool_task_completion", payload=completion))
        public_sources = [source.to_public_dict() for source in self.sources]
        public_events = [event.to_public_dict() for event in self.events]

        return ExternalContextResult(
            context_text=context_text,
            sources=self.sources,
            notices=self.notices,
            diagnostics={
                "external_context_enabled": int(self.enabled),
                "external_tool_called": self.selected_tool,
                "external_sources_total": len(self.sources),
                "external_sources_included": len(included_sources),
                "external_sources_raw_total": self.raw_sources_total,
                "external_sources_duplicate_count": self.duplicate_sources_total,
                "external_sources_dedup_strategy": "normalized_url_or_canonical_content_hash",
                "external_evidence_projection": {
                    "rounds": self.projection_reports,
                    "totals": PlannerObservationProjection.aggregate_diagnostics(self.projection_reports),
                },
                "external_context_chars": len(context_text or ""),
                "external_context_latency_ms": self.budget.elapsed_ms,
                "external_planning_latency_ms": self.planning_elapsed_ms,
                "external_execution_latency_ms": self.execution_elapsed_ms,
                "external_context_error": int(bool(self.error_message and not self.sources)),
                "external_tool_events_total": len(self.events),
                "external_agent_terminal_reason": self.terminal_reason,
                "external_tool_next_action": self.next_action,
                "external_tool_run_policy": self.service.run_policy.to_public_dict(),
                "external_tool_run_budget": self.budget.to_trace_payload(),
                "external_tool_workflow_aggregate_status": self.workflow_aggregate.status,
                "external_tool_workflow_aggregate": self.workflow_aggregate.to_trace_payload(),
                "external_tool_task_completion": completion,
                "skill_active": int(bool(self.skill_context)),
                "skill_key": self.skill_context.skill_key if self.skill_context else "none",
                "skill_version": self.skill_context.version if self.skill_context else "none",
            },
            details={
                "external_sources": public_sources,
                "execution_status_text": execution_status_text,
                "tool_plan": self.last_plan.to_public_dict() if self.last_plan else None,
                "tool_events": public_events,
                "active_skill": self.skill_context.to_public_dict() if self.skill_context else None,
                "tool_workflow_aggregate_status": self.workflow_aggregate.status,
                "tool_workflow_aggregate": self.workflow_aggregate.to_trace_payload(),
                "tool_workflow_next_action": self.next_action,
                "tool_task_completion": completion,
                "agent_declared_requirements": self.agent_state["requirements"] if self.adaptive else [],
                "tool_run_policy": self.service.run_policy.to_public_dict(),
                "tool_run_budget": self.budget.to_trace_payload(),
            },
            tool_plan=self.last_plan,
            tool_events=self.events,
            evidence_section=evidence_section,
        )
