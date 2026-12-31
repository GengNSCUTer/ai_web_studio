from datetime import datetime, timezone

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.core.config import settings


class ConversationCreate(BaseModel):
    # 创建会话时，project_id 只是“想放进哪个工作区”；route/service 必须确认该 project 属于当前用户。
    title: str = Field(default="New Chat", max_length=255)
    model_name: str = Field(default=settings.ollama_default_model, max_length=128)
    system_prompt: str | None = None
    project_id: str | None = Field(default=None, max_length=36)

    @field_validator("title", "model_name")
    @classmethod
    def strip_required_text(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("字段不能为空")
        return normalized

    @field_validator("system_prompt", "project_id")
    @classmethod
    def strip_optional_text(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip()
        return normalized or None


class ConversationUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # 只暴露用户可编辑字段。context_summary 属于上下文治理内部状态，不允许普通 PATCH 改写。
    title: str | None = Field(default=None, max_length=255)
    system_prompt: str | None = None
    is_archived: bool | None = None
    is_pinned: bool | None = None
    project_id: str | None = Field(default=None, max_length=36)

    @field_validator("title")
    @classmethod
    def strip_optional_title(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip()
        if not normalized:
            raise ValueError("会话标题不能为空")
        return normalized

    @field_validator("system_prompt", "project_id")
    @classmethod
    def strip_optional_text(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip()
        return normalized or None


class ConversationListItem(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    schedule_id: str | None = None
    schedule_deletable: bool | None = None
    project_id: str | None = None
    title: str
    model_name: str
    is_pinned: bool
    is_archived: bool
    context_summary: str | None = None
    context_summary_boundary_message_id: str | None = None
    context_summary_updated_at: datetime | None = None
    created_at: datetime
    updated_at: datetime | None = None


class ConversationResponse(ConversationListItem):
    system_prompt: str | None = None
    user_id: str | None = None


class QuestionCursor(BaseModel):
    model_config = ConfigDict(extra="forbid")
    created_at: datetime
    message_id: str = Field(min_length=1, max_length=36)

    @field_validator("message_id")
    @classmethod
    def validate_message_id(cls, value: str) -> str:
        if "\x00" in value or not value.strip():
            raise ValueError("消息游标无效")
        return value

    @field_validator("created_at")
    @classmethod
    def cursor_utc(cls, value: datetime) -> datetime:
        # SQLite 读取时间不带时区，消息写入时已统一采用 UTC。
        try:
            return value.astimezone(timezone.utc) if value.tzinfo else value.replace(tzinfo=timezone.utc)
        except OverflowError:
            raise ValueError("消息时间无效") from None


class QuestionSearch(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    project_id: str = Field(min_length=1, max_length=36)
    keyword: str = Field(min_length=1, max_length=80)
    cursor: QuestionCursor | None = None

    @field_validator("project_id", "keyword")
    @classmethod
    def validate_search_text(cls, value: str) -> str:
        if "\x00" in value:
            raise ValueError("输入含无效字符")
        return value


class QuestionHit(QuestionCursor):
    conversation_id: str
    excerpt: str


class QuestionPage(BaseModel):
    items: list[QuestionHit]
    next_cursor: QuestionCursor | None
