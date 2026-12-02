"""客户端只能选择服务器审核的包，不能上传审核状态或任意执行命令。"""

from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from urllib.parse import urlsplit


class ProjectPluginUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    project_id: str = Field(min_length=1, max_length=36)
    enabled: bool
    expected_release_id: str = Field(min_length=1, max_length=36)


class PluginInstallConfirm(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: str = Field(pattern="^[a-f0-9]{64}$")


class SubmissionCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=128)
    kind: Literal["skill", "mcp", "script"]
    source_url: str = Field(max_length=2048)

    @field_validator("source_url")
    @classmethod
    def source_is_reference_only(cls, value):
        parsed = urlsplit(value)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
            raise ValueError("来源必须是不含凭据的 HTTPS 地址，仅登记，不自动请求。")
        return value


class SandboxConfirm(BaseModel):
    model_config = ConfigDict(extra="forbid")
    approved: Literal[True]


class SandboxCodePreviewCreate(BaseModel):
    """通用Python按本次代码授权，不接受shell、路径或客户端资源配置。"""
    model_config = ConfigDict(extra='forbid')
    project_id: str = Field(min_length=1, max_length=36)
    code: str | None = Field(default=None, min_length=1, max_length=65536)
    skill_key: str | None = Field(default=None, min_length=1, max_length=128)
    script_path: str | None = Field(default=None, min_length=1, max_length=64)
    file_ids: list[str] = Field(default_factory=list, max_length=12)

    @model_validator(mode="after")
    def one_source(self):
        if (self.code is not None) == bool(self.skill_key and self.script_path) or bool(self.skill_key) != bool(self.script_path):
            raise ValueError("只能提供 Python 正文或一个已审核的 Skill 脚本引用。")
        return self


class PluginManifestCreate(BaseModel):
    """上传可版本化的声明式能力，连接凭据仍在现有工具设置维护。"""

    model_config = ConfigDict(strict=True, extra="forbid", str_strip_whitespace=True)
    slug: str = Field(pattern="^[a-z][a-z0-9-]{1,39}$")
    version: str = Field(pattern="^[a-zA-Z0-9][a-zA-Z0-9.+-]{0,31}$")
    name: str = Field(min_length=1, max_length=128)
    description: str = Field(min_length=1, max_length=1000)
    visibility: Literal["private", "public"]
    kind: Literal["skill", "mcp"]
    instructions: str = Field(default="", max_length=2000)
    output_contract: str = Field(min_length=1, max_length=1200)
    tool_keys: list[str] = Field(default_factory=list, max_length=6)


class PluginReviewUpdate(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", str_strip_whitespace=True)
    decision: Literal["approve", "reject", "revoke"]
    reason: str = Field(min_length=1, max_length=500)
