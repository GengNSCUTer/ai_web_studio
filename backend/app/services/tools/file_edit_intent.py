"""仅解释用户原问题的文件编辑意图，不从工具正文获得写入授权。"""

from app.services.tools.file_intent import EDIT_TERMS, instruction_text, parse_file_intent, words

_EDIT = (*EDIT_TERMS, "diff", "补丁")
_EN_EDIT = {"edit", "modify", "replace", "rewrite", "patch", "write"}
_PREVIEW = ("提案", "草稿", "预览", "diff")
_NEGATIVE = ("不要", "不得", "请勿", "不许", "不允许", "禁止", "严禁", "无需", "不用", "别", "勿", "不可", "不")
_WRITE = ("覆盖", "修改", "编辑", "更改", "变更", "改写", "替换", "更新", "写入", "写回", "保存", "发布", "落盘")


def _file_hint(query):
    return bool(any(s in query for s in ("文件", "工作区", "项目文档"))
                or {"file", "workspace"}.intersection(words(query)) or parse_file_intent(query).references)


def _contains_edit(text):
    return any(s in text.lower() for s in _EDIT) or bool(_EN_EDIT.intersection(words(text)))


def _compact(text):
    return "".join(text.lower().replace("’", "'").split())


def _only_preview(value):
    for marker in ("仅", "只", "only", "just"):
        for tail in value.split(marker)[1:]:
            for prefix in ("允许", "需要", "生成", "看", "要", "提供", "做", "输出", "给出", "读", "a", ""):
                if tail.removeprefix(prefix).removeprefix("修改").startswith((*_PREVIEW, "只读", "查看", "preview", "draft")):
                    return True
    return "previewonly" in value or "draftonly" in value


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
    if not _contains_edit(query):
        return False
    text = " ".join(query.lower().replace("’", "'").split())
    for neg in (*_NEGATIVE, "do not ", "don't ", "never "):
        if neg not in text:
            continue
        for verb in (*_WRITE, *_EN_EDIT):
            for modifier in ("实际", "直接", ""):
                text = text.replace(neg + modifier + verb, "")
    return _contains_edit(text)


def write_requested(query):
    text = instruction_text(query)
    return (not preview_requested(query) and not _no_approval(_compact(query))
            and (any(term in text for term in EDIT_TERMS) or bool(_EN_EDIT.intersection(words(text)))))


def approval_requested(query: str) -> bool:
    value = _compact(query)
    return bool(not _no_approval(value) and not _only_preview(value)
                and (any(s in value for s in ("审批", "正式申请", "申请修改", "受控修改"))
                     or {"approval", "approve"}.intersection(words(query))
                     or any(0 <= tail.find(s) <= 8 for tail in value.split("确认后")[1:] for s in ("修改", "写入")))
                and _file_hint(query) and edit_requested(query) and not preview_requested(query))


def write_forbidden(goal):
    value = _compact(goal)
    if "只读" in value or _only_preview(value):
        return True
    # “未确认前不要写入”仍允许发起审批，后续独立的禁止指令继续生效。
    for neg in (*_NEGATIVE, "donot", "don't", "never", "no"):
        start = 0
        while (pos := value.find(neg, start)) >= 0:
            start = pos + len(neg)
            if value[max(0, pos-12):pos].rstrip("，,").endswith(("确认前", "确认之前", "未确认", "未经确认", "未经我确认", "未经用户确认")):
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
