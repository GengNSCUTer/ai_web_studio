"""从用户原问题与已审核Skill提取有限完成条件，不生成权限或工具参数。"""

from dataclasses import dataclass

from app.services.evidence_validation import complete_workspace_pages
from app.services.tools.file_intent import parse_file_intent
from app.services.tools.completion_contract import infer_read_completion, contract_applies, _effective_required_tool_keys
from app.services.tools.edit_preview_completion import preview_requirement, approval_requirement


@dataclass(frozen=True)
class TaskSpec:
    goal: str
    required_tools: tuple[str, ...]
    evidence_mode: str
    # 当前仅核对工具证据；不等价于报告、引用或自然语言结论已全部正确。
    assessment_scope: str = "declared_tool_evidence"
    required_files: tuple[str, ...] = ()


def explicit_file_targets(query: str) -> tuple[str, ...]:
    return parse_file_intent(query).required


def missing_file_targets(spec: TaskSpec | None, sources: list) -> tuple[str, ...]:
    """读取必须对应目标资料；搜索、空结果、节选或低质量证据不能替代正文。"""
    if spec is None or not spec.required_files:
        return ()
    available = set()
    complete_pages = complete_workspace_pages(sources)
    for source in sources:
        meta = source.metadata
        if (source.source_type != "workspace_file_read" or meta.get("tool_key") != "workspace.files.read"
                or not source.used_in_prompt or not source.display_text.strip() or meta.get("empty_reason")
                or meta.get("quality_status", "valid") != "valid"
                or (id(source) not in complete_pages and (meta.get("evidence_pretruncated") or meta.get("citation_body_truncated")))):
            continue
        for key in ("file_id", "file_name"):
            if meta.get(key):
                available.add(f"{key}:{meta[key]}")
    return tuple(target for target in spec.required_files if target not in available)


def build_task_spec(*, query: str, skill_context=None, auto=False) -> TaskSpec | None:
    """仅复用已有意图及审核条件；无法识别时明确不评估，不能默认完成。"""
    preview, approval = preview_requirement(query), approval_requirement(query)
    intent = parse_file_intent(query)
    contract = preview or approval or (
        skill_context.completion_contract if skill_context else infer_read_completion(query, auto=auto))
    if skill_context and not preview and not approval and not contract_applies(query=query, contract=contract):
        return None
    required = _effective_required_tool_keys(query=query, contract=contract)
    if not required:
        return None
    return TaskSpec(goal=query, required_tools=required,
        evidence_mode="preview" if preview else "approval" if approval else "required_tools",
        required_files=intent.required if not preview and not approval and "workspace.files.read" in required else ())
