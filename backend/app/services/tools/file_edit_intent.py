"""仅解释用户原问题的文件编辑意图，不从工具正文获得写入授权。"""

import re


FILE_HINT = re.compile(r"文件|工作区|项目文档|\.(?:md|txt|py|json|ya?ml|docx?)(?=$|[^A-Za-z0-9_])|\b(?:file|workspace)\b", re.I)
EDIT_ACTION = re.compile(r"修改|编辑|替换|重构|diff|补丁|写入|改成|改为|更改|\b(?:edit|modify|replace|rewrite|patch|write)\b", re.I)
PREVIEW = re.compile(r"提案|草稿|预览|diff|\b(?:proposal|preview|draft|patch)\b", re.I)


def preview_requested(query: str) -> bool:
    """明确要求文件修改预览时走无写入能力；普通报告草稿不属于文件编辑。"""

    if re.search(r"(?:不要|不用|无需|别)(?:生成|提供|做)?(?:修改)?(?:提案|草稿|预览|diff)|\b(?:no|without)\s+(?:draft|preview|proposal)\b", query, re.I):
        return False
    # Diff既可用于只读预览，也可作为正式审批的展示内容。不能仅凭Diff一词
    # 把明确“创建审批”的请求降成只读预览；但明确“只预览”仍优先，绝不等于批准。
    only_preview = re.search(r"(?:仅|只)(?:生成|提供|做|给出|读)?(?:修改)?(?:提案|草稿|预览|diff)|\b(?:only|just)\s+(?:a\s+)?(?:preview|draft|diff)\b", query, re.I)
    formal_approval = re.search(r"正式申请|申请修改|(?:创建|生成|发起).{0,18}审批|等待.{0,8}审批|\brequest\s+(?:an?\s+)?approval\b", query, re.I)
    no_approval = re.search(r"(?:不要|不用|无需|别)(?:创建|生成|发起|申请)?审批|\b(?:no|without)\s+approval\b", query, re.I)
    if formal_approval and not only_preview and not no_approval:
        return False
    return bool(FILE_HINT.search(query) and PREVIEW.search(query) and EDIT_ACTION.search(query))


def edit_requested(query: str) -> bool:
    """禁止实际写入不等于禁止生成只读Diff，其他否定编辑指令仍然生效。"""

    if preview_requested(query):
        return True
    text = re.sub(r"(?:不要|不用|别|无需|不)(?:实际|直接)?(?:修改|编辑|替换|写入)", "", query)
    text = re.sub(r"\b(?:do not|don't|never)\s+(?:edit|modify|replace|rewrite|write)(?:\s+files)?\b", "", text, flags=re.I)
    return bool(EDIT_ACTION.search(text))


def approval_requested(query: str) -> bool:
    """用户明确申请文件修改审批，不把上一轮只读预览自动变成写入授权。"""

    return bool(FILE_HINT.search(query) and edit_requested(query) and not preview_requested(query)
                and re.search(r"审批|正式申请|申请修改|受控修改|确认后.{0,8}(?:修改|写入)|\b(?:approval|approve)\b", query, re.I))


def write_forbidden(goal):
    compact = re.sub(r'\s+', '', goal)
    # 「未确认前不要写入」是有条件的禁止，仍可展示待确认提案。
    compact = re.sub(r'(?:未(?:经)?(?:我|用户)?确认前?|(?:我|用户)?确认之?前)[，,]?(?:不要|不得|请勿|禁止|不允许|不)'
                     r'(?:直接|自动)?(?:覆盖|写入|写回|修改|更改|替换)', '', compact)
    return bool(re.search(r'(?:只|仅)(?:允许|需要|生成|看|要|提供|做|输出)?(?:预览|草稿|只读|查看|diff)|'
                          r'(?:不要|不得|请勿|不许|不允许|禁止|严禁|无需|不用|别|勿|不可|不)(?:实际|自动|直接|再|对原件)?'
                          r'(?:覆盖|修改|更改|变更|改写|替换|更新|写入|写回|保存|发布|落盘)|只读|'
                          r'(?:donot|don.t|never|no)(?:overwrite|write|edit|modify|replace|save)|'
                          r'(?:only|just)(?:a)?(?:preview|draft)|(?:preview|draft)only', compact, re.I))


def needs_confirmation(goal):
    return bool(write_forbidden(goal) or approval_requested(goal) or preview_requested(goal) or re.search(
        r'确认|审批|批准|审核|预览|草稿|禁止写|不要写|不可覆盖|不得覆盖|confirm|approv|preview|draft|do not (?:overwrite|write)', goal, re.I))
