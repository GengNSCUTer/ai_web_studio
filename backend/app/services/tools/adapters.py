from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterable
from contextlib import suppress
from dataclasses import dataclass
from math import isfinite
from time import monotonic
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

import httpx

from app.services.plugin_service import PluginError
from app.services.sandbox_policy import SandboxPolicyError
from pydantic import ValidationError

from app.services.tools.mcp_client import McpHttpClient, McpResponseError
from app.services.tools.mcp_security import McpEndpointPolicyError, enforce_mcp_endpoint_target_policy, validate_mcp_endpoint_url
from app.services.tools.public_research import validate_public_lookup_arguments
from app.services.tools.providers.calculation import compute
from app.services.tools.providers.amap import AmapResponseError, AmapToolProvider
from app.services.tools.providers.agent_artifacts import AgentArtifactToolProvider
from app.services.tools.providers.feishu_docs import read_feishu_docx
from app.services.tools.providers.workspace_files import WorkspaceFileToolProvider
from app.services.tools.result_mappers import extract_mcp_payload, map_mcp_result
from app.services.tools.schemas import ExternalSource, HostAccess, PlannedToolCall, ToolCallResult, ToolDefinition, ToolExecutionFeedbackError, ToolTraceEvent, redact_sensitive_arguments


if TYPE_CHECKING:
    from app.services.tools.catalog import ToolCatalog


@dataclass(frozen=True)
class AdapterEvent:
    """只读观察事件。只暴露注册的工具标识和本地计时。"""

    tool_key: str
    status: str
    elapsed_ms: int


AdapterHandler = Callable[..., Awaitable[tuple[list[ExternalSource], dict[str, Any]]]]


@dataclass(frozen=True)
class _Registration:
    catalog: ToolCatalog
    definitions: dict[str, ToolDefinition]
    handler: AdapterHandler
    access: HostAccess
    observer: Callable[[AdapterEvent], None] | None
    timeout_s: float | None

    def notify(self, tool_key: str, status: str, started: float):
        if self.observer:
            # 观察器的返回值和异常不能改写工具结果。
            with suppress(Exception):
                self.observer(AdapterEvent(tool_key, status, int((monotonic() - started) * 1000)))

    async def invoke(self, *, definition, call, api_key):
        if self.definitions.get(call.tool_key) is not definition or definition.host_access is not self.access:
            raise RuntimeError("未注册的工具定义")
        started = monotonic()
        self.notify(definition.tool_key, "started", started)
        status = "error"
        try:
            async with asyncio.timeout(self.timeout_s) as deadline:
                sources, metadata = await self.handler(
                    definition=definition, call=call, api_key=None if self.access is HostAccess.LOCAL_READ else api_key,
                )
            if not isinstance(sources, list) or not isinstance(metadata, dict):
                raise TypeError("扩展适配器只能返回来源列表和元数据")
            status = "success"
            return sources, metadata
        except TimeoutError:
            if not deadline.expired():
                raise
            status = "timeout"
            raise ToolExecutionFeedbackError("只读工具超时，可尝试其他已获授权的工具。") from None
        except asyncio.CancelledError:
            status = "cancelled"
            raise
        finally:
            self.notify(definition.tool_key, status, started)


class ToolAdapterRunner:
    def __init__(
        self,
        *,
        workspace_file_provider: WorkspaceFileToolProvider | None = None,
        agent_artifact_provider: AgentArtifactToolProvider | None = None,
        sandbox_provider=None,
        skill_resource_provider=None,
    ) -> None:
        self.workspace_file_provider = workspace_file_provider
        self.agent_artifact_provider = agent_artifact_provider
        self.sandbox_provider = sandbox_provider
        self.skill_resource_provider = skill_resource_provider
        self._handlers = {
            "public_document": self._run_document,
            "sandbox": self._run_sandbox,
            "feishu_docx": self._run_feishu,
            "skill_resource": self._run_skill,
            "mcp_http": self._run_mcp,
            "workspace_file": self._run_workspace,
            "local_calculation": compute,
            "agent_artifact": self._run_artifact,
        }
        self._extensions: dict[str, _Registration] = {}

    def register(self, catalog: ToolCatalog, definition: ToolDefinition, handler: AdapterHandler, *, access: HostAccess | None = None,
                 observer: Callable[[AdapterEvent], None] | None = None, timeout_s: float | None = None):
        """仅供受信宿主组装实例，不接受请求或模型提供的入口。"""
        self.register_many(catalog, [definition], handler, access=access, observer=observer, timeout_s=timeout_s)

    def register_many(self, catalog: ToolCatalog, definitions: Iterable[ToolDefinition], handler: AdapterHandler, *, access: HostAccess | None = None,
                      observer: Callable[[AdapterEvent], None] | None = None, timeout_s: float | None = None):
        """一组共用处理器的工具同时安装，校验全部通过后才写入目录。"""
        tools = list(definitions)
        names = {tool.adapter_type for tool in tools}
        if len(names) != 1:
            raise ValueError("一组工具需要唯一的适配器类型")
        name = names.pop()
        if not name.strip() or name in self._handlers or not callable(handler):
            raise ValueError("适配器类型重复或处理器无效")
        if not isinstance(access, HostAccess):
            raise ValueError("宿主必须明确声明已审核的访问类型")
        if any(tool.read_only is not True or tool.risk_level != "low" or tool.external_network_side_effect
               or tool.independent_approval or tool.sandbox_workspace_action or tool.managed_authorization
               or tool.requires_sandbox_worker or tool.sandbox_session or tool.source_type != "local_manifest"
               for tool in tools):
            raise ValueError("扩展处理器仅支持低风险只读工具")
        if access is HostAccess.LOCAL_READ and any(tool.credential_required or tool.credential_optional for tool in tools):
            raise ValueError("本地只读扩展不能使用凭据")
        if timeout_s is not None and (type(timeout_s) not in (int, float) or not isfinite(timeout_s) or timeout_s <= 0):
            raise ValueError("仅低风险只读工具可设置正数超时")
        installed = catalog._add_extensions(tools, access)
        registration = _Registration(catalog, installed, handler, access, observer, timeout_s)
        self._extensions[name] = registration
        self._handlers[name] = registration.invoke

    @classmethod
    def install_plugins(cls, catalog: ToolCatalog, allowlist: str) -> dict[str, AdapterHandler]:
        """安装到当前目录，保留绑定了定义身份校验、超时和凭据规则的调用入口。"""
        from app.services.tools.trusted_plugins import load_plugins

        runner = cls()
        handlers = {}
        for plugin in load_plugins(allowlist, frozenset(runner._handlers)):
            try:
                runner.register_many(catalog, plugin.definitions, plugin.handler,
                                     access=HostAccess.LOCAL_READ, timeout_s=plugin.timeout_s)
            except ValueError as exc:
                raise ValueError(f"本地插件 {plugin.name} 注册失败：{exc}") from exc
            registration = runner._extensions[plugin.name]
            for definition in registration.definitions.values():
                definition.plugin_identity = (plugin.name, plugin.version)
            for guard in plugin.guards:
                tool = registration.definitions[guard.tool_key]
                tool.precondition = guard.declaration(plugin.timeout_s)
                catalog._plugin_guards[guard.tool_key] = (guard, plugin.timeout_s, tool.plugin_identity)
            handlers[plugin.name] = registration.invoke
        return handlers

    def bind_plugins(self, catalog: ToolCatalog) -> None:
        """按目录绑定部署插件。子任务会重建目录，只额外复制手工注册项。"""
        for name, invoke in catalog._plugin_handlers.items():
            if name in self._handlers and self._handlers[name] is not invoke:
                raise ValueError(f"本地插件适配器重复：{name}")
        self._handlers.update(catalog._plugin_handlers)

    def unregister(self, adapter_type: str):
        registration = self._extensions.pop(adapter_type)
        registration.catalog._remove_extensions(registration.definitions)
        del self._handlers[adapter_type]

    def copy_extensions_to(self, runner: ToolAdapterRunner, catalog: ToolCatalog, *, source: ToolCatalog):
        """子任务仅复制受信注册项，内置 Provider 使用子任务自己的事务。"""
        for item in self._extensions.values():
            if item.catalog is source:
                runner.register_many(catalog, item.definitions.values(), item.handler, access=item.access,
                                     observer=item.observer, timeout_s=item.timeout_s)

    async def run(
        self,
        *,
        definition: ToolDefinition,
        call: PlannedToolCall,
        api_key: str | None,
    ) -> tuple[list[ExternalSource], dict[str, Any]] | tuple[ToolCallResult, list[ToolTraceEvent]]:
        handler = self._handlers.get(definition.adapter_type)
        if handler is None:
            raise RuntimeError(f"未知工具 adapter 类型：{definition.adapter_type}")
        return await handler(definition=definition, call=call, api_key=api_key)

    async def _run_document(self, *, definition, call, api_key):
        if definition.tool_key != "web.public.document":
            raise RuntimeError("未知的公开文档工具")
        from app.services.tools.public_document import read_document
        return await read_document(call.arguments["url"])

    async def _run_sandbox(self, *, definition, call, api_key):
        if not self.sandbox_provider:
            raise ToolExecutionFeedbackError("沙箱上下文缺失。")
        try:
            return self.sandbox_provider.run(call, definition)
        except (PluginError, SandboxPolicyError) as exc:
            raise ToolExecutionFeedbackError(str(exc)) from exc
        except ValidationError as exc:
            raise ToolExecutionFeedbackError("沙箱执行参数或会话范围无效。") from exc

    async def _run_feishu(self, *, definition, call, api_key):
        if not api_key:
            raise ToolExecutionFeedbackError("请配置飞书用户访问令牌。")
        return await read_feishu_docx(call, api_key)

    async def _run_skill(self, *, definition, call, api_key):
        if not self.skill_resource_provider:
            raise ToolExecutionFeedbackError("Skill 资源需要工作区上下文。")
        try:
            return self.skill_resource_provider.run(call)
        except PluginError as exc:
            raise ToolExecutionFeedbackError(str(exc)) from exc

    async def _run_mcp(self, *, definition, call, api_key):
        if definition.adapter.get("live_weather_rest") is True and call.arguments.get("mode", "live") == "live":
            return await self._run_live_weather(definition=definition, call=call, api_key=api_key)
        return await self._run_mcp_http(definition=definition, call=call, api_key=api_key)

    async def _run_workspace(self, *, definition, call, api_key):
        if not self.workspace_file_provider:
            raise RuntimeError("工作区文件工具未初始化。")
        return await self.workspace_file_provider.run(call=call)

    async def _run_artifact(self, *, definition, call, api_key):
        if not self.agent_artifact_provider:
            raise RuntimeError("Agent Artifact 工具未初始化。")
        return await self.agent_artifact_provider.run(call=call)

    async def _run_live_weather(self, *, definition, call, api_key):
        """仅审核过的内置天气工具访问固定高德实况接口，不开放任意 HTTP。"""
        if definition.tool_key != "amap.maps.weather" or definition.source_type != "mcp" or definition.provider != "amap":
            raise ToolExecutionFeedbackError("实况适配仅允许内置高德天气工具。")
        if not api_key:
            raise ToolExecutionFeedbackError("未配置高德凭据。")
        try:
            sources = await AmapToolProvider(api_key=api_key).query_weather("", city=str(call.arguments.get("city") or ""))
        except httpx.HTTPError:
            # HTTP 异常可能包含 query 中的 Key，不能把原异常带入轨迹。
            raise ToolExecutionFeedbackError("高德实况接口网络失败。") from None
        except AmapResponseError:
            raise ToolExecutionFeedbackError("高德实况接口未返回可用天气。") from None
        for source in sources:
            source.metadata["weather_data_type"] = "live"
            source.metadata["raw"] = dict(source.metadata)
        return sources, {"adapter_type": "amap_live_weather", "weather_data_type": "live"}

    async def _run_mcp_http(
        self,
        *,
        definition: ToolDefinition,
        call: PlannedToolCall,
        api_key: str | None,
    ) -> tuple[list[ExternalSource], dict[str, Any]]:
        endpoint_template = str(definition.adapter.get("endpoint_template") or "")
        mcp_tool_name = str(definition.adapter.get("mcp_tool_name") or "")
        auth_type = str(definition.adapter.get("auth_type") or "api_key").strip() or "api_key"
        if not endpoint_template or not mcp_tool_name:
            raise RuntimeError(f"工具 {definition.tool_key} 缺少 MCP endpoint 或 tool name。")
        needs_api_key = auth_type != "none" or "{api_key}" in endpoint_template
        if needs_api_key and not api_key:
            raise RuntimeError(f"工具 {definition.tool_key} 未配置 API Key。")

        if definition.credential_optional and api_key:
            auth_type = str(definition.adapter["optional_auth_type"])

        try:
            validate_mcp_endpoint_url(endpoint_template, auth_type=auth_type)
            endpoint = endpoint_template.replace("{api_key}", api_key or "")
            if definition.source_type == "mcp_server":
                # 动态 MCP 地址每次调用都要重新核验。
                await enforce_mcp_endpoint_target_policy(endpoint)
        except McpEndpointPolicyError:
            raise ToolExecutionFeedbackError("MCP 服务地址未通过当前安全策略。") from None
        arguments = self._build_adapter_arguments(definition=definition, call=call)
        if definition.adapter.get("live_weather_rest") is True:
            # mode 是平台的路由选项，远端 maps_weather 仅接收 city。
            arguments.pop("mode", None)
        if definition.adapter.get("public_lookup") is True:
            urls = validate_public_lookup_arguments(
                arguments, url_fields=list(definition.adapter.get("public_url_arguments") or []),
            )
            for url in urls:
                try:
                    # 即使私网 MCP 被管理员允许，公共网页读取仍禁止私网目标。
                    await enforce_mcp_endpoint_target_policy(url, allow_private=False)
                except McpEndpointPolicyError:
                    raise ToolExecutionFeedbackError("网页读取目标未通过公开地址检查。") from None
        headers = self._mcp_auth_headers(auth_type=auth_type, api_key=api_key)
        github = definition.provider == "github" and endpoint == "https://api.githubcopilot.com/mcp/readonly/"
        if github:
            headers["X-MCP-Readonly"] = "true"
        client = McpHttpClient(endpoint=endpoint, extra_headers=headers,
                               **({"initialize_version": "2025-06-18"} if github else {}))
        arguments = await self._normalize_raw_amap_arguments(client=client, mcp_tool_name=mcp_tool_name, arguments=arguments)

        response = await client.call_tool(
            tool_name=mcp_tool_name,
            arguments=arguments,
            output_schema=definition.output_schema or None,
            input_schema=definition.input_schema,
        )
        sources = map_mcp_result(
            mapper=str(definition.adapter.get("result_mapper") or ""),
            provider=definition.provider,
            category=definition.category,
            display_name=definition.display_name,
            query=str(call.arguments.get("query") or ""),
            raw=response.raw,
            # 动态 MCP 的 mapper 由已审核 onboarding contract 注入 Catalog。
            # 这里不解释或执行任何远端字段，仅交给受限声明式映射器读取。
            canonical_mapper=definition.adapter.get("canonical_mapper"),
            request_arguments=arguments,
        )
        if github:
            def part(name):
                return quote(str(arguments[name]), safe="")

            repo = f"https://github.com/{part('owner')}/{part('repo')}"
            if mcp_tool_name == "issue_read":
                url = f"{repo}/issues/{part('issue_number')}"
            elif mcp_tool_name == "pull_request_read":
                url = f"{repo}/pull/{part('pullNumber')}"
            else:
                branch = str(arguments.get("ref") or "HEAD").removeprefix("refs/heads/").removeprefix("refs/tags/")
                path = quote(str(arguments["path"]).strip("/"), safe="/")
                url = f"{repo}/blob/{quote(branch, safe='')}/{path}" if path else repo
            for source in sources:
                source.url = url
        return sources, {
            "adapter_type": "mcp_http",
            "mcp_tool_name": mcp_tool_name,
            "mcp_arguments": redact_sensitive_arguments(arguments),
        }

    async def _normalize_raw_amap_arguments(
        self,
        *,
        client: McpHttpClient,
        mcp_tool_name: str,
        arguments: dict[str, Any],
    ) -> dict[str, Any]:
        if mcp_tool_name in {"maps_direction_driving", "maps_direction_walking"}:
            normalized = dict(arguments)
            normalized["origin"] = await self._ensure_amap_location(client=client, value=str(normalized.get("origin") or ""))
            normalized["destination"] = await self._ensure_amap_location(
                client=client,
                value=str(normalized.get("destination") or ""),
            )
            return normalized
        if mcp_tool_name == "maps_direction_transit_integrated":
            normalized = dict(arguments)
            origin_text = str(normalized.get("origin") or "")
            destination_text = str(normalized.get("destination") or "")
            origin_geo = await self._mcp_amap_geo(client=client, address=origin_text) if not self._is_amap_location(origin_text) else {}
            destination_geo = (
                await self._mcp_amap_geo(client=client, address=destination_text)
                if not self._is_amap_location(destination_text)
                else {}
            )
            normalized["origin"] = self._extract_amap_location(origin_geo) if origin_geo else origin_text
            normalized["destination"] = self._extract_amap_location(destination_geo) if destination_geo else destination_text
            normalized["city"] = normalized.get("city") or self._extract_amap_city(origin_geo)
            normalized["cityd"] = normalized.get("cityd") or self._extract_amap_city(destination_geo)
            return normalized
        if mcp_tool_name == "maps_distance":
            normalized = dict(arguments)
            origins = normalized.get("origins") or ""
            if isinstance(origins, list):
                origin_items = [str(item).strip() for item in origins if str(item).strip()]
            else:
                origin_items = [item.strip() for item in str(origins).split("|") if item.strip()]
            normalized_origins = [
                await self._ensure_amap_location(client=client, value=origin)
                for origin in origin_items
            ]
            normalized["origins"] = "|".join(item for item in normalized_origins if item)
            normalized["destination"] = await self._ensure_amap_location(
                client=client,
                value=str(normalized.get("destination") or ""),
            )
            return normalized
        return arguments

    async def _ensure_amap_location(self, *, client: McpHttpClient, value: str) -> str:
        value = value.strip()
        if not value or self._is_amap_location(value):
            return value
        geo = await self._mcp_amap_geo(client=client, address=value)
        location = self._extract_amap_location(geo)
        if not location:
            raise McpResponseError("高德 MCP 地理编码未返回有效坐标。")
        return location

    @staticmethod
    def _is_amap_location(value: str) -> bool:
        longitude, separator, latitude = (value or "").partition(",")
        if not separator:
            return False
        for component, digits in ((longitude, 3), (latitude, 2)):
            whole, point, fraction = component.strip().removeprefix("-").partition(".")
            if not whole.isdecimal() or len(whole) > digits or (point and not fraction.isdecimal()):
                return False
        return True

    @staticmethod
    def _mcp_auth_headers(*, auth_type: str, api_key: str | None) -> dict[str, str]:
        if not api_key:
            return {}
        if auth_type == "bearer":
            return {"Authorization": f"Bearer {api_key}"}
        if auth_type == "api_key_header":
            return {"X-API-Key": api_key}
        return {}

    async def _mcp_amap_geo(self, *, client: McpHttpClient, address: str) -> dict[str, Any]:
        response = await client.call_tool(tool_name="maps_geo", arguments={"address": address})
        payload = extract_mcp_payload(response.raw)
        return payload if isinstance(payload, dict) else {"payload": payload}

    @staticmethod
    def _extract_amap_location(payload: dict[str, Any]) -> str:
        candidates: list[Any] = [payload.get("location"), payload.get("lnglat"), payload.get("coordinates")]
        geocodes = payload.get("geocodes")
        if isinstance(geocodes, list) and geocodes:
            first = geocodes[0] if isinstance(geocodes[0], dict) else {}
            candidates.extend([first.get("location"), first.get("lnglat"), first.get("coordinates")])
        results = payload.get("results")
        if isinstance(results, list) and results:
            first = results[0] if isinstance(results[0], dict) else {}
            candidates.extend([first.get("location"), first.get("lnglat"), first.get("coordinates")])
        for candidate in candidates:
            if isinstance(candidate, str) and ToolAdapterRunner._is_amap_location(candidate):
                return candidate.strip()
        # 旧 MCP 可能仅返回带坐标的说明文本。优先使用上面的结构化字段。
        text = str(payload.get("text") or "")
        tokens = "".join(c if c.isdecimal() or c in "-.," else " " for c in text)
        for token in tokens.split():
            if token.count(".") == 2 and ToolAdapterRunner._is_amap_location(token):
                return token
        return ""

    @staticmethod
    def _extract_amap_city(payload: dict[str, Any]) -> str:
        for key in ("city", "province"):
            value = payload.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        geocodes = payload.get("geocodes")
        if isinstance(geocodes, list) and geocodes and isinstance(geocodes[0], dict):
            for key in ("city", "province"):
                value = geocodes[0].get(key)
                if isinstance(value, str) and value.strip():
                    return value.strip()
        results = payload.get("results")
        if isinstance(results, list) and results and isinstance(results[0], dict):
            for key in ("city", "province"):
                value = results[0].get(key)
                if isinstance(value, str) and value.strip():
                    return value.strip()
        return ""

    @staticmethod
    def _build_adapter_arguments(*, definition: ToolDefinition, call: PlannedToolCall) -> dict[str, Any]:
        arguments: dict[str, Any] = {}
        for key, value in (definition.adapter.get("default_arguments") or {}).items():
            arguments[key] = value
        fixed_arguments = dict(definition.adapter.get("fixed_arguments") or {})
        argument_map = definition.adapter.get("argument_map") or {}
        if not argument_map:
            return {**arguments, **call.arguments, **fixed_arguments}
        for source_key, target_key in argument_map.items():
            if source_key in call.arguments and call.arguments[source_key] not in (None, ""):
                arguments[str(target_key)] = call.arguments[source_key]
        return {**arguments, **fixed_arguments}
