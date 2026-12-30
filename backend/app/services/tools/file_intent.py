"""只标注用户原文中的文件指称，不从规划结果、历史或工具内容生成授权。"""

from dataclasses import dataclass, replace
from typing import Literal


@dataclass(frozen=True)
class FileReference:
    target: str
    start: int
    end: int
    role: Literal["required", "excluded", "other", "candidate"]


@dataclass(frozen=True)
class FileIntent:
    references: tuple[FileReference, ...]
    forbid_files: bool

    def targets(self, *roles):
        return tuple(dict.fromkeys(ref.target for ref in self.references if ref.role in roles))

    @property
    def required(self):
        blocked = set(self.targets("excluded"))
        return tuple(t for t in self.targets("required") if t not in blocked)

    @property
    def candidates(self):
        blocked = set(self.targets("excluded", "other", "required"))
        return tuple(t for t in self.targets("candidate") if t not in blocked)


_EXTENSIONS = frozenset("md txt pdf doc docx xls xlsx csv json jsonl yml yaml toml xml htm html py java js jsx ts tsx log".split())
_PAIRS = dict(zip("“‘《〈「『\"'`", "”’》〉」』\"'`"))
_READ = "读取 阅读 核对 审阅 比较 对比 read inspect compare".split()
_DENY = "不要 禁止 不用 无需 不需要 不得 请勿 别读 不读 不看 排除 跳过 忽略 除了 don't never except excluding exclude skip ignore without not".split()
EDIT_TERMS = ("修改", "编辑", "替换", "重构", "写入", "改成", "改为", "更改")
_OUTPUT = "生成 导出 另存 保存 写入 输出 引文 举例 示例 export save generate write output quote example".split()
_ACTIONS = {term: role for role, terms in (
    ("excluded", _DENY), ("required", _READ), ("other", _OUTPUT),
    ("candidate", "然后 之后 只 仅 但是 但 then only but".split())
) for term in terms}
_LABELS = tuple(place + kind for place in ("工作区", "本地", "项目", "") for kind in ("文件", "文档"))


def ascii_word(ch):
    return ch.isascii() and (ch.isalnum() or ch == "_")


def words(text):
    """保留英文词边界，中文指令用原文字面位置。"""
    start = None
    for i, ch in enumerate(text + " "):
        if ascii_word(ch):
            if start is None:
                start = i
        elif start is not None:
            yield text[start:i].lower()
            start = None


def _actions(text):
    i = 0
    while i < len(text):
        if ascii_word(text[i]):
            end = i + 1
            while end < len(text) and (ascii_word(text[end]) or text[end] in "'’"):
                end += 1
            term = text[i:end].lower().replace("’", "'")
        else:
            term = next((s for s in _ACTIONS if text.startswith(s, i)), text[i])
            end = i + len(term)
        if term in _ACTIONS:
            yield i, end, _ACTIONS[term]
        i = end


def _ban(text, named=False):
    """紧接具名对象的“不要读取文件”仅限制该对象，量词及跨句禁令仍全局有效。"""
    compact = "".join(text.split()).rstrip(":：为是")
    for term in ("不要", "禁止", "不得", "请勿", "不用", "别", "无需", "不", "只", "仅"):
        for part in compact.split(term)[1:]:
            if term in ("只", "仅"):
                if any(part.startswith(word) and part[len(word):].startswith(("联网", "网上", "网页", "官网"))
                       for word in ("", "允许", "使用", "进行", "通过", "根据", "依据", "基于", "访问", "搜索", "查询", "从", "在", "用", "允许使用")):
                    return True
                continue
            for prefix in ("使用", "用", "读取", "读", "查看", "搜索", "访问", "检查", ""):
                if part.startswith(prefix):
                    label = part[len(prefix):]
                    if label.removeprefix("任何").removeprefix("所有").startswith(_LABELS) and (
                            not named or label not in _LABELS or not compact.endswith(term + part)):
                        return True
    english = " ".join(text.lower().replace("’", "'").translate(
        str.maketrans(dict.fromkeys(",，。；！!？?;", " "))).split()).rstrip(":：")
    for denial in ("do not", "don't", "never", "no"):
        for part in (" " + english).split(" " + denial + " ")[1:]:
            tokens = part.split()
            for group in (("access", "read", "use", "search"), ("any",), ("local", "workspace")):
                if tokens and tokens[0] in group:
                    tokens.pop(0)
            if tokens and tokens[0].rstrip(",.;!?，。；") in ("file", "files") and (
                    not named or part.startswith("any ") or " any " in part or part.split()[-1] != tokens[0]
                    or tokens[0] not in ("file", "files") or text.rstrip().endswith(tuple(",，。；！!？?;"))):
                return True
    return False


def _bare_start(stem, gap, adjacent):
    if adjacent and stem.startswith(("和", "与", "及")) and len(stem) > 1:
        return 1
    if gap and gap[-1].isspace() and gap.rstrip().lower().endswith((*_ACTIONS, *_LABELS, "和", "与", "及")):
        return 0
    if stem.startswith("请为") and len(stem) > 2:
        return 2
    for prefix in ("正式申请", "申请", "请", ""):
        for edit in EDIT_TERMS:
            if edit != "写入" and stem.startswith(prefix + edit) and len(prefix + edit) < len(stem):
                return len(prefix + edit)
    # 仅剥离开头的明确指令，不从“销售比较表”中间截出“表”。
    for start, end, role in _actions(stem):
        if role == "candidate" or stem[start:end].isascii():
            continue
        if role == "required" and start and not stem[:start].endswith(("请", "请帮我", "直接", "再", "只", "仅", "先", "并", "然后", "后")):
            return 0
        if stem[start:end] in ("不要", "禁止", "不用", "无需", "不需要", "不得", "请勿"):
            end += next((len(s) for s in _READ if stem.startswith(s, end)), 0)
        end += next((len(s) for s in (*_LABELS, "工作区") if stem.startswith(s, end) and end + len(s) < len(stem)), 0)
        if _ban(stem):
            end += next((len(s) for s in ("所有", "任何") if stem.startswith(s, end)), 0)
            end += next((len(s) for s in _LABELS if stem.startswith(s, end)), 0)
        return end if end < len(stem) else 0
    return 0


def _identifier(text, i):
    if i and ascii_word(text[i - 1]):
        return None
    if text[i:i+7].lower() not in ("file_id", "file id", "file-id") and text[i:i+6].lower() != "fileid":
        return None
    j = i + (6 if text[i:i+6].lower() == "fileid" else 7)
    while j < len(text) and text[j].isspace():
        j += 1
    if j >= len(text) or text[j] not in "是为:=：":
        return None
    j += 1
    while j < len(text) and text[j].isspace():
        j += 1
    end = j
    while end < len(text) and (ascii_word(text[end]) or text[end] == "-"):
        end += 1
    if 0 < end - j <= 64 and not _continuation(text, end):
        return end, "file_id:" + text[j:end]


def _continuation(text, end):
    return (end < len(text) and (ascii_word(text[end]) or text[end] == "-"
            or (text[end] == "." and end + 1 < len(text) and ascii_word(text[end+1]))))


def _objects(text, offset=0):
    i = last = 0
    while i < len(text):
        ch = text[i]
        if ch in _PAIRS and not (ch == "'" and i and ascii_word(text[i-1])):
            end = text.find(_PAIRS[ch], i+1)
            if end > i:
                raw = text[i+1:end]
                value = raw.strip()
                target = None
                if (identifier := _identifier(value, 0)) and identifier[0] == len(value):
                    target = identifier[1]
                elif (value.rpartition(".")[2].lower() in _EXTENSIONS and value.rpartition(".")[0]
                      and not any(c in value for c in (*_PAIRS, *_PAIRS.values(), "/", "\\", "\n", ".."))
                      and value.removeprefix("再").split()[0] not in _READ[:6]):
                    target = "file_name:" + value
                yield offset+i, offset+end+1, target, "" if target else raw
                i = last = end+1
                continue
        if identifier := _identifier(text, i):
            end, target = identifier
            yield offset+i, offset+end, target, ""
            i = last = end
            continue
        if ch.isalnum() or ch in "_.-":
            start = i
            while i < len(text) and (text[i].isalnum() or text[i] in "_.-"):
                if i > start and text[i] in "fF" and _identifier(text, i):
                    break
                if text[i] == "." and i > start:
                    end = i+1
                    while end < len(text) and ascii_word(text[end]):
                        end += 1
                    if text[i+1:end].lower() in _EXTENSIONS and not _continuation(text, end):
                        if not start or text[start-1] not in "/=\\":
                            start += _bare_start(text[start:i], text[last:start], start == last and bool(last))
                            name = text[start:end]
                            yield offset+start, offset+end, "file_name:" + name if ".." not in name else None, ""
                            last = end
                        i = end
                        break
                i += 1
            continue
        i += 1


def instruction_text(text):
    """移除带引号的文本与文件名，避免把正文或文件名里的写入词当成指令。"""
    parts = []
    last = 0
    for start, end, _, _ in _objects(text):
        parts.append(text[last:start])
        last = end
    parts.append(text[last:])
    return " ".join(parts)


def _clauses(text):
    start = 0
    for i, ch in enumerate(text):
        if ch in "，。；！？;!?\n" or (ch == "." and (i+1 == len(text) or text[i+1].isspace())):
            yield text[start:i], ch
            start = i+1
    yield text[start:], ""


def _trailing_denial(tail):
    clauses = iter(_clauses(tail))
    action, boundary = next(clauses)
    if boundary == "，" and not any(_actions(action)):
        action, _ = next(clauses)
    value = "".join(action.lower().replace("’", "'").split())
    return value in ("别读", "不读") or any(value.removeprefix(s) in _READ for s in (*_DENY, "donot") if value.startswith(s))


def parse_file_intent(query: str) -> FileIntent:
    references = []
    role = "candidate"
    last = 0
    forbid = False
    for start, end, target, quote in _objects(query):
        gap = query[last:start]
        last = end
        forbid |= _ban(gap, named=bool(target))
        denied = False
        for clause, boundary in _clauses(gap):
            if boundary:
                role = "candidate"
                continue
            for pos, _, action in _actions(clause):
                if action in ("excluded", "candidate"):
                    denied = action == "excluded"
                    role = action
                elif action == "other" or not denied or any(
                        s in clause[:pos].lower() for s in ("联网", "上网", "网络", "网页", "web", "internet")):
                    role = action
        if target:
            references.append(FileReference(target, start, end, role))
        elif not quote and role == "excluded":
            forbid = True
        elif quote:
            for a, b, nested, _ in _objects(quote, start + 1):
                if nested:
                    references.append(FileReference(nested, a, b, "other"))
    tail = query[last:]
    if references and references[-1].end == last and references[-1].role in ("required", "candidate"):
        if _trailing_denial(tail):
            references[-1] = replace(references[-1], role="excluded")
    return FileIntent(tuple(references), forbid or _ban(tail))


def files_forbidden(text):
    return parse_file_intent(text).forbid_files
