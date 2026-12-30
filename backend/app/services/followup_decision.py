"""模型只提交候选判断；证据核验、展示与状态更新留给服务端。"""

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
        '只返回一个 JSON 对象，顶层只有 action、reason、events，不加解释。'
        'action 只选 quiet、prepare、notify。reason 用 400 字以内说明判断。'
        'quiet 的 events 为空数组，其他动作给 1 至 8 个事件。'
        '每项填写 subject、fact、condition、impact、next_step、evidence，next_step 只写在事件内。'
        '仅有明确发布版本时按所引正文原文填 version，不另造简称。不把日期、编号、修订说明当版本。'
        '每项须有 1 至 8 条证据，只用本轮提供的 label 和正文中连续且逐字相符的短引文（最多 240 字）。'
        '历史、用户反馈和目标只用于比较，不能作新证据。'
        '格式示例：{"action":"notify","reason":"建议查看的原因","events":['
        '{"subject":"对象","fact":"本次变化","condition":"适用范围",'
        '"impact":"与旧判断相比的影响","next_step":"建议","evidence":[{"label":"T1","quote":"原文短句"}]}]}'
    )


def repair_instruction(issue: str) -> str:
    """只给固定的纠正提示，不带回上次答复或异常内容。"""
    return {
        "format": "按原始资料重新判断。严格遵守 JSON 结构，next_step 仅在事件内，非 quiet 必须提供完整事件。",
        "evidence": "按原始资料重新判断。逐项核对本轮标签和连续逐字引文，缺少证据的事件不能提交。",
        "version": "按原始资料重新判断。version 只能照录所引正文的完整发布版本。没有明确版本时省略该字段。",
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
            if not any(pattern.search(unicodedata.normalize("NFKC", documents[ref.label]).casefold())
                       for ref in event.evidence):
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
