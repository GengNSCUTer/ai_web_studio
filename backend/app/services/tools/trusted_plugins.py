"""仅从运维许可的安装包入口组装工具或生命周期插件。进程内代码必须事先审核。"""

from __future__ import annotations

import inspect
from copy import deepcopy
from dataclasses import dataclass, replace
from functools import lru_cache
from importlib import metadata

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError

from app.services.tools.adapters import AdapterHandler
from app.services.tools.evidence_projection_profile import valid_projection_name
from app.services.tools.schemas import ToolDefinition
from app.services.tools.preconditions import ToolGuard, validate_guards


@dataclass(frozen=True)
class TrustedToolPlugin:
    """一个无参数工厂返回一组同名适配器的定义和一个无状态异步处理器。"""

    name: str
    version: str
    definitions: tuple[ToolDefinition, ...]
    handler: AdapterHandler
    timeout_s: float = 5.0
    guards: tuple[ToolGuard, ...] = ()


def _validate(name: str, plugin: TrustedToolPlugin) -> None:
    if not isinstance(plugin, TrustedToolPlugin) or plugin.name != name:
        raise ValueError(f"本地插件 {name} 工厂返回类型或名称错误")
    validate_version(name, plugin.version)
    if not isinstance(plugin.definitions, tuple) or not plugin.definitions or not inspect.iscoroutinefunction(plugin.handler):
        raise ValueError(f"本地插件 {name} 必须提供工具定义元组和异步处理器")
    try:
        inspect.signature(plugin.handler).bind(definition=None, call=None, api_key=None)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"本地插件 {name} 处理器参数无效") from exc
    for tool in plugin.definitions:
        # 工作区开关按 128 字符的工具标识存储，超长定义不能安全地部署。
        if (not isinstance(tool, ToolDefinition) or tool.adapter_type != name
                or any(not isinstance(text, str) or not text.strip() for text in (
                    tool.tool_key, tool.provider, tool.category, tool.display_name, tool.description))
                or len(tool.tool_key) > 128 or type(tool.enabled_by_default) is not bool
                or any(not isinstance(items, list) or not all(isinstance(item, str) for item in items)
                       for items in (tool.when_to_use, tool.when_not_to_use))
                or tool.adapter != {"auth_type": "none"} or tool.fallback_tool_key is not None
                or not isinstance(tool.input_schema, dict) or tool.input_schema.get("type") != "object"
                or tool.input_schema.get("additionalProperties") is not False
                or not isinstance(tool.output_schema, dict)):
            raise ValueError(f"本地插件 {name} 工具定义、适配器或参数结构无效")
        try:
            Draft202012Validator.check_schema(tool.input_schema)
            Draft202012Validator.check_schema(tool.output_schema)
        except SchemaError as exc:
            raise ValueError(f"本地插件 {name} 的 JSON Schema 无效") from exc
        if any(not isinstance(schema, dict) for schema in tool.input_schema.get("properties", {}).values()):
            raise ValueError(f"本地插件 {name} 的参数定义必须为对象")

    validate_guards(plugin)


def validate_version(name: str, version: str) -> None:
    if (not isinstance(version, str) or not 1 <= len(version) <= 64 or not version.isascii()
            or not version[0].isdigit() or not version[-1].isalnum()
            or any(not char.isalnum() and char not in "._+-" for char in version)):
        raise ValueError(f"本地插件 {name} 版本无效")


def discover_plugins(allowlist, *, group, setting, builtins, reserved=()):
    names = [value.strip() for value in allowlist.split(",")]
    for name in names:
        if not valid_projection_name(name, field=True):
            raise ValueError(f"{setting} 包含无效的名称")
        if name in reserved:
            raise ValueError(f"本地插件 {name} 与保留适配器重名")
    if len(names) != len(set(names)):
        raise ValueError(f"{setting} 包含重复的名称")
    entries = {}
    for entry in metadata.entry_points(group=group):
        if entry.name in names:
            if entry.name in builtins or entry.name in entries:
                raise ValueError(f"本地插件入口重名：{entry.name}")
            entries[entry.name] = entry
    missing = set(names) - builtins.keys() - entries.keys()
    if missing:
        raise ValueError(f"本地插件未安装：{', '.join(sorted(missing))}")
    for name in names:
        try:
            factory = builtins[name] if name in builtins else entries[name].load()
        except Exception as exc:
            raise ValueError(f"本地插件 {name} 加载失败") from exc
        yield name, factory


@lru_cache(maxsize=1)
def load_plugins(allowlist: str, reserved: frozenset[str]) -> tuple[TrustedToolPlugin, ...]:
    from app.services.tools.statistics_plugin import statistics_plugin

    plugins = []
    for name, factory in discover_plugins(allowlist, group="aiws.tools", setting="AIWS_TRUSTED_TOOL_PLUGINS",
                                          builtins={"statistics": statistics_plugin}, reserved=reserved):
        try:
            plugin = factory()
        except Exception as exc:
            raise ValueError(f"本地插件 {name} 加载失败") from exc
        _validate(name, plugin)
        # 保存工厂返回时的定义快照，宿主每次注册仍将其解析为独立实例。
        plugins.append(replace(plugin, definitions=deepcopy(plugin.definitions)))
    return tuple(plugins)
