"""宿主验证的前置条件。描述、远端响应和插件输出都不能签发读取凭证。"""

import asyncio
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextvars import Context
from dataclasses import dataclass, replace
from enum import Enum
from inspect import iscoroutine, iscoroutinefunction, signature
from math import isfinite
from time import monotonic
from types import MappingProxyType

from sqlalchemy import func, select

from app.models.agent_runtime import FileRevision
from app.models.project_file import ProjectFile
from app.services.tools.evidence_projection_profile import valid_projection_name
from app.services.tools.schemas import HostAccess, _is_sensitive_argument_key
from app.services.tools.sensitive_text import redact_sensitive_text, secret_field

READ = "workspace.files.read"
EDIT = "workspace.files.apply_edit"
EDIT_REQUIREMENT = {"kind": "workspace_read_revision", "file_id": "file_id", "revision_id": "expected_revision_id"}


def validate_precondition(record):
    condition = record.get("precondition", {})
    if condition == {}:
        return {}
    if (not isinstance(condition, dict) or condition.keys() != EDIT_REQUIREMENT.keys()
            or condition.get("kind") != EDIT_REQUIREMENT["kind"]
            or (record["tool_key"] == EDIT and condition != EDIT_REQUIREMENT)
            or record["tool_key"] == READ):
        raise ValueError("Invalid tool precondition")
    schema = record.get("input_schema") or {}
    adapter = record.get("adapter") or {}
    if (not isinstance(schema, dict) or schema.get("type") != "object"
            or not isinstance(schema.get("properties"), dict) or not isinstance(schema.get("required"), list)):
        raise ValueError("Invalid tool precondition schema")
    fields = condition["file_id"], condition["revision_id"]
    for key in fields:
        prop = schema["properties"].get(key) if valid_projection_name(key, field=True) else None
        if (not isinstance(prop, dict) or _is_sensitive_argument_key(key) or prop.get("type") != "string" or "default" in prop
                or key in (adapter.get("default_arguments") or {}) or key in (adapter.get("fixed_arguments") or {})):
            raise ValueError("Invalid tool precondition argument")
    if fields[0] == fields[1] or fields[0] not in schema["required"]:
        raise ValueError("Invalid tool precondition mapping")
    return dict(condition)


class GuardResult(Enum):
    """仅表示当前前提是否成立，不能授权或提供可复用的成功凭证。"""

    SATISFIED = "satisfied"
    UNMET = "unmet"
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True)
class ToolGuard:
    tool_key: str
    name: str
    fields: tuple[str, ...]
    check: Callable[[Mapping[str, object]], GuardResult]
    verify_with: str | None = None

    def declaration(self, timeout_s):
        result = dict(kind="local_guard", name=self.name, fields=list(self.fields), timeout_s=timeout_s)
        if self.verify_with:
            result["verify_with"] = self.verify_with
        return result


def validate_guards(plugin):
    if not isinstance(plugin.guards, tuple):
        raise ValueError("工具守卫声明必须为元组")
    tools = {tool.tool_key: tool for tool in plugin.definitions}
    checked, verifiers = set(), set()
    for guard in plugin.guards:
        if (not isinstance(guard, ToolGuard) or not valid_projection_name(guard.name, field=True)
                or not isinstance(guard.tool_key, str) or guard.tool_key not in tools or guard.tool_key in checked
                or tools[guard.tool_key].precondition or not isinstance(guard.fields, tuple)
                or iscoroutinefunction(guard.check) or not callable(guard.check)
                or type(plugin.timeout_s) not in (int, float) or not isfinite(plugin.timeout_s) or plugin.timeout_s <= 0):
            raise ValueError("工具守卫声明或超时无效")
        try:
            signature(guard.check).bind({})
        except (TypeError, ValueError):
            raise ValueError("工具守卫只接收一个参数映射") from None
        checked.add(guard.tool_key)
        props = tools[guard.tool_key].input_schema.get("properties", {})
        for field in guard.fields:
            if (not valid_projection_name(field, field=True) or secret_field(field) or _is_sensitive_argument_key(field)
                    or props.get(field, {}).get("type") not in ("string", "integer", "number", "boolean")):
                raise ValueError("工具守卫只能使用已声明的非敏感标量字段")
        if len(set(guard.fields)) != len(guard.fields):
            raise ValueError("工具守卫字段重复")
        if guard.verify_with is not None:
            if (not isinstance(guard.verify_with, str) or guard.verify_with not in tools
                    or tools[guard.verify_with].precondition):
                raise ValueError("核验工具必须由同一插件声明且无前置条件")
            verifiers.add(guard.verify_with)
    if checked & verifiers:
        raise ValueError("核验工具不能再依赖守卫")


# 共享有界工作线程。不能复用调用方所在的 asyncio 默认池，否则同步复核可能自锁。
_guard_pool = ThreadPoolExecutor(thread_name_prefix="local-tool-guard")


def _evaluate(check, values, deadline):
    if monotonic() >= deadline:
        return GuardResult.UNAVAILABLE
    try:
        answer = check(MappingProxyType(values))
        if iscoroutine(answer):
            answer.close()
        if type(answer) is GuardResult and monotonic() < deadline:
            return answer
    except (Exception, asyncio.CancelledError):
        pass
    return GuardResult.UNAVAILABLE


def _submit(catalog, definition, call):
    guard, timeout, identity = catalog._plugin_guards[call.tool_key]
    if (definition is not catalog.get_or_none(call.tool_key) or definition.host_access is not HostAccess.LOCAL_READ
            or definition.plugin_identity != identity or definition.precondition != guard.declaration(timeout)):
        raise ValueError("守卫与工具定义不一致")
    values = {}
    for name in guard.fields:
        if name not in call.arguments:
            continue
        value = call.arguments[name]
        if (type(value) not in (str, bool, int, float) or type(value) is float and not isfinite(value)
                or type(value) is str and redact_sensitive_text(value) != value):
            raise ValueError("不可核验参数")
        values[name] = value
    return _guard_pool.submit(Context().run, _evaluate, guard.check, values, monotonic() + timeout), timeout


async def check_guard(catalog, definition, call):
    try:
        future, timeout = _submit(catalog, definition, call)
        return await asyncio.wait_for(asyncio.wrap_future(future), timeout)
    except Exception:
        return GuardResult.UNAVAILABLE


def recheck_guard(catalog, definition, call):
    """同步的检查点读取也必须按当前状态复核，不能缓存上次守卫的决定。"""
    try:
        future, timeout = _submit(catalog, definition, call)
        try:
            return future.result(timeout)
        finally:
            future.cancel()
    except Exception:
        return GuardResult.UNAVAILABLE


def guard_verifiers(visible, ranked, requested):
    """仅补充已获准的同插件核验工具，不改变已有候选顺序，也不递归展开。"""
    keys = dict.fromkeys([*requested, *(tool.tool_key for tool in ranked)])
    extra = {}
    # 显式发现只关联本次点名的目标，不能顺带展开记忆中的其他工具。
    for key in requested or keys:
        target = visible.get(key)
        if not target or target.precondition.get("kind") != "local_guard":
            continue
        lookup = visible.get(target.precondition.get("verify_with"))
        if (lookup and lookup.tool_key not in keys and target.plugin_identity
                and lookup.plugin_identity == target.plugin_identity and not lookup.precondition
                and all(tool.read_only and tool.enabled_by_default and tool.host_access is HostAccess.LOCAL_READ
                        for tool in (target, lookup))):
            extra[lookup.tool_key] = lookup
    return list(extra.values())


def planner_conditions(candidates):
    visible = {item["tool_key"] for item in candidates}
    conditions = {}
    for item in candidates:
        if not (condition := item.get("precondition")):
            continue
        if condition["kind"] == "local_guard":
            public = {"kind": condition["kind"], "fields": condition["fields"]}
            verifier = condition.get("verify_with")
        else:
            public, verifier = dict(condition), READ
        if verifier in visible:
            public["verify_with"] = verifier
        conditions[item["tool_key"]] = public
    return conditions


def current_revision_hash(db, executor, resolver, catalog, call, condition):
    """仅查当前已建版本，不补建基线。失权与可通过重新读取补齐的缺口分开处理。"""
    from app.services.research_scope import check_execution
    from app.services.tools.providers.workspace_files import WorkspaceFileToolProvider

    file_id = call.arguments.get(condition["file_id"])
    revision_id = call.arguments.get(condition["revision_id"])
    reader = catalog.get_or_none(READ)
    guard = executor.action_guard
    read = replace(call, tool_key=READ, arguments={"file_id": file_id})
    if (not db or not executor.user_id or not executor.project_id or not file_id
            or not reader or reader.adapter_type != "workspace_file" or reader.host_access is not None
            or not reader.enabled_by_default or not catalog.visible_for_planning(READ)
            or not resolver.is_tool_enabled_for_workspace(project_id=executor.project_id, tool_key=READ)
            or (guard.scope and guard.scope.skill_key and READ not in guard.scope.confirmed_tool_keys)
            or not guard.check(reader, read.arguments).allowed or not check_execution(db, executor, read, replay=True)):
        raise PermissionError
    query = (select(ProjectFile.file_name, FileRevision.id, FileRevision.content_hash,
                    func.coalesce(ProjectFile.parsed_text, "") == FileRevision.parsed_text)
             .select_from(ProjectFile).outerjoin(FileRevision, FileRevision.project_file_id == ProjectFile.id)
             .where(ProjectFile.id == file_id, ProjectFile.user_id == executor.user_id,
                    ProjectFile.project_id == executor.project_id)
             .order_by(FileRevision.revision_number.desc()).limit(1))
    if guard.scope and guard.scope.file_scope:
        query = guard.scope.file_scope.restrict(query)
    current = db.execute(query).first()
    if not current or WorkspaceFileToolProvider.is_sensitive_file_name(current[0]):
        raise PermissionError
    return current[2] if revision_id and current[1] == revision_id and current[3] else None
