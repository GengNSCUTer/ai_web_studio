"""只标注用户原文中的文件指称，不从规划结果、历史或工具内容生成授权。"""

from dataclasses import dataclass, replace
import re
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


# 保持引号中的名字完整。先识别原文对象，再解释对象之间的连接关系。
_EXTENSION = r"(?:md|txt|pdf|docx?|xlsx?|csv|jsonl?|ya?ml|toml|xml|html?|py|java|js|jsx|ts|tsx|log)"
_ID = r"(?<![A-Za-z0-9_])file[_ -]?id\s*(?:是|为|[:=：])\s*(?P<id_value>[a-zA-Z0-9_-]{1,64})(?![a-zA-Z0-9_-]|\.[a-zA-Z0-9])"
_QUOTE = r'''“[^”]*”|‘[^’]*’|《[^》]*》|〈[^〉]*〉|「[^」]*」|『[^』]*』|"[^"\n]*"|(?<![a-zA-Z])'[^'\n]*'|`[^`\n]*`'''
_READ = r"读取|阅读|核对|审阅|比较|对比|\b(?:read|inspect|compare)\b"
_NEGATION = r"不要|禁止|不用|无需|不需要|不得|请勿"
_DENY = rf"{_NEGATION}|别读|不读|不看|排除|跳过|忽略|除了|\b(?:do not|don['’]t|never|except|excluding|exclude|skip|ignore|without|not)\b"
_OUTPUT = r"生成|导出|另存|保存|写入|输出|引文|举例|示例|\b(?:export|save|generate|write|output|quote|example)\b"
_NAME = rf"(?:(?<![\w./=\\-])|(?<=[a-z])(?=[和与及]|{_DENY}|{_READ}|{_OUTPUT}))[\w.-]+?\.{_EXTENSION}(?![A-Za-z0-9_-]|\.[A-Za-z0-9])"
_OBJECT = re.compile(rf"(?P<quote>{_QUOTE})|(?P<identifier>{_ID})|(?P<name>{_NAME})", re.I)
_ACTION = re.compile(rf"(?P<denied>{_DENY})|(?P<read>{_READ})|(?P<other>{_OUTPUT})|(?P<reset>然后|之后|只|仅|但是|但|\b(?:then|only|but)\b)", re.I)
_BOUNDARY = re.compile(r"[，。；！？;!?\n]|\.(?=\s|$)")
_FILE_LABEL = r"(?:本地|工作区|项目)?(?:文件|文档)"
GLOBAL_FILE_EXCLUSION = re.compile(
    rf"(?:不要|禁止|不得|请勿|不用|别|无需|不)\s*(?:使用|用|读取|读|查看|搜索|访问|检查)?\s*(?:任何|所有)?{_FILE_LABEL}"
    r"|(?:只|仅)(?:(?:允许|使用|进行|通过|根据|依据|基于|访问|搜索|查询|从|在|用)\s*){0,2}(?:联网|网上|网页|官网)"
    r"|\b(?:do not|don't|never|no)\s+(?:(?:access|read|use|search)\s+)?(?:any\s+)?(?:(?:local|workspace)\s+)?files?\b", re.I)


def _bare_start(raw, gap, adjacent):
    # 动词与名字已分隔时，不得再剥掉文件名里的“阅读”“比较”等字样。
    stem = raw.rsplit(".", 1)[0]
    if adjacent and stem.startswith(("和", "与", "及")) and len(stem) > 1:
        return 1
    if re.search(rf"(?:{_READ}|{_DENY}|{_OUTPUT}|{_FILE_LABEL}|[和与及])\s+$", gap, re.I):
        return 0
    # 紧连的动词留在原句中供角色解析。全局禁令必须整体保留。
    if ban := GLOBAL_FILE_EXCLUSION.search(stem):
        return ban.end() if ban.end() < len(stem) else len(raw)
    for action in _ACTION.finditer(stem):
        if action.lastgroup == "reset" or action[0].isascii():
            continue
        end = action.end()
        if re.fullmatch(_NEGATION, action[0]) and (read := re.match(_READ, stem[end:])):
            end += read.end()
        if (label := re.match(_FILE_LABEL, stem[end:])) and end + label.end() < len(stem):
            end += label.end()
        return end if end < len(stem) else 0
    return 0


def _objects(text, offset=0):
    last = 0
    for match in _OBJECT.finditer(text):
        raw = match[0]
        start = match.start()
        gap = text[last:start]
        last = match.end()
        if match.lastgroup == "identifier":
            target = "file_id:" + match["id_value"]
        elif match.lastgroup == "name":
            prefix = _bare_start(raw, gap, start > 0 and not gap)
            start += prefix
            target = "file_name:" + raw[prefix:] if prefix < len(raw) else None
        else:
            value = raw[1:-1].strip()
            if identifier := re.fullmatch(_ID, value, re.I):
                target = "file_id:" + identifier["id_value"]
            elif re.match(r"(?:再)?(?:读取|阅读|核对|审阅|比较|对比)\s+", value):
                yield offset + match.start(), offset + match.end(), None, value
                continue
            elif re.fullmatch(rf'''[^/\\\n“”‘’《》〈〉「」『』"'`]+\.{_EXTENSION}''', value, re.I):
                target = "file_name:" + value
            else:
                # 引文内即使嵌套了命令，也只记录不可用的指称。
                yield offset + match.start(), offset + match.end(), None, value
                continue
        yield offset + start, offset + match.end(), target if target and ".." not in target else None, ""


def _trailing_denial(tail: str) -> bool:
    # 只接受紧随对象的禁读指令，逗号前可以有不含其他动作的说明。
    boundary = _BOUNDARY.search(tail)
    if boundary and boundary[0] == "，" and not _ACTION.search(tail[:boundary.start()]):
        tail = tail[boundary.end():]
    action = _BOUNDARY.split(tail, maxsplit=1)[0].strip()
    return bool(re.fullmatch(rf"(?:{_DENY})\s*(?:{_READ})|别读|不读", action, re.I))


def parse_file_intent(query: str) -> FileIntent:
    references = []
    role = "candidate"
    last = 0
    forbid = False
    for start, end, target, quote in _objects(query):
        gap = query[last:start]
        last = end
        # 全局禁令后紧跟具体对象时仅限制该对象，跨句不能借此消掉禁令。
        for ban in GLOBAL_FILE_EXCLUSION.finditer(gap):
            if not target or not re.fullmatch(r"\s*(?:[:：为是]\s*)?", gap[ban.end():]) or re.search(
                    r"只|仅|任何|所有|\bany\b", ban[0], re.I):
                forbid = True
        parts = _BOUNDARY.split(gap)
        if len(parts) > 1:
            role = "candidate"
        clause = parts[-1]
        # 否定跨越“工作区文件”等修饰语，遇到新的肯定指令或分句才解除。
        denied = False
        for action in _ACTION.finditer(clause):
            if action.lastgroup == "denied":
                denied = True
                role = "excluded"
            elif action.lastgroup == "reset":
                denied = False
                role = "candidate"
            elif action.lastgroup == "other":
                role = "other"
            elif not denied or re.search(r"联网|上网|网络|网页|\b(?:web|internet)\b", clause[:action.start()], re.I):
                role = "required"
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
    return FileIntent(tuple(references), forbid or bool(GLOBAL_FILE_EXCLUSION.search(tail)))
