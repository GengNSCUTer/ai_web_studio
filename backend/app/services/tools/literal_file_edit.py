"""明确字面替换的代码规划；只构造现有工具调用，不授予写入权限。"""

from dataclasses import dataclass, field

from app.services.tools.file_edit_intent import approval_requested, preview_requested

from app.services.tools.file_intent import parse_file_intent, words


def _non_executing(query):
    return any(term in query.lower() for term in ("假设", "如果", "示例", "例子", "示范", "只解释", "仅解释",
                "不要执行", "不执行", "不要申请", "不用申请", "禁止修改", "不要修改", "do not execute")) or bool(
                {"example", "hypothetical"}.intersection(words(query)))


def edit_names(text):
    intent = parse_file_intent(text)
    if intent.forbid_files:
        return set()
    return {target.split(":", 1)[1] for target in (*intent.required, *intent.candidates)
            if target.startswith("file_name:")}


@dataclass(frozen=True)
class LiteralFileEdit:
    file_name: str
    old: str
    new: str
    preview: bool


@dataclass(frozen=True)
class EditStep:
    tool_key: str | None
    reason: str
    arguments: dict = field(default_factory=dict)
    need_more: bool = False


def _quoted(text, start):
    pairs = {'“': '”', '‘': '’', '"': '"', "'": "'", '`': '`'}
    if start >= len(text) or text[start] not in pairs:
        return None
    end = text.find(pairs[text[start]], start + 1)
    if end < 0:
        return None
    value = text[start + 1:end]
    # 转义或嵌套引号可能改变字面含义，留给通用Planner澄清。
    if '\\' in value:
        return None
    return value, end + 1


def literal_replacement(query):
    """逐对匹配引号，保留字面空白和区间，不从引文中提取第二条指令。"""
    i = 0
    matches = []
    while i < len(query):
        if query[i] not in "“‘\"'`":
            i += 1
            continue
        old = _quoted(query, i)
        if not old:
            return None
        prefix = query[:i].rstrip()
        i = old[1]
        if not prefix.lower().endswith(("把", "将", "replace")):
            continue
        tail = query[i:].lstrip()
        connector = next((s for s in ("替换为", "替换成", "修改为", "更新为", "改为", "改成", "with")
                          if tail.lower().startswith(s)), None)
        if not connector:
            return None
        new = _quoted(query, len(query) - len(tail[len(connector):].lstrip()))
        if not new or not old[0] or old[0] == new[0] or max(len(old[0]), len(new[0])) > 12000:
            return None
        i = new[1]
        matches.append((old[0], new[0], len(prefix), i))
    return matches[0] if len(matches) == 1 else None


def parse_literal_edit(query: str) -> LiteralFileEdit | None:
    preview = preview_requested(query)
    if not (preview or approval_requested(query)) or _non_executing(query):
        return None
    pair = literal_replacement(query)
    if not pair:
        return None
    old, new, start, end = pair
    names = edit_names(query[:start] + " " + query[end:])
    if len(names) != 1:
        return None
    return LiteralFileEdit(next(iter(names)), old, new, preview)


def parse_edit_discovery(query):
    """已明确单一文件的复杂编辑也可先定位/读取；old为空时绝不由代码猜编辑参数。"""
    if not (preview_requested(query) or approval_requested(query)) or _non_executing(query):
        return None
    names = edit_names(query)
    if len(names) != 1 or '..' in next(iter(names)):
        return None
    return LiteralFileEdit(next(iter(names)), '', '', preview_requested(query))


def next_edit_step(request: LiteralFileEdit, query, observations, candidate_keys) -> EditStep | None:
    """仅使用本次规范观察中的ID、可用原文与版本；歧义/缺失不猜测、不重复试探。"""
    edit_key = 'workspace.files.propose_edit' if request.preview else 'workspace.files.apply_edit'
    target_reads = [item for item in observations if item.get('source_type') == 'workspace_file_read'
                    and (item.get('metadata') or {}).get('tool_key') == 'workspace.files.read'
                    and (item.get('metadata') or {}).get('file_name') == request.file_name]
    read_pairs = {(item['metadata'].get('file_id'), item['metadata'].get('revision_id')) for item in target_reads
                  if item['metadata'].get('file_id') and item['metadata'].get('revision_id')}
    complete = any(
        (meta := item.get('metadata') or {}).get('tool_key') == edit_key
        and any(meta.get('file_id') == pair[0] for pair in read_pairs)
        and ((request.preview and item.get('source_type') == 'workspace_file_edit_preview'
              and (meta.get('file_id'), meta.get('revision_id')) in read_pairs)
             or (not request.preview and item.get('source_type') == 'workspace_file_edit_approval'
                 and meta.get('approval_id') and meta.get('run_id'))
             or (not request.preview and item.get('source_type') == 'workspace_file_revision' and meta.get('applied') is True))
        for item in observations)
    if complete:
        return EditStep(None, 'literal_edit_completed')
    if any(item.get('source_type') in {'tool_error_feedback', 'tool_quality_feedback'} for item in observations):
        return EditStep(None, 'literal_edit_tool_refused')
    reads = [item for item in observations if item.get('source_type') == 'workspace_file_read'
             and (item.get('metadata') or {}).get('tool_key') == 'workspace.files.read']
    if reads:
        reads = [item for item in reads if (item.get('metadata') or {}).get('file_name') == request.file_name]
        if len(reads) != 1 or reads[0].get('excerpt_status') != 'available':
            return EditStep(None, 'literal_edit_unavailable')
        item, meta = reads[0], reads[0]['metadata']
        text = item.get('excerpt')
        if not isinstance(text, str) or not meta.get('file_id') or not meta.get('revision_id'):
            return EditStep(None, 'literal_edit_unavailable')
        if not request.old:
            # 复杂改写只在真实原文可见后交给LLM生成参数，不重复请模型定位同一文件。
            return None
        if text.count(request.old) != 1:
            return EditStep(None, 'literal_edit_ambiguous' if text.count(request.old) > 1 else 'literal_edit_not_found')
        if edit_key not in candidate_keys:
            return EditStep(None, 'literal_edit_not_allowed')
        # 全文唯一性与当前版本仍由Executor/审批服务检查，片段不能证明全文唯一。
        return EditStep(edit_key, 'literal_edit_verified', {'file_id': meta['file_id'],
            'expected_revision_id': meta['revision_id'], 'old_string': request.old, 'new_string': request.new})
    searches = [item for item in observations if item.get('source_type') == 'workspace_file_search'
                and (item.get('metadata') or {}).get('tool_key') == 'workspace.files.search']
    if searches:
        ids = {item['metadata'].get('file_id') for item in searches} - {None, ''}
        incomplete = any(str(item['metadata'].get(key, '')).lower() == 'true'
                         for item in searches for key in ('has_more', 'results_truncated'))
        if len(ids) != 1 or incomplete:
            return EditStep(None, 'literal_edit_ambiguous' if ids else 'literal_edit_not_found')
        if 'workspace.files.read' not in candidate_keys:
            return EditStep(None, 'literal_edit_not_allowed')
        return EditStep('workspace.files.read', 'literal_edit_read', {'file_id': next(iter(ids))}, True)
    if 'workspace.files.search' not in candidate_keys:
        return EditStep(None, 'literal_edit_not_allowed')
    return EditStep('workspace.files.search', 'literal_edit_locate',
                    {'query': request.file_name, 'file_name': request.file_name}, True)
