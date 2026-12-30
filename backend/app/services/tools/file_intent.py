"""只标注用户原文中的文件指称，不从规划结果、历史或工具内容生成授权。"""

from dataclasses import dataclass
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
_NAME = rf"(?<![A-Za-z0-9_./=\\-])[A-Za-z0-9_.-]+\.{_EXTENSION}(?![A-Za-z0-9_-]|\.[A-Za-z0-9])"
_ID = r"(?<![A-Za-z0-9_])file[_ -]?id\s*(?:是|为|[:=：])\s*(?P<id_value>[a-zA-Z0-9_-]{1,64})(?![a-zA-Z0-9_-]|\.[a-zA-Z0-9])"
_QUOTE = r'''“[^”]*”|‘[^’]*’|"[^"\n]*"|(?<![a-zA-Z])'[^'\n]*'|`[^`\n]*`'''
_OBJECT = re.compile(rf"(?P<quote>{_QUOTE})|(?P<identifier>{_ID})|(?P<name>{_NAME})", re.I)
_READ = r"读取|阅读|核对|审阅|比较|对比|\b(?:read|inspect|compare)\b"
_DENY = r"不要|禁止|不用|无需|不需要|不得|请勿|别读|不读|不看|排除|跳过|忽略|除了|\b(?:do not|don['’]t|never|except|excluding|exclude|skip|ignore|without|not)\b"
_OUTPUT = r"生成|导出|另存|保存|写入|输出|引文|举例|示例|\b(?:export|save|generate|write|output|quote|example)\b"
_ACTION = re.compile(rf"(?P<denied>{_DENY})|(?P<read>{_READ})|(?P<other>{_OUTPUT})|(?P<reset>然后|之后|只|仅|但是|但|\b(?:then|only|but)\b)", re.I)
_BOUNDARY = re.compile(r"[，。；！？;!?\n]|\.(?=\s|$)")
GLOBAL_FILE_EXCLUSION = re.compile(
    r"(?:不要|禁止|不得|请勿|不用|别|无需|不)\s*(?:使用|用|读取|读|查看|搜索|访问|检查)?\s*(?:任何|所有)?(?:本地|工作区|项目)?(?:文件|文档)"
    r"|(?:只|仅)(?:(?:允许|使用|进行|通过|根据|依据|基于|访问|搜索|查询|从|在|用)\s*){0,2}(?:联网|网上|网页|官网)"
    r"|\b(?:do not|don't|never|no)\s+(?:(?:access|read|use|search)\s+)?(?:any\s+)?(?:(?:local|workspace)\s+)?files?\b", re.I)


def _objects(text, offset=0):
    for match in _OBJECT.finditer(text):
        raw = match[0]
        if match.lastgroup == "identifier":
            target = "file_id:" + match["id_value"]
        elif match.lastgroup == "name":
            target = "file_name:" + raw
        else:
            value = raw[1:-1].strip()
            if identifier := re.fullmatch(_ID, value, re.I):
                target = "file_id:" + identifier["id_value"]
            elif re.match(r"(?:再)?(?:读取|阅读|核对|审阅|比较|对比)\s+", value):
                yield offset + match.start(), offset + match.end(), None, value
                continue
            elif re.fullmatch(rf'''[^/\\\n“”‘’"'`]+\.{_EXTENSION}''', value, re.I):
                target = "file_name:" + value
            else:
                # 引文内即使嵌套了命令，也只记录不可用的指称。
                yield offset + match.start(), offset + match.end(), None, value
                continue
        yield offset + match.start(), offset + match.end(), target if ".." not in target else None, ""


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
        elif quote:
            for a, b, nested, _ in _objects(quote, start + 1):
                if nested:
                    references.append(FileReference(nested, a, b, "other"))
    return FileIntent(tuple(references), forbid or bool(GLOBAL_FILE_EXCLUSION.search(query[last:])))
