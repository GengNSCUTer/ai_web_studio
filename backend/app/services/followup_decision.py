"""模型只提交候选判断；证据核验、展示与状态更新留给服务端。"""

from bisect import bisect_right
import json
import re
import unicodedata
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from app.services.personal_threads import safe_summary


class _UnsafeCandidate(ValueError):
    """此类输出不能请求模型修复。"""


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    @field_validator("*", mode="before")
    @classmethod
    def readable(cls, value):
        if isinstance(value, str):
            if "\x00" in value or safe_summary(value) != value:
                raise _UnsafeCandidate("字段含敏感内容")
            if not value.strip():
                raise ValueError("字段为空")
        return value


class Evidence(_Strict):
    label: str = Field(pattern=r"^[A-Z][1-9][0-9]*$", max_length=16)
    quote: str = Field(min_length=1, max_length=240)


class FollowupEvent(_Strict):
    subject: str = Field(max_length=120)
    version: str | None = Field(None, max_length=80)
    fact: str = Field(max_length=300)
    condition: str = Field(max_length=200)
    impact: str = Field(max_length=300)
    next_step: str = Field(max_length=300)
    evidence: Annotated[list[Evidence], Field(min_length=1, max_length=8)]


class FollowupDecision(_Strict):
    action: Literal["quiet", "prepare", "notify"]
    reason: str = Field(max_length=400)
    events: list[FollowupEvent] = Field(default_factory=list, max_length=8)

    @model_validator(mode="after")
    def check_events(self):
        if (self.action == "quiet") != (len(self.events) == 0):
            raise ValueError("仅无需提醒时事件必须为空")
        return self


def instructions() -> str:
    return (
        '只返回一个 JSON 对象。先写 reason，向用户简述决定性条件和本轮事实（最多 400 字），再写 action 和 events。'
        'action 只选 quiet、prepare、notify。quiet 示例：{"reason":"资料没有说明必要条件是否满足","action":"quiet","events":[]}。'
        '其余动作给 1 至 8 个完整事件。subject 沿用稳定名称，明确有发布版本才另填 version，照录完整原文，不填日期或编号。多版本资料须逐项引用对应版本和事实所在的原句。'
        'next_step 只写在事件内。每项给 1 至 8 条本轮 label 和连续逐字引文（最多 240 字）。'
        '示例：{"reason":"新事实符合提醒条件","action":"notify","events":['
        '{"subject":"对象","fact":"变化","condition":"适用范围","impact":"对原判断的影响",'
        '"next_step":"建议","evidence":[{"label":"T1","quote":"原文短句"}]}]}'
    )


def repair_instruction(issue: str) -> str:
    """只给固定的纠正提示，不带回上次答复或异常内容。"""
    return {
        "format": "按原始资料重新判断。严格遵守 JSON 结构，next_step 仅在事件内，非 quiet 必须提供完整事件。",
        "evidence": "按原始资料重新判断。逐项核对本轮标签和连续逐字引文，缺少证据的事件不能提交。",
        "version": "按原始资料重新判断。version 只能照录各引文对应的完整发布版本，核对版本与事实在同一处。归属不明时省略该字段。",
    }[issue]


def _unique_fields(pairs):
    record = dict(pairs)
    if len(record) != len(pairs):
        raise _UnsafeCandidate("候选判断字段重复")
    return record


def version_key(value: str) -> str:
    """只合并空白。整数前的 v 不可省，避免把其他编号误认成版本。"""
    value = " ".join(unicodedata.normalize("NFKC", value).casefold().split())
    return re.sub(r"^v(?=\d+\.\d)", "", value)


def _version_pattern(value: str) -> re.Pattern:
    # 保留完整边界，不接受更长的版本号、补丁号或预发布后缀。
    version = version_key(value)
    prefix = "v?" if re.match(r"\d+\.\d", version) else ""
    body = r"\s+".join(map(re.escape, version.split()))
    return re.compile(r"(?<![a-z0-9_.])" + prefix + body + r"(?![a-z0-9_]|[.+-][a-z0-9])")


def _release_label(clause: str, subject: str) -> bool:
    """只把显式 v 标记或紧随对象名的点分编号当作冲突线索，保留普通计量小数。"""
    for i, c in enumerate(clause[:-1]):
        if c == "v" and clause[i + 1].isdigit():
            if not i or not clause[i - 1].isascii() or not clause[i - 1].isalnum():
                return True
    if not clause.startswith(subject):
        return False
    major, _, rest = clause[len(subject):].lstrip().partition(".")
    return major.isdecimal() and rest[:1].isdecimal()


def _supports_version(text: str, quote: str, pattern: re.Pattern, subject: str) -> bool | None:
    """按逐字引文定位。无版本的独立佐证不背书版本，明确冲突不能用其他引用抵消。"""
    if not any(c.isalnum() for c in quote):
        return False
    boundaries = [0]
    for i, c in enumerate(text):
        if c in "。！？；，!?;,\r\n" or (c == "." and not text[i + 1:i + 2].isdigit()):
            boundaries.append(i + 1)
    boundaries.append(len(text))
    subject = unicodedata.normalize("NFKC", subject).casefold()
    matched = None
    start = text.find(quote)
    while start >= 0:
        first = bisect_right(boundaries, start + len(quote) - len(quote.lstrip())) - 1
        last = bisect_right(boundaries, start + len(quote.rstrip()) - 1)
        # 在完整分句上校验，不能从引文边界截断预发布后缀。跨行引文保留中间原文。
        clause = unicodedata.normalize("NFKC", text[boundaries[first]:boundaries[last]]).strip().casefold()
        if _release_label(pattern.sub(" ", clause), subject):
            return False
        if pattern.search(clause):
            matched = True
        elif first and text[boundaries[first] - 1] not in "\r\n":
            # 单一发布说明中的后一句可承接前一句的版本。
            previous = unicodedata.normalize("NFKC", text[boundaries[first - 1]:boundaries[first]]).strip().casefold()
            if pattern.match(previous) and _release_label(clause, ""):
                # 两个分句均以编号起首，后一句不能承接前一句的发布编号。
                return False
            if _release_label(pattern.sub(" ", previous), subject):
                return False
            if pattern.search(previous):
                matched = True
        start = text.find(quote, boundaries[last])
    return matched


def _checked(data: dict, sources: list[dict]) -> tuple[dict, str | None]:
    documents = {}
    for item in sources:
        if not isinstance(item, dict):
            raise ValueError("来源格式错误")
        label, text = item.get("label"), item.get("text")
        if (not isinstance(label, str) or not re.fullmatch(r"[A-Z][1-9][0-9]*", label)
                or label in documents or not isinstance(text, str) or not text.strip()):
            raise ValueError("来源标签或正文不可用")
        documents[label] = text
    if not documents:
        raise ValueError("没有本轮资料")
    decision = FollowupDecision.model_validate(data)
    events, issue = [], None
    for event in decision.events:
        if any(ref.quote not in documents.get(ref.label, "") for ref in event.evidence):
            issue = "evidence"
            continue
        if event.version:
            pattern = _version_pattern(event.version)
            support = {_supports_version(documents[ref.label], ref.quote, pattern, event.subject)
                       for ref in event.evidence}
            if True not in support or False in support:
                issue = issue or "version"
                continue
        events.append(event.model_dump(exclude_none=True))
    if issue and not events:
        return _incomplete(), issue
    # 不展示含有未核验条目的总理由，也不连带降级其他有据的新事实。
    reason = "仅保留已核对原文的变化。" if issue else decision.reason
    return dict(outcome=decision.action, reason=reason, events=events), None


def _incomplete() -> dict:
    return dict(outcome="incomplete", reason="未能核验本轮判断或原文引用，请重试。", events=[])


def validated(data: dict, sources: list[dict]) -> dict:
    """结算时用当前获准的正文重新核验，不信任模型调用阶段的判断。"""
    return _checked(data, sources)[0]


def evaluate_candidate(raw: str, sources: list[dict]) -> tuple[dict, str | None]:
    """只接收一个完整对象。返回短码时，调用方可在正常结束后再判断一次。"""
    if not isinstance(raw, str):
        return _incomplete(), None
    text = raw.strip()
    fence = re.fullmatch(r"```(?:json)?[ \t]*\r?\n(.*?)\r?\n```", text, re.I | re.S)
    if fence:
        text = fence[1]
    try:
        data = json.loads(text, object_pairs_hook=_unique_fields)
        if not isinstance(data, dict):
            return _incomplete(), None
        return _checked(data, sources)
    except ValidationError as exc:
        errors = exc.errors(include_input=False)
        for error in errors:
            if (isinstance(error.get("ctx", {}).get("error"), _UnsafeCandidate)
                    or (error["loc"] == ("action",) and error["type"] == "literal_error")):
                return _incomplete(), None
            if error["type"] == "extra_forbidden":
                # 仅错放在顶层的已知事件文本字段可请求重判，不采纳额外字段。
                loc = error["loc"]
                value = data.get(loc[0])
                if (len(loc) != 1 or loc[0] not in FollowupEvent.model_fields
                        or not isinstance(value, str) or "\x00" in value or safe_summary(value) != value):
                    return _incomplete(), None
        issue = "evidence" if any("evidence" in error["loc"] for error in errors) else "format"
        return _incomplete(), issue
    except json.JSONDecodeError as exc:
        if exc.msg == "Extra data" or safe_summary(text) != text:
            return _incomplete(), None
        return _incomplete(), "format"
    except (TypeError, ValueError, RecursionError):
        return _incomplete(), None


def decide(raw: str, sources: list[dict]) -> dict:
    return evaluate_candidate(raw, sources)[0]
