"""同一轮验收结果的两种视图。规划可定位原任务，时间线只显示类别与状态。"""

from app.services.evidence_validation import usable_evidence
from app.services.tools.agent_requirements import check_requirements
from app.services.tools.completion_verifier import CompletionVerdict, verify_completion
from app.services.tools.task_spec import TaskSpec
from app.services.tools.file_scope import ToolRestriction


FILE_LOOKUP_TOOLS = frozenset({"workspace.files.list", "workspace.files.search", "workspace.files.read"})
FILE_LOOKUP_SCOPE = ToolRestriction(allow=FILE_LOOKUP_TOOLS)

_TOOL_KINDS = {
    "workspace.files.read": "resource",
    "workspace.files.propose_edit": "preview",
    "workspace.files.apply_edit": "approval",
    "agent.artifacts.render": "artifact",
}
_DECLARED = {"resource", "artifact", "approval", "date_coverage", "page_coverage", "group_count", "group_evidence"}


def current_goals(spec, requirements, sources):
    """恢复后的旧回执和上轮报告都不能替代当前证据。"""
    available = [s for s in sources if not s.metadata.get("agent_evidence_stale") and usable_evidence(s)]
    verdict = verify_completion(spec=spec, sources=available, terminal_reason="completed") if spec else None
    return verdict, check_requirements(requirements, available)


def _goals(spec: TaskSpec | None, verdict: CompletionVerdict | None, requirements, report):
    satisfied = set(verdict.satisfied if verdict else ())
    missing = set(verdict.missing if verdict else ())
    pending = "user_approval_and_applied_revision" in missing
    goals = {}
    if spec:
        for tool in spec.required_tools:
            kind = _TOOL_KINDS.get(tool, "tool")
            targets = spec.required_files if tool == "workspace.files.read" and spec.required_files else (tool,)
            for target in targets:
                key = (kind, target if target != tool or kind == "tool" else "")
                verified = target in satisfied and target not in missing and not (kind == "approval" and pending)
                goals[key] = (kind, verified, target)
    # 类型和实际校验参数相同即为同一要求。锚点措辞不参与判定，日期范围、对象各自保留。
    for requirement, result in zip(requirements, report):
        kind = requirement["kind"]
        if kind not in _DECLARED:
            continue
        target = requirement["target"]
        if kind == "resource" and any((kind, f"{prefix}:{target}") in goals for prefix in ("file_name", "file_id")):
            continue
        key = (kind, target)
        if kind == "date_coverage":
            key += (requirement["start"], requirement["end"])
        # 同组计数不同下限须同时满足。模型不能将任务合同或待审批的写入改判为通过。
        verified = result["status"] == "verified" and not (kind == "approval" and pending)
        if key in goals:
            _, previous, anchor = goals[key]
            goals[key] = (kind, previous and verified, anchor)
        else:
            goals[key] = (kind, verified, requirement["anchor"])
    return [{"kind": kind, "status": "verified" if verified else "unverified", "anchor": anchor}
            for kind, verified, anchor in goals.values()]


def goal_steps(spec, verdict, requirements, report) -> list[dict]:
    return [{"kind": row["kind"], "status": row["status"]}
            for row in _goals(spec, verdict, requirements, report)]


def goal_progress(steps):
    return {"goal_steps": steps[:24], "goal_steps_total": len(steps),
            "goal_steps_verified": sum(row["status"] == "verified" for row in steps)}


def planner_goals(spec, requirements, sources):
    verdict, report = current_goals(spec, requirements, sources)
    return _goals(spec, verdict, requirements, report)


def body_refs(sources):
    """可供推断的工作区正文，最终引用仍以进入回答提示的部分为准。"""
    return {i for i, source in enumerate(sources, 1)
            if source.provider == "workspace" and source.source_type == "workspace_file_read"
            and source.metadata.get("tool_key") == "workspace.files.read"
            and not source.metadata.get("agent_evidence_stale") and usable_evidence(source)}


def evidence_needs(items, query, sources):
    """参考 DeepSeek Harness 的 todo 整表替换。规划假设不参与目标验收或进展计数。"""
    bodies = body_refs(sources)
    needs = []
    for item in items:
        anchor = item.anchor.strip()
        if not anchor or anchor not in query:
            continue
        row = {"anchor": anchor, "missing": item.missing, "refs": sorted(bodies.intersection(item.refs))}
        if row not in needs:
            needs.append(row)
    return needs
