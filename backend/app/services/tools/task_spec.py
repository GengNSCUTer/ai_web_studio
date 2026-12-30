"""从用户原问题与已审核Skill提取有限完成条件，不生成权限或工具参数。"""

from dataclasses import dataclass
import re

from app.services.evidence_validation import complete_workspace_pages
from app.services.tools.action_guard import NO_TOOLS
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


def explicit_file_targets(query: str, *, read_clause_only=False) -> tuple[str, ...]:
    """按原文顺序取显式 ID 和读取子句的文件名。引号内整体匹配，不能从路径或引文中再捞裸名。"""
    read = r"读取|阅读|核对|审阅|比较|对比|\b(?:read|inspect|compare)\b"
    deny = r"不要|禁止|不用|无需|不需要|不得|do not|don't|never"
    output = r"生成|导出|另存|保存|写入|\b(?:export|save|generate|write)\b"
    quoted = {}

    def mask(match):
        name = match[0][1:-1]
        if (re.fullmatch(r'[^/\\\n“”‘’"\x27`]+\.(?:md|txt|pdf|docx?)', name, re.I)
                and not re.search(rf"(?:{read})\s+", name, re.I)):
            quoted[match.start()] = name
        return " " * len(match[0])

    text = re.sub(r'“[^”]*”|‘[^’]*’|"[^"\n]*"|(?<![a-zA-Z])\x27[^\x27\n]*\x27|`[^`\n]*`', mask, query)
    targets, read_positions = [], set()
    for match in re.finditer(r"(?<![A-Za-z0-9_])file[_ -]?id\s*(?:是|为|[:=：])\s*([a-zA-Z0-9_-]{1,64})(?![a-zA-Z0-9_-]|\.[a-zA-Z0-9])", text, re.I):
        prefix = re.split(r"[，。；\n]", text[max(0, match.start()-600):match.start()])[-1]
        if not re.search(rf"(?:{deny})\s*(?:{read})?\s*$|{output}", prefix, re.I):
            targets.append((match.start(), "file_id:" + match[1]))
    for match in re.finditer(rf"(?:{read})([^，。；\n]{{1,600}})", text, re.I):
        if re.search(rf"(?:{deny})\s*$", text[max(0, match.start()-12):match.start()], re.I):
            continue
        clause = re.split(rf"然后|之后|后[，,]?|\bthen\b|{output}|{deny}", match[1], maxsplit=1, flags=re.I)[0]
        start = match.start(1)
        if read_clause_only:
            read_positions.update(range(start, start + len(clause)))
        names = [(i, quoted[i]) for i in range(start, start + len(clause))
                 if i in quoted and i + len(quoted[i]) + 2 <= start + len(clause)]
        names.extend((start + m.start(), m[0]) for m in re.finditer(
            r"(?<![A-Za-z0-9_./=\\-])[A-Za-z0-9_.-]+\.(?:md|txt|pdf|docx?)(?![A-Za-z0-9_-]|\.[A-Za-z0-9])", clause, re.I))
        targets.extend((i, "file_name:" + name) for i, name in names if ".." not in name)
    return tuple(dict.fromkeys(target for i, target in sorted(targets) if not read_clause_only or i in read_positions))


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


def build_task_spec(*, query: str, skill_context=None) -> TaskSpec | None:
    """仅复用已有意图及审核条件；无法识别时明确不评估，不能默认完成。"""
    preview, approval = preview_requirement(query), approval_requirement(query)
    contract = preview or approval or (
        skill_context.completion_contract if skill_context else infer_read_completion(query))
    if skill_context and not preview and not approval and not contract_applies(query=query, contract=contract):
        return None
    required = _effective_required_tool_keys(query=query, contract=contract)
    if not required:
        # file_id 的下划线不构成英文单词边界。只在肯定读取子句内补识别，不能覆盖 Skill 或禁用工具。
        if not skill_context and not NO_TOOLS.search(query) and re.search(r"file[_ -]?id", query, re.I):
            targets = explicit_file_targets(query, read_clause_only=True)
            if any(t.startswith("file_id:") for t in targets):
                return TaskSpec(query, ("workspace.files.read",), "required_tools", required_files=targets)
        return None
    return TaskSpec(goal=query, required_tools=required,
        evidence_mode="preview" if preview else "approval" if approval else "required_tools",
        required_files=explicit_file_targets(query) if not preview and not approval and "workspace.files.read" in required else ())
