"""仅解释用户原问题的文件编辑意图，不从工具正文获得写入授权。"""

from itertools import chain

from app.services.tools.file_intent import EDIT_TERMS, _clauses, _objects, instruction_text, parse_file_intent, words

_ASSIGN = ("改为", "改成")
_DIRECT = tuple(term for term in EDIT_TERMS if term not in _ASSIGN)
_EDIT = (*_DIRECT, "diff", "补丁")
_EN_EDIT = {"edit", "modify", "replace", "rewrite", "patch", "write"}
_PREVIEW = ("提案", "草稿", "预览", "diff")
_NEGATIVE = ("不要", "不得", "请勿", "不许", "不允许", "禁止", "严禁", "无需", "不用", "别", "勿", "不可", "不")
_WRITE = ("覆盖", "修改", "编辑", "更改", "变更", "改写", "替换", "更新", "写入", "写回", "保存", "发布", "落盘")


def _file_hint(query):
    return bool(any(s in query for s in ("文件", "工作区", "项目文档"))
                or {"file", "workspace"}.intersection(words(query)) or parse_file_intent(query).references)


def _assignment_requested(query):
    """连接词只连接同一分句中的明确更改对象和新值，不能借用前句提过的文件。"""
    if not any(term in query for term in _ASSIGN):
        return False
    # 分句只在对象之间切分。文件名、所选正文和引用中的指令均不参与匹配。
    last = 0
    subject = False
    clause_start = True
    denied = False
    for start, end, target, quote in chain(_objects(query), [(len(query), len(query), None, "")]):
        gap = query[last:start].replace(",", "，")
        for clause, boundary in _clauses(gap):
            text = "".join(clause.split()).removeprefix("请")
            for term in _ASSIGN:
                before, marker, after = text.partition(term)
                if not marker or not (after or (not boundary and (target or quote.strip()))):
                    continue
                if denied or any(neg in before for neg in _NEGATIVE):
                    continue
                if subject and (not before or (before.startswith(("中将", "中把")) and len(before) > 2)):
                    return True
                noun = (before.removeprefix("中").removeprefix("的") if subject else
                        before.removeprefix("把").removeprefix("将"))
                if noun in ("文件", "正文", "标题", "内容", "选中的内容"):
                    return True
            if boundary:
                subject = denied = False
                clause_start = True
            else:
                # 保留同句的否定与文件归属，如“不要把 a.md 中的‘旧值’改成…”。
                denied |= any(neg in text for neg in _NEGATIVE)
                subject = bool(target or quote.strip()) and (
                    text in ("把", "将") or (clause_start and (not text or text in _PREVIEW)) or
                    (subject and text in ("的", "中", "中的", "中把", "中将")))
                clause_start = False
        last = end
    return False


def _contains_edit(query):
    text = instruction_text(query)
    return (any(s in text.lower() for s in _EDIT) or bool(_EN_EDIT.intersection(words(text)))
            or _assignment_requested(query))


def _compact(text):
    return "".join(text.lower().replace("’", "'").split())


def _only_preview(value):
    for marker in ("仅", "只", "only", "just"):
        for tail in value.split(marker)[1:]:
            for prefix in ("允许", "需要", "生成", "看", "要", "提供", "做", "输出", "给出", "读", "a", ""):
                if tail.removeprefix(prefix).removeprefix("修改").startswith((*_PREVIEW, "只读", "查看", "preview", "draft")):
                    return True
    return "previewonly" in value or "draftonly" in value


def preview_only(query):
    """仅展示内容的约束独立于是否能够识别具体的文件编辑任务。"""
    return _only_preview(_compact(query))


def _no_approval(value):
    return any(tail.startswith(("审批", "创建审批", "生成审批", "发起审批", "申请审批", "approval"))
               for marker in (*_NEGATIVE, "no", "without") for tail in value.split(marker)[1:])


def preview_requested(query: str) -> bool:
    value = _compact(query)
    if not (any(s in value for s in _PREVIEW) or {"proposal", "preview", "draft", "patch"}.intersection(words(query))):
        return False
    for marker in (*_NEGATIVE, "no", "without"):
        for tail in value.split(marker)[1:]:
            if any(tail.removeprefix(verb).removeprefix("修改").startswith((*_PREVIEW, "draft", "preview", "proposal"))
                   for verb in ("生成", "提供", "做", "")):
                return False
    formal = any(s in value for s in ("正式申请", "申请修改", "requestapproval", "requestaapproval", "requestanapproval"))
    formal |= any(0 <= tail.find("审批") <= limit for verb, limit in (
        ("创建", 18), ("生成", 18), ("发起", 18), ("等待", 8)) for tail in value.split(verb)[1:])
    if formal and not _only_preview(value) and not _no_approval(value):
        return False
    return _file_hint(query) and _contains_edit(query)


def edit_requested(query: str) -> bool:
    """只读预览仍需编辑工具，否定的写入指令本身不能授权。"""
    if preview_requested(query):
        return True
    if _assignment_requested(query):
        return True
    text = " ".join(instruction_text(query).lower().replace("’", "'").split())
    for neg in (*_NEGATIVE, "do not ", "don't ", "never "):
        if neg not in text:
            continue
        for verb in (*_WRITE, *_EN_EDIT):
            for modifier in ("实际", "直接", ""):
                text = text.replace(neg + modifier + verb, "")
    return any(s in text for s in _EDIT) or bool(_EN_EDIT.intersection(words(text)))


def write_requested(query):
    text = instruction_text(query)
    return (not preview_requested(query) and not _no_approval(_compact(query))
            and (any(term in text for term in _DIRECT) or bool(_EN_EDIT.intersection(words(text)))
                 or _assignment_requested(query)))


def approval_requested(query: str) -> bool:
    value = _compact(query)
    return bool(not _no_approval(value) and not _only_preview(value)
                and (any(s in value for s in ("审批", "正式申请", "申请修改", "受控修改"))
                     or {"approval", "approve"}.intersection(words(query))
                     or any(0 <= tail.find(s) <= 8 for tail in value.split("确认后")[1:] for s in ("修改", "写入")))
                and _file_hint(query) and edit_requested(query) and not preview_requested(query))


def write_forbidden(goal, *, proposal=False):
    value = _compact(goal)
    if "只读" in value or preview_only(goal):
        return True
    # “未确认前不要写入”仍允许发起审批，后续独立的禁止指令继续生效。
    for neg in (*_NEGATIVE, "撤回", "取消", "donot", "don't", "never", "no"):
        start = 0
        while (pos := value.find(neg, start)) >= 0:
            start = pos + len(neg)
            if value[max(0, pos-12):pos].rstrip("，,").endswith(("确认前", "确认之前", "未确认", "未经确认", "未经我确认", "未经用户确认")):
                continue
            # 申请人工确认与禁止直接应用可以同时成立，禁止修改本身仍优先。
            if proposal and value.startswith(("直接写入", "自动写入"), start):
                continue
            if any(value.startswith(prefix, start) and value.startswith(
                    (*_WRITE, "overwrite", "write", "edit", "modify", "replace", "save"), start+len(prefix))
                   for prefix in ("实际", "自动", "直接", "再", "对原件", "")):
                return True
    return False


def needs_confirmation(goal):
    return (write_forbidden(goal) or approval_requested(goal) or preview_requested(goal)
            or any(s in goal.lower() for s in ("确认", "审批", "批准", "审核", "预览", "草稿", "禁止写", "不要写",
                                                "不可覆盖", "不得覆盖", "confirm", "approv", "preview", "draft")))
