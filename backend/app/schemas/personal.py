from typing import Annotated, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


Id = Annotated[str, Field(min_length=1, max_length=36)]
Key = Annotated[str, Field(min_length=1, max_length=128)]
Goal = Annotated[str, Field(min_length=1, max_length=32000)]


class Message(Input):
    file_ids: list[Id] = Field(default_factory=list, max_length=64)
    content: Goal
    project_id: Id | None = None
    thread_id: Annotated[str, Field(min_length=1, max_length=64)] | None = None
    idempotency_key: Key


class Task(Input):
    title: Annotated[str, Field(min_length=1, max_length=200)]
    goal: Goal
    project_id: Id | None = None
    schedule: Literal["manual", "once", "daily", "weekdays"] = "manual"
    at: Annotated[str, Field(pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")] | None = None
    once_at: AwareDatetime | None = None
    timezone: Key = "Asia/Shanghai"
    file_ids: list[Id] = Field(default_factory=list, max_length=64)
    urls: list[Annotated[str, Field(max_length=2048)]] = Field(default_factory=list, max_length=32)
    report_file_id: Id | None = None
    notify_feishu: bool = False
    idempotency_key: Key

    @model_validator(mode="after")
    def schedule_valid(self):
        try:
            ZoneInfo(self.timezone)
        except (ValueError, ZoneInfoNotFoundError):
            raise ValueError("无效时区") from None
        if (self.schedule in ("daily", "weekdays")) != bool(self.at):
            raise ValueError("每日或工作日任务需要指定时间")
        if (self.schedule == "once") != bool(self.once_at):
            raise ValueError("单次任务需要指定日期和时间")
        return self


class Grant(Input):
    task_id: Id
    action: Literal["report.write", "sandbox.script", "feishu.notify"]
    resource_id: Annotated[str, Field(min_length=1, max_length=512)]
    expires_at: AwareDatetime
    max_uses: Annotated[int, Field(ge=1, le=10000)]


class ToolCall(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_key: Annotated[str, Field(max_length=512)]
    call_id: Annotated[str, Field(min_length=1, max_length=200)]
    action: Key
    arguments: dict
    open_id: Key | None = None
    message_id: Key | None = None
