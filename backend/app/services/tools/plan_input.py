"""模型计划的结构边界。业务参数仍需通过具体工具的 Schema 与权限校验。"""

from typing import Annotated, Any, Literal

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, StrictBool, StringConstraints

from app.services.tools.run_policy import MAX_CALLS_PER_PLAN


CallId = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]


class PlanBindingInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    source_call_id: CallId
    source_path: Annotated[str, StringConstraints(min_length=1, max_length=256)]
    target_argument: CallId
    required: StrictBool = True


class PlanCallInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    id: CallId | None = Field(default=None, validation_alias=AliasChoices("id", "call_id"))
    tool_key: Annotated[str, StringConstraints(min_length=1, max_length=220)]
    arguments: dict[str, Any] = Field(default_factory=dict)
    depends_on: list[CallId] = Field(default_factory=list, max_length=5)
    result_bindings: list[PlanBindingInput] = Field(default_factory=list, max_length=8)
    can_parallel: StrictBool = True
    confidence: float = Field(default=.75, ge=0, le=1, allow_inf_nan=False)
    reason: str = Field(default="", max_length=500)


class PlanInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    should_use_tools: StrictBool
    need_more_rounds: StrictBool = False
    should_continue: StrictBool = False
    calls: list[dict[str, Any]] = Field(default_factory=list, max_length=5)
    execution_mode: Literal["sync", "durable_candidate"] = "sync"
    execution_reason: str = Field(default="", max_length=500)


class AgentPlanCallInput(PlanCallInput):
    depends_on: list[CallId] = Field(default_factory=list, max_length=MAX_CALLS_PER_PLAN)


class AgentPlanInput(PlanInput):
    """仅供服务端桥接 Auto 决策，普通计划沿用旧边界。"""
    calls: list[dict[str, Any]] = Field(default_factory=list, max_length=MAX_CALLS_PER_PLAN)


class RequirementInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    kind: Literal["resource", "date_coverage", "page_coverage", "group_count", "group_evidence", "artifact", "approval"]
    anchor: str = Field(min_length=1, max_length=160)
    target: str = Field(default="", max_length=160)
    start: str = Field(default="", max_length=10)
    end: str = Field(default="", max_length=10)
    minimum: int = Field(default=1, ge=1, le=100)


AgentAction = Literal["call", "discover", "inspect", "clarify", "finish", "context"]


class EvidenceNeed(BaseModel):
    """模型尚待核对的前提。只能引用原任务及已有证据编号。"""

    model_config = ConfigDict(strict=True, extra="forbid")

    anchor: str = Field(min_length=1, max_length=120)
    missing: Literal["fact", "relation", "constraint", "conflict"]
    refs: list[Annotated[int, Field(gt=0)]] = Field(default_factory=list, max_length=6)


class ActionPreflight(BaseModel):
    """本次任务剩余步骤的前提，不能授予工具或参数权限。"""

    model_config = ConfigDict(strict=True, extra="forbid")

    missing: Literal["none", "user", "capability", "lookup"]
    targets: list[Annotated[str, StringConstraints(min_length=1, max_length=220)]] = Field(
        default_factory=list, max_length=MAX_CALLS_PER_PLAN)
    ordered: StrictBool = False
    repeat_of: Annotated[int, Field(gt=0)] | None = None


class ClarificationInput(BaseModel):
    """只标明待用户补充的已披露参数，不能携带参数值。"""

    model_config = ConfigDict(strict=True, extra="forbid")
    tool_key: str = Field(min_length=1, max_length=220)
    argument: str = Field(min_length=1, max_length=256)


class AgentDecisionInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    action: AgentAction
    preflight: ActionPreflight | None = None
    clarification: ClarificationInput | None = None
    resource: str = Field(default="", max_length=32)
    calls: list[AgentPlanCallInput] = Field(default_factory=list, max_length=MAX_CALLS_PER_PLAN)
    evidence_needs: list[EvidenceNeed] | None = Field(default=None, max_length=6)
    requirements: list[RequirementInput] = Field(default_factory=list)
    focus: str = Field(default="", max_length=300)
    refs: list[Annotated[int, Field(gt=0)]] = Field(default_factory=list)


def safe_validation_error(error):
    """只回传字段位置和错误类型，避免模型原始参数进入观察或日志。"""
    fields = []
    for item in error.errors(include_input=False, include_context=False, include_url=False)[:5]:
        location = item["loc"][:-1] + ("<extra>",) if item["type"] == "extra_forbidden" else item["loc"]
        fields.append(f"{'.'.join(str(part)[:64] for part in location)}:{item['type']}")
    return fields
