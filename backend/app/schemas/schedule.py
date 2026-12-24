"""新计划只有明确选择的本地资料，日历确认不授予工具权限。"""

from typing import Annotated, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import AwareDatetime, Field, model_validator

from app.schemas.personal import Goal, Id, Input, Key


class Trigger(Input):
    idempotency_key: Annotated[str, Field(min_length=1, max_length=80)]


class Draft(Input):
    idempotency_key: Key
    title: Annotated[str, Field(min_length=1, max_length=200)]
    goal: Goal
    project_id: Id | None = None
    source_conversation_id: Id | None = None
    file_ids: list[Id] = Field(default_factory=list, max_length=64)
    urls: list[str] = Field(default_factory=list, max_length=0)
    report_file_id: None = None
    delivery: Literal['conversation'] = 'conversation'
    network: Literal[False] = False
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
        return self
