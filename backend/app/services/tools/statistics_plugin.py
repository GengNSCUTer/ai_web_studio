"""对调用者提供的有限数列做本地描述统计，不读取文件或外部数据。"""

from statistics import mean, median

from app.services.tools.evidence_projection_profile import EVIDENCE_PROJECTION_PROFILE_VERSION
from app.services.tools.schemas import ExternalSource, ToolDefinition, ToolExecutionFeedbackError
from app.services.tools.trusted_plugins import TrustedToolPlugin

_LIMIT = 1024
_BOUND = 10**12


async def _describe(*, definition, call, api_key):
    values = call.arguments["values"]
    # JSON Schema 的数值范围比较不能排除 NaN。
    if not 1 <= len(values) <= _LIMIT or any(
        type(value) not in (int, float) or not -_BOUND <= value <= _BOUND for value in values
    ):
        raise ToolExecutionFeedbackError("请提供范围内的有限数列。")
    facts = {"count": len(values), "min": min(values), "max": max(values),
             "mean": mean(values), "median": median(values)}
    text = ("根据输入数列计算：共 {count} 项，最小值 {min}，最大值 {max}，"
            "平均数 {mean}，中位数 {median}。").format(**facts)
    return [ExternalSource("calculation", definition.provider, definition.display_name, text, metadata=facts)], {}


def statistics_plugin() -> TrustedToolPlugin:
    tool = ToolDefinition(
        "statistics.describe", "statistics", "calculation", "描述统计",
        "根据给定数列计算数量、最小值、最大值、平均数和中位数。Descriptive statistics: count, min, max, mean, median.",
        adapter_type="statistics", adapter={"auth_type": "none"},
        evidence_projection={
            "version": EVIDENCE_PROJECTION_PROFILE_VERSION, "mode": "facts_only",
            "allowed_source_types": ["calculation"],
            "fact_paths": {field: f"/metadata/{field}" for field in ("count", "min", "max", "mean", "median")},
        },
        input_schema={
            "type": "object", "required": ["values"], "additionalProperties": False,
            "properties": {"values": {"type": "array", "minItems": 1, "maxItems": _LIMIT,
                                      "items": {"type": "number", "minimum": -_BOUND, "maximum": _BOUND}}},
        },
    )
    return TrustedToolPlugin("statistics", "1.0.1", (tool,), _describe)
