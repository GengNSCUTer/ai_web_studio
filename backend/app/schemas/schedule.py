"""计划只采用明确选择的资料和公开主题，日历确认不授予工具权限。"""

from datetime import datetime
import re
from typing import Annotated, Literal
import unicodedata
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator, model_validator


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


Id = Annotated[str, Field(min_length=1, max_length=36)]
Key = Annotated[str, Field(min_length=1, max_length=128)]
Goal = Annotated[str, Field(min_length=1, max_length=32000)]


class Trigger(Input):
    parallel_analysis: bool = Field(False, strict=True)
    idempotency_key: Annotated[str, Field(min_length=1, max_length=80)]


Criteria = Annotated[str, Field(min_length=1, max_length=1000, pattern=r'^[^\x00]+$')]
CONDITION_LINK = re.compile(r'://|www\.|(?:mailto|data|javascript|file):|(?:[\w-]+\.)+[a-z]{2,}(?![a-z0-9])', re.I)


class FollowupSpec(Input):
    calendar_review: bool = Field(False, strict=True)
    criteria: Criteria
    prior_decision: Annotated[str, Field(max_length=1000)] = ''


class FollowupFeedback(Input):
    run_id: Id
    expected_version: int = Field(ge=1, strict=True)
    action: Literal['useful', 'handled', 'snooze', 'revise', 'restrict']
    until: AwareDatetime | None = None
    criteria: Criteria | None = None
    plan_only: bool = Field(default=False, strict=True)

    @field_validator('until', mode='before')
    @classmethod
    def explicit_timezone(cls, value):
        if value is None or isinstance(value, datetime):
            return value
        if not isinstance(value, str):
            raise ValueError('暂缓时间请使用带时区的日期时间')
        return datetime.fromisoformat(value)

    @model_validator(mode='after')
    def check_action(self):
        if self.action != 'revise' and 'plan_only' in self.model_fields_set:
            raise ValueError('仅修改条件可指定仅用于本计划')
        if ((self.action == 'snooze') != (self.until is not None)
                or (self.action == 'revise') != (self.criteria is not None)):
            raise ValueError('仅暂缓需要截止时间，仅修改条件需要完整新条件')
        return self


class Correction(Input):
    run_id: Id
    version: int = Field(ge=1, strict=True)


class FollowupSuggestionRequest(Input):
    expected_version: int = Field(ge=1, strict=True)
    sources: list[Correction] = Field(min_length=2, max_length=8)

    @field_validator("sources")
    @classmethod
    def distinct_checks(cls, sources):
        if len({ref.run_id for ref in sources}) != len(sources):
            raise ValueError("请从不同的检查中各选一次纠正")
        return sources


class MethodSelection(Input):
    scope: Id
    steps: Id
    exception: Id
    user_condition: str | None = Field(None, min_length=1, max_length=160, strict=True)

    @field_validator('user_condition', mode='before')
    @classmethod
    def plain_condition(cls, value):
        from app.services.personal_threads import safe_summary
        from app.services.tools.action_guard import contains_personal, contains_secret
        if not isinstance(value, str) or not value.isprintable() or len(value) > 160:
            raise ValueError('请用一行简短文字概括共同条件')
        text = unicodedata.normalize('NFKC', value.strip())
        # 这是私有条件，不限制语言或单位。检查凭据值和链接，避免把普通技术名词当作密钥。
        if (not text or not any(c.isalnum() for c in text) or CONDITION_LINK.search(text) or contains_secret(text)
                or contains_personal(text) or safe_summary(text) != text):
            raise ValueError('共同条件仅接受简短文字，不要填写凭据、个人信息或链接')
        return value.strip()

    @model_validator(mode='after')
    def check_scope(self):
        if (self.scope == 'custom') != bool(self.user_condition):
            raise ValueError('仅自定义共同条件需要填写本人概括的内容')
        return self


class FollowupMethodRequest(Input):
    action: Literal['preview', 'save', 'enable', 'disable', 'update', 'rollback', 'revoke']
    expected_version: int = Field(ge=1, strict=True)
    sources: list[Correction] | None = Field(None, min_length=2, max_length=8)
    selection: MethodSelection | None = None
    release_id: Id | None = None
    affected_task_ids: list[Id] | None = None

    @model_validator(mode='after')
    def check_action(self):
        creating = self.action in ('preview', 'save')
        if ((self.sources is not None) != creating or (self.release_id is None) != creating
                or (self.selection is not None) != (self.action in ('save', 'update'))
                or (self.affected_task_ids is not None) != (self.action in ('update', 'rollback', 'revoke'))):
            raise ValueError('请核对来源、版本、编辑选项和受影响的计划')
        if self.sources and len({item.run_id for item in self.sources}) != len(self.sources):
            raise ValueError('请从不同的检查中各选一次纠正')
        return self


class Draft(Input):
    idempotency_key: Key
    title: Annotated[str, Field(min_length=1, max_length=200)]
    goal: Goal
    project_id: Id | None = None
    source_conversation_id: Id | None = None
    file_ids: list[Id] = Field(default_factory=list, max_length=64)
    urls: list[str] = Field(default_factory=list, max_length=8)
    report_file_id: Id | None = None
    public_query: str | None = Field(None, min_length=1, max_length=160)
    delivery: Literal['conversation', 'report', 'attachment', 'followup'] = 'conversation'
    followup_spec: FollowupSpec | None = None
    network: bool = Field(False, strict=True)
    schedule: Literal['manual', 'once', 'daily', 'weekdays', 'weekly']
    timezone: Key = 'Asia/Shanghai'
    once_at: AwareDatetime | None = None
    at: str | None = Field(None, pattern=r'^(?:[01]\d|2[0-3]):[0-5]\d$')
    weekday: int | None = Field(None, ge=0, le=6, strict=True)

    @model_validator(mode='after')
    def check_calendar(self):
        try:
            ZoneInfo(self.timezone)
        except (ValueError, ZoneInfoNotFoundError):
            raise ValueError('无效时区') from None
        if ((self.schedule == 'once') != (self.once_at is not None)
                or (self.schedule == 'weekly') != (self.weekday is not None)
                or (self.schedule in ('daily', 'weekdays', 'weekly')) != (self.at is not None)):
            raise ValueError('请按日历类型指定时间和星期')
        if len(set(self.file_ids)) != len(self.file_ids) or self.file_ids and not self.project_id:
            raise ValueError('请在当前项目中选择不重复的资料')
        from app.services.research_scope import safe_topic, safe_link, forbids_network
        if self.delivery == 'followup':
            if not self.followup_spec or not self.project_id or not (self.file_ids or self.network):
                raise ValueError('持续跟进需要工作区、提醒条件和可读资料或公开主题')
            if self.schedule == 'once' or self.report_file_id:
                raise ValueError('持续跟进不支持单次日历或写回报告')
            if self.network and forbids_network(self.followup_spec.criteria):
                raise ValueError('联网与提醒条件冲突')
        elif self.followup_spec is not None:
            raise ValueError('仅持续跟进可填写提醒条件')
        if self.network != bool(self.public_query) or self.network and (
                not self.project_id or not safe_topic(self.public_query) or forbids_network(self.goal)):
            raise ValueError('联网需要工作区和明确公开主题，不能与禁网要求冲突')
        if self.urls and (not self.network or not all(safe_link(u) for u in self.urls)):
            raise ValueError('仅限无凭据和查询参数的公开 HTTPS 链接')
        if ((self.delivery == 'report') != bool(self.report_file_id) or self.report_file_id in self.file_ids
                or self.delivery != 'conversation' and not self.project_id):
            raise ValueError('报告需要同工作区的独立原件')
        return self


class Policy(Input):
    public_research_enabled: bool = Field(strict=True)


class Grant(Input):
    action: Literal['report.replace']
    recipient: Literal['self']
    resource_id: Id
    max_uses: int = Field(ge=1, le=100, strict=True)
    expires_at: AwareDatetime
