from __future__ import annotations

import json
from typing import Any

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError

from app.services.tools.schemas import ToolDefinition


class ToolSchemaValidationError(ValueError):
    """字段名仅从可信定义中取，供规划纠错筛选；异常正文不进入纠错提示。"""

    def __init__(self, message: str, *, category: str = "invalid", fields=()):
        super().__init__(message)
        self.category = category
        self.fields = tuple(fields)


class ToolSchemaValidator:
    """Normalize common model output forms, then enforce full Draft 2020-12 JSON Schema."""

    def validate(
        self,
        *,
        definition: ToolDefinition,
        arguments: dict[str, Any],
        deferred_required_fields: set[str] | None = None,
    ) -> dict[str, Any]:
        schema = definition.input_schema or {}
        if schema.get("type") and schema.get("type") != "object":
            raise ToolSchemaValidationError(f"{definition.tool_key} input_schema 必须是 object。")

        if not isinstance(arguments, dict):
            raise ToolSchemaValidationError(f"{definition.tool_key} 工具参数必须是 object。")

        # JSON Schema 对 number 不保证排除 NaN/Infinity，嵌套值也必须是合法 JSON。
        try:
            json.dumps(arguments, allow_nan=False)
        except (ValueError, TypeError, RecursionError) as exc:
            raise ToolSchemaValidationError(f"{definition.tool_key} 参数必须是有效 JSON。", category="type") from exc

        properties = schema.get("properties") or {}
        deferred = deferred_required_fields or set()
        required = [field for field in (schema.get("required") or []) if field not in deferred]
        normalized = dict(arguments or {})

        if schema.get("additionalProperties") is False:
            unexpected = sorted(set(normalized) - set(properties))
            if unexpected:
                raise ToolSchemaValidationError(
                    f"{definition.tool_key} 包含 schema 未声明的参数：{', '.join(unexpected)}", category="unexpected"
                )

        for field in required:
            if field not in normalized:
                raise ToolSchemaValidationError(f"{definition.tool_key} 缺少必填参数：{field}",
                                                category="missing", fields=(field,))

        for field, value in list(normalized.items()):
            field_schema = properties.get(field)
            if not isinstance(field_schema, dict):
                continue
            if value is None and field not in required and field_schema.get("type") == "string":
                # 模型常把未提供的可选过滤条件写null，不能变成字面"None"过滤掉真实文件。
                normalized.pop(field)
                continue
            normalized[field] = self._validate_value(definition, field, value, field_schema)
        try:
            validation_schema = {**schema, "required": required} if deferred else schema
            Draft202012Validator.check_schema(validation_schema)
            errors = sorted(
                Draft202012Validator(validation_schema).iter_errors(normalized),
                key=lambda item: list(item.path),
            )
        except SchemaError as exc:
            raise ToolSchemaValidationError(f"{definition.tool_key} input_schema 不合法。") from exc
        if errors:
            first = errors[0]
            if first.validator == "oneOf" and not first.path:
                alternatives = [item.get("required", []) if isinstance(item, dict) else []
                                for item in first.validator_value]
                if alternatives and all(len(fields) == 1 for fields in alternatives):
                    options = " 或 ".join(fields[0] for fields in alternatives)
                    if not any(fields[0] in normalized for fields in alternatives):
                        raise ToolSchemaValidationError(f"{definition.tool_key} 缺少必填参数：{options}",
                                                        category="missing", fields=[a[0] for a in alternatives])
                    raise ToolSchemaValidationError(f"{definition.tool_key} 只能提供以下参数之一：{options}")
            path = ".".join(str(part) for part in first.path)
            location = f".{path}" if path else ""
            raise ToolSchemaValidationError(
                f"{definition.tool_key}{location} 不符合 JSON Schema：{first.validator}",
                category=first.validator, fields=[first.path[0]] if first.path and first.path[0] in properties else ()
            )
        return normalized

    @staticmethod
    def _validate_value(definition: ToolDefinition, field: str, value: Any, schema: dict[str, Any]) -> Any:
        """只做无损协议适配，其余值交给 JSON Schema 校验。"""
        expected = schema.get("type")
        if (expected == "string" and isinstance(value, str) and not schema.get("x-preserve-whitespace")
                and definition.adapter_type == "workspace_file" and definition.source_type == "local_workspace"
                and field in {"file_id", "expected_revision_id"}):
            return value.strip()
        if expected == "integer":
            if type(value) is float and value.is_integer():
                return int(value)
            if isinstance(value, str) and value.removeprefix("-").isascii() and value.removeprefix("-").isdecimal():
                try:
                    return int(value)
                except ValueError:
                    # 超出解释器的整数位数限制，保留字符串由类型校验拒绝。
                    pass
        # 只有高德距离适配器将多个起点编码为竖线分隔的字符串。
        if (expected == "string" and field == "origins" and definition.provider == "amap"
                and definition.adapter.get("mcp_tool_name") == "maps_distance"
                and isinstance(value, list) and value
                and all(isinstance(x, str) and x.strip() and "|" not in x for x in value)):
            return "|".join(value)
        return value
