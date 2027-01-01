"""移植 DSH agent-loop 的分发、宿主选择校验和有序清理。许可见 third_party/deepseek-harness。"""

import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
from functools import lru_cache
import inspect
import logging
from typing import Callable, NamedTuple

from app.core.config import settings
from app.services.chat_agent_wait import ChatAgentWait
from app.services.tools.trusted_plugins import discover_plugins, validate_version

logger = logging.getLogger(__name__)


class Event(NamedTuple):
    stage: str
    role: str
    status: str = ""
    count: int = 0


Decision = bool | int | frozenset[str]


class AgentPlugin(NamedTuple):
    """工厂每次领取创建一份实例。回调必须同步、短小，无阻塞 I/O。"""

    name: str
    version: str
    observe: Callable[[Event], None] | None = None
    restrict: Callable[[Event, Decision], Decision] | None = None
    close: Callable[[], None] | None = None


class AgentPolicyError(Exception):
    """对调用方只报告固定错误，不携带插件的输入、输出或异常。"""


def _serial_tools():
    return AgentPlugin("serial_tools", "1", restrict=lambda event, value: 1 if event.stage == "parallel" else value)


@lru_cache(maxsize=1)
def _factories(names):
    if not names.strip():
        return ()
    return tuple(discover_plugins(names, group="aiws.agent_plugins", setting="AIWS_TRUSTED_AGENT_PLUGINS",
                                  builtins={"serial_tools": _serial_tools}))


def _instantiate(name, factory):
    plugin = factory()
    if type(plugin) is not AgentPlugin or type(plugin.name) is not str or plugin.name != name:
        raise ValueError("生命周期插件名称或类型不匹配")
    if type(plugin.version) is not str or (plugin.observe is None and plugin.restrict is None):
        raise ValueError("生命周期插件缺少版本或钩子")
    validate_version(name, plugin.version)
    for callback, arity in ((plugin.observe, 1), (plugin.restrict, 2), (plugin.close, 0)):
        if callback is not None:
            if inspect.iscoroutinefunction(callback) or inspect.iscoroutinefunction(callback.__call__):
                raise ValueError("生命周期插件必须同步执行")
            inspect.signature(callback).bind(*([None] * arity))
    return plugin


_chain = ContextVar("agent_plugins", default=())
_role = ContextVar("agent_role", default="parent")
_outcome = ContextVar("agent_outcome", default=None)


def record_finish(status):
    # finish 在工作线程内提交，修改共享的领取结果，监听器仍只在原协程中运行。
    if outcome := _outcome.get():
        outcome.status = {"succeeded": "completed", "expired": "expired", "cancelled": "cancelled"}.get(status, "failed")


def versions():
    return [[p.name, p.version] for p in _chain.get()]


def _notify(callback, *args):
    if callback:
        try:
            callback(*args)
        except (Exception, asyncio.CancelledError):
            # 同步监听器自行抛出的取消不能取消宿主，也不能妨碍后续清理。
            logger.warning("生命周期插件监听或清理失败")


def emit(stage, status="", count=0):
    if _chain.get():
        event = Event(stage, _role.get(), status, count)
        for plugin in _chain.get():
            _notify(plugin.observe, event)


def _narrower(old, new):
    if type(new) is not type(old):
        return False
    if type(old) is frozenset:
        return all(type(key) is str for key in new) and new <= old
    if type(old) is bool:
        return old or not new
    return 0 < new <= old


def restrict(stage, seed: Decision, *, status="", count=0):
    """逐项验证前一个决定。模型、工具参数、审批和证据均不属于可改写字段。"""
    if not _chain.get():
        return seed
    event = Event(stage, _role.get(), status, count)
    try:
        task = asyncio.current_task()
    except RuntimeError:
        # 同步上下文试排可能在没有事件循环的线程中执行。
        task = None
    for plugin in _chain.get():
        if task and task.cancelling():
            raise asyncio.CancelledError
        if plugin.restrict is None:
            continue
        try:
            proposed = plugin.restrict(event, seed)
            valid = _narrower(seed, proposed)
        except Exception:
            raise AgentPolicyError("生命周期策略执行失败") from None
        if task and task.cancelling():
            raise asyncio.CancelledError
        if not valid:
            raise AgentPolicyError("生命周期策略超出允许范围")
        seed = proposed
    return seed


@contextmanager
def run_scope(*, resumed):
    plugins = []
    try:
        try:
            for name, factory in _factories(settings.trusted_agent_plugins):
                plugins.append(_instantiate(name, factory))
        except Exception:
            raise AgentPolicyError("生命周期插件加载失败") from None
        token = _chain.set(tuple(plugins))
        try:
            with lifecycle("resume" if resumed else "start", "finish") as outcome:
                current = _outcome.set(outcome)
                try:
                    yield outcome
                finally:
                    _outcome.reset(current)
        finally:
            _chain.reset(token)
    finally:
        for plugin in reversed(plugins):
            _notify(plugin.close)


class Outcome:
    status = "completed"


@contextmanager
def lifecycle(start, finish, *, count=0):
    outcome = Outcome()
    emit(start, count=count)
    try:
        yield outcome
    except asyncio.CancelledError:
        outcome.status = "cancelled"
        raise
    except ChatAgentWait:
        outcome.status = "waiting"
        raise
    except Exception:
        outcome.status = "failed"
        raise
    finally:
        emit(finish, outcome.status, count)


def bind_member(context):
    # 仅复制本次插件链，不能继承父图的凭据、持久化对象或 LangGraph 运行环境。
    context.run(_chain.set, _chain.get())
    context.run(_role.set, "member")
    return context
