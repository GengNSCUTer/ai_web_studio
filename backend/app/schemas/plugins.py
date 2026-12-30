"""客户端只能选择服务器审核的包，不能上传审核状态或任意执行命令。"""

from typing import Annotated, Literal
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
    script_path: str | None = Field(default=None, min_length=1, max_length=240)
    script_arguments: list[str] = Field(default_factory=list, max_length=32)
    file_ids: list[str] = Field(default_factory=list, max_length=12)
    session_id: str | None = Field(default=None, max_length=36)
    task_session: bool = False
    runtime: Literal["office", "data", "coding", "browser"] | None = None
    kernel_mode: Literal["execute", "restart"] | None = None

    @model_validator(mode="after")
    def one_source(self):
        if (self.code is not None) == bool(self.skill_key and self.script_path) or bool(self.skill_key) != bool(self.script_path):
            raise ValueError("只能提供 Python 正文或一个已审核的 Skill 脚本引用。")
        if self.session_id and (self.task_session or self.runtime):
            raise ValueError("继续任务时沿用已确认的文件范围和运行环境。")
        if self.kernel_mode and (not self.session_id or self.skill_key):
            raise ValueError("Python Kernel 只在已授权的任务会话中执行用户代码。")
        if (self.script_arguments and not self.script_path) or any(
            len(arg) > 2048 or "\x00" in arg for arg in self.script_arguments
        ):
            raise ValueError("只有已审核的 Skill 脚本接受有限长度的参数数组。")
        return self


    def execution_request(self):
        data = self.model_dump(exclude_unset=True, exclude={"code", "skill_key", "script_path", "script_arguments", "kernel_mode"})
        if self.skill_key:
            execution = SandboxScriptExecution(kind="script", skill_key=self.skill_key,
                script_path=self.script_path, script_arguments=self.script_arguments)
        else:
            execution = SandboxCodeExecution(kind="code", code=self.code, kernel_mode=self.kernel_mode)
        return SandboxExecutionRequest(execution=execution, **data)


class SandboxSessionOperation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: str = Field(min_length=1, max_length=36)
    operation: Literal["write", "patch", "delete"]
    path: str = Field(min_length=1, max_length=240)
    content: str = Field(default="", max_length=262144)
    old_text: str | None = Field(default=None, min_length=1, max_length=262144)

    @model_validator(mode="after")
    def check_arguments(self):
        if bool(self.old_text) != (self.operation == "patch") or self.operation == "delete" and self.content:
            raise ValueError("局部修改须提供唯一旧文本，删除操作只接受路径。")
        if "\x00" in self.content or self.old_text and "\x00" in self.old_text:
            raise ValueError("文本文件不支持空字符。")
        return self


class SandboxWorkspaceConfirm(SandboxConfirm):
    version: int = Field(ge=0)


class SandboxBrowserAction(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["fill", "click"]
    selector: str = Field(min_length=1, max_length=300)
    value: str = Field(default="", max_length=4000)


class SandboxBrowserPlan(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: str | None = Field(default=None, min_length=1, max_length=36)
    url: str = Field(min_length=1, max_length=4000)
    actions: list[SandboxBrowserAction] = Field(default_factory=list, max_length=8)
    screenshot: bool = False
    download: str | None = Field(default=None, max_length=160)
    submit_url: str | None = Field(default=None, max_length=4000)
    submit_fields: dict[str, str] = Field(default_factory=dict, max_length=16)

    @model_validator(mode="after")
    def check_submission(self):
        from app.services.tools.action_guard import contains_secret

        if (self.submit_fields and not self.submit_url or self.submit_url and not self.actions
                or self.download and (self.screenshot or self.actions or self.submit_url)
                or contains_secret(self.url) or (self.submit_url and contains_secret(self.submit_url))
                or any(len(key) > 120 or len(value) > 4000 or contains_secret(f"{key}={value}") for key, value in self.submit_fields.items())
                or any(contains_secret(action.value) for action in self.actions)):
            raise ValueError("下载、页面交互和表单提交请求的参数不匹配，或含有凭据。")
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


class GithubSkillImport(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    repository: str = Field(max_length=300)
    directory: str = Field(default="", max_length=240)
    ref: str = Field(default="", max_length=120)
    version: str = Field(pattern="^[a-zA-Z0-9][a-zA-Z0-9.+-]{0,31}$")
    visibility: Literal["private", "public"]


class SandboxCodeExecution(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["code"]
    code: str = Field(min_length=1, max_length=65536)
    kernel_mode: Literal["execute", "restart"] | None = None


class SandboxScriptExecution(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["script"]
    skill_key: str = Field(min_length=1, max_length=128)
    script_path: str = Field(min_length=1, max_length=240)
    script_arguments: list[str] = Field(default_factory=list, max_length=32)

    @field_validator("script_arguments")
    @classmethod
    def check_arguments(cls, arguments):
        from app.services.tools.action_guard import contains_secret

        if any(len(arg) > 2048 or "\x00" in arg or contains_secret(arg) for arg in arguments):
            raise ValueError("脚本参数长度不符合要求或包含凭据。")
        return arguments


class SandboxCommandExecution(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["command"]
    program: Literal["python", "node", "go", "git"]
    arguments: list[str] = Field(max_length=32)


class SandboxBrowserExecution(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["browser"]
    plan: SandboxBrowserPlan


class SandboxMcpExecution(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["mcp"]
    tool: str = Field(min_length=1, max_length=80)
    arguments: dict


class SandboxExecutionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    project_id: str = Field(min_length=1, max_length=36)
    execution: Annotated[SandboxCodeExecution | SandboxScriptExecution | SandboxCommandExecution |
                         SandboxBrowserExecution | SandboxMcpExecution, Field(discriminator="kind")]
    file_ids: list[str] = Field(default_factory=list, max_length=12)
    session_id: str | None = Field(default=None, min_length=1, max_length=36)
    task_session: bool = False
    runtime: Literal["office", "data", "coding", "browser"] | None = None

    @model_validator(mode="after")
    def validate_scope(self):
        if self.session_id and (self.task_session or self.runtime):
            raise ValueError("继续任务时沿用已确认的文件范围和运行环境。")
        if isinstance(self.execution, SandboxCodeExecution) and self.execution.kernel_mode and not (
            self.session_id or self.task_session
        ):
            raise ValueError("Python Kernel 需要任务会话。")
        if isinstance(self.execution, SandboxBrowserExecution) and (
            self.execution.plan.session_id != self.session_id or not (self.session_id or self.task_session)
        ):
            raise ValueError("浏览器执行需要任务会话。")
        if isinstance(self.execution, SandboxMcpExecution) and not self.session_id:
            raise ValueError("stdio MCP 需要当前已授权的 Coding 会话。")
        return self
