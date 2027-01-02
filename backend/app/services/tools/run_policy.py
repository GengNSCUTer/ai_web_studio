from __future__ import annotations

from dataclasses import dataclass, field, replace
import time

from app.core.config import MAX_CALLS_PER_PLAN, settings


TOOL_RUN_MODES = frozenset(
    {
        "quick_chat",
        "guided_research",
        "workspace_review",
        "edit_proposal",
        "durable_task",
        "auto",
    }
)


@dataclass(frozen=True)
class ToolRunPolicy:
    """代码侧定义的一种工具运行模式。

    同步模式默认只统计规划与调用次数，None 表示不按累计次数中断。
    单批结构、并发、时长和旧检查点的显式额度不能由模型扩大。``durable_task`` 仅作为后续显式
    handoff 的目标模式，不能直接在同步 Chat 中运行。
    """

    mode: str
    max_planning_rounds: int | None
    max_total_tool_calls: int | None
    max_calls_per_plan: int
    max_parallel_calls: int
    max_replans: int | None
    max_wall_clock_seconds: int
    max_evidence_chars: int
    synchronous: bool = True
    target_planning_rounds: int | None = None
    target_tool_calls: int | None = None
    target_wall_clock_seconds: int | None = None

    # 统一管理连续空转、重复调用及持续产出的阈值，不能由计划覆盖。
    stagnant_limit: int = 3
    duplicate_limit: int = 2
    productive_threshold: int = 2

    def __post_init__(self) -> None:
        if self.mode not in TOOL_RUN_MODES:
            raise ValueError(f"Unsupported tool run mode: {self.mode}")
        values = {
            "max_planning_rounds": self.max_planning_rounds,
            "max_total_tool_calls": self.max_total_tool_calls,
            "max_calls_per_plan": self.max_calls_per_plan,
            "max_parallel_calls": self.max_parallel_calls,
            "max_replans": self.max_replans,
            "max_wall_clock_seconds": self.max_wall_clock_seconds,
            "max_evidence_chars": self.max_evidence_chars,
            "stagnant_limit": self.stagnant_limit,
            "duplicate_limit": self.duplicate_limit,
            "productive_threshold": self.productive_threshold,
        }
        if self.synchronous:
            for name in ("max_planning_rounds", "max_total_tool_calls", "max_replans"):
                if values[name] is None:
                    del values[name]
        invalid = [name for name, value in values.items() if type(value) is not int or value < 1]
        for name in ("target_planning_rounds", "target_tool_calls", "target_wall_clock_seconds"):
            target = getattr(self, name)
            if target is not None and (type(target) is not int or target < 1):
                invalid.append(name)
        if not invalid and (self.productive_threshold < 2 or
                            max(self.stagnant_limit, self.duplicate_limit, self.productive_threshold) > 16):
            invalid.append("progress_thresholds")
        if invalid:
            raise ValueError(f"Invalid tool run policy fields: {', '.join(invalid)}")
        if self.max_calls_per_plan > MAX_CALLS_PER_PLAN:
            raise ValueError("max_calls_per_plan exceeds structural limit")
        if self.max_total_tool_calls is not None and self.max_calls_per_plan > self.max_total_tool_calls:
            raise ValueError("max_calls_per_plan cannot exceed max_total_tool_calls")
        if self.max_parallel_calls > self.max_calls_per_plan:
            raise ValueError("max_parallel_calls cannot exceed max_calls_per_plan")

    def to_public_dict(self) -> dict[str, int | str | bool | None]:
        """返回安全的预算配置，不包含用户输入、工具参数或 Provider 信息。"""

        payload: dict[str, int | str | bool | None] = {
            "mode": self.mode,
            "max_planning_rounds": self.max_planning_rounds,
            "max_total_tool_calls": self.max_total_tool_calls,
            "max_calls_per_plan": self.max_calls_per_plan,
            "max_parallel_calls": self.max_parallel_calls,
            "max_replans": self.max_replans,
            "max_wall_clock_seconds": self.max_wall_clock_seconds,
            "max_evidence_chars": self.max_evidence_chars,
            "synchronous": self.synchronous,
        }
        if self.target_planning_rounds is not None:
            payload["target_planning_rounds"] = self.target_planning_rounds
        if self.target_tool_calls is not None:
            payload["target_tool_calls"] = self.target_tool_calls
        if self.target_wall_clock_seconds is not None:
            payload.update(target_wall_clock_seconds=self.target_wall_clock_seconds,
                           stagnant_limit=self.stagnant_limit, duplicate_limit=self.duplicate_limit,
                           productive_threshold=self.productive_threshold)
        return payload

    def legacy_public_dict(self) -> dict[str, int | str | bool | None]:
        """仅完整匹配默认同步策略时，允许恢复层比对旧检查点。"""
        legacy = _LEGACY_POLICIES[self.mode]
        if legacy.synchronous and self == _default_policy(legacy) and self._covers(legacy):
            return legacy.to_public_dict()
        return self.to_public_dict()

    def _covers(self, previous: ToolRunPolicy) -> bool:
        return all(getattr(self, name) is None or getattr(self, name) >= getattr(previous, name) for name in (
            "max_planning_rounds", "max_total_tool_calls", "max_calls_per_plan", "max_parallel_calls",
            "max_replans", "max_wall_clock_seconds", "max_evidence_chars", "stagnant_limit", "duplicate_limit",
        )) and (self.target_wall_clock_seconds or self.max_wall_clock_seconds) >= (
            previous.target_wall_clock_seconds or previous.max_wall_clock_seconds)

    def compatible_public_policies(self, saved):
        """仅接管完整匹配的历史策略，配置收紧后不能借旧任务突破现行上限。"""
        yield self.to_public_dict()
        yield self.legacy_public_dict()
        legacy = _LEGACY_POLICIES[self.mode]
        if not legacy.synchronous or self != _default_policy(legacy):
            return
        # 旧检查点保存了实际硬限。仅接受当时可生成的整份策略，沿用旧值，不给新任务设限。
        hard_rounds, hard_calls = saved.get("max_planning_rounds"), saved.get("max_total_tool_calls")
        if type(hard_rounds) is not int or type(hard_calls) is not int or hard_rounds <= 1:
            return
        for base in (self, legacy) if self.mode == "auto" else (self,):
            rounds = base.target_planning_rounds or base.max_planning_rounds
            calls = base.target_tool_calls or base.max_total_tool_calls
            if calls < base.max_calls_per_plan:
                continue
            # 旧值为 target + floor(target * percent / 100)，两项须来自同一个合法整数百分比。
            low, high = 0, 200
            for target, hard in ((rounds, hard_rounds), (calls, hard_calls)):
                extra = (hard - target) * 100
                low = max(low, (extra + target - 1) // target)
                high = min(high, (extra + 99) // target)
            if low > high:
                continue
            previous = replace(base, target_planning_rounds=rounds, target_tool_calls=calls,
                               max_planning_rounds=hard_rounds, max_total_tool_calls=hard_calls,
                               max_replans=hard_rounds - 1)
            if self._covers(previous):
                yield previous.to_public_dict()


# 同步旧检查点的原始策略。新同步运行只沿用其软目标和非累计安全边界。
_LEGACY_POLICIES: dict[str, ToolRunPolicy] = {
    "auto": ToolRunPolicy(
        mode="auto", max_planning_rounds=30, max_total_tool_calls=24,
        max_calls_per_plan=4, max_parallel_calls=3, max_replans=29,
        max_wall_clock_seconds=120, max_evidence_chars=8000,
    ),
    "quick_chat": ToolRunPolicy(
        mode="quick_chat",
        max_planning_rounds=5,
        max_total_tool_calls=10,
        max_calls_per_plan=3,
        max_parallel_calls=2,
        # 首轮之外最多四次续轮，保持历史 quick_chat 的五轮兼容口径。
        max_replans=4,
        max_wall_clock_seconds=35,
        max_evidence_chars=6000,
    ),
    "guided_research": ToolRunPolicy(
        mode="guided_research",
        max_planning_rounds=8,
        max_total_tool_calls=16,
        max_calls_per_plan=3,
        max_parallel_calls=3,
        max_replans=7,
        max_wall_clock_seconds=75,
        max_evidence_chars=8000,
    ),
    "workspace_review": ToolRunPolicy(
        mode="workspace_review",
        max_planning_rounds=6,
        max_total_tool_calls=12,
        max_calls_per_plan=3,
        max_parallel_calls=2,
        max_replans=5,
        max_wall_clock_seconds=50,
        max_evidence_chars=6000,
    ),
    "edit_proposal": ToolRunPolicy(
        mode="edit_proposal",
        max_planning_rounds=4,
        max_total_tool_calls=6,
        max_calls_per_plan=2,
        max_parallel_calls=1,
        max_replans=3,
        max_wall_clock_seconds=35,
        max_evidence_chars=4000,
    ),
    "durable_task": ToolRunPolicy(
        mode="durable_task",
        max_planning_rounds=1,
        max_total_tool_calls=20,
        max_calls_per_plan=20,
        max_parallel_calls=4,
        max_replans=1,
        max_wall_clock_seconds=30,
        max_evidence_chars=8000,
        synchronous=False,
    ),
}


def _default_policy(legacy: ToolRunPolicy) -> ToolRunPolicy:
    if not legacy.synchronous:
        return legacy
    policy = replace(legacy, target_planning_rounds=legacy.max_planning_rounds,
                     target_tool_calls=legacy.max_total_tool_calls, max_planning_rounds=None,
                     max_total_tool_calls=None, max_replans=None)
    if policy.mode != "auto":
        return policy
    if settings.auto_parallel_calls > settings.auto_calls_per_plan:
        raise ValueError("需要 AUTO_PARALLEL_CALLS <= AUTO_CALLS_PER_PLAN")
    if settings.auto_target_seconds > settings.auto_max_seconds:
        raise ValueError("需要 AUTO_TARGET_SECONDS <= AUTO_MAX_SECONDS")
    return replace(policy, target_planning_rounds=settings.auto_target_rounds,
                   target_tool_calls=settings.auto_target_calls, max_calls_per_plan=settings.auto_calls_per_plan,
                   max_parallel_calls=settings.auto_parallel_calls, stagnant_limit=settings.auto_stagnant_limit,
                   duplicate_limit=settings.auto_duplicate_limit, productive_threshold=settings.auto_productive_threshold,
                   target_wall_clock_seconds=settings.auto_target_seconds, max_wall_clock_seconds=settings.auto_max_seconds)


TOOL_RUN_POLICIES = {mode: _default_policy(policy) for mode, policy in _LEGACY_POLICIES.items()}


def resolve_tool_run_policy(mode: str | None = None) -> ToolRunPolicy:
    """解析固定运行模式；缺省保持既有同步 Chat 的 quick_chat 口径。"""

    normalized = str(mode or "quick_chat").strip().lower() or "quick_chat"
    try:
        return TOOL_RUN_POLICIES[normalized]
    except KeyError as exc:
        raise ValueError(f"Unsupported tool run mode: {normalized}") from exc


@dataclass
class ToolRunBudget:
    """一次工具图运行的预算通道。

    持久图保存绝对截止时间，进程接管仍沿用同一时限。
    业务账本独立登记实际调用，预算截断产生的 blocked 步骤不扣减额度。
    """

    policy: ToolRunPolicy
    started_at: float = field(default_factory=time.perf_counter)
    planning_rounds_used: int = 0
    tool_calls_used: int = 0
    replans_used: int = 0
    wall_deadline: float | None = None
    granted_seconds: int = 0

    def __post_init__(self):
        allowance = self.policy.max_wall_clock_seconds - self.initial_seconds
        if type(self.granted_seconds) is not int or not 0 <= self.granted_seconds <= allowance:
            raise ValueError("工具追加时长超出策略范围")

    @property
    def initial_seconds(self) -> int:
        hard = self.policy.max_wall_clock_seconds
        return min(hard, self.policy.target_wall_clock_seconds or hard)

    @property
    def effective_seconds(self) -> int:
        return self.initial_seconds + self.granted_seconds

    @property
    def round_cost_ms(self) -> int:
        return self.elapsed_ms // max(1, self.planning_rounds_used)

    def grant_time_for_progress(self) -> int:
        """临近截止时按历史平均成本追加两轮时间，过期或耗尽的任务不能复活。"""
        if self.replan_limit_reason() or self.policy.mode != "auto":
            return 0
        reserve_ms = self.round_cost_ms * 2
        if not 0 < self.remaining_wall_clock_ms <= reserve_ms:
            return 0
        seconds = min((reserve_ms + 999) // 1000, self.policy.max_wall_clock_seconds - self.effective_seconds)
        self.granted_seconds += seconds
        if self.wall_deadline is not None:
            self.wall_deadline += seconds
        return seconds

    @property
    def at_target(self) -> bool:
        rounds = self.policy.target_planning_rounds
        calls = self.policy.target_tool_calls
        if self.policy.target_wall_clock_seconds is not None and self.elapsed_ms >= self.initial_seconds * 1000:
            return True
        return (rounds is not None and self.planning_rounds_used >= rounds) or (
            calls is not None and self.tool_calls_used >= calls
        )

    @property
    def remaining_tool_calls(self) -> int | None:
        cap = self.policy.max_total_tool_calls
        return None if cap is None else max(0, cap - self.tool_calls_used)

    @property
    def remaining_planning_rounds(self) -> int | None:
        cap = self.policy.max_planning_rounds
        return None if cap is None else max(0, cap - self.planning_rounds_used)

    @property
    def remaining_replans(self) -> int | None:
        cap = self.policy.max_replans
        return None if cap is None else max(0, cap - self.replans_used)

    @property
    def batch_limit(self) -> int:
        remaining = self.remaining_tool_calls
        return self.policy.max_calls_per_plan if remaining is None else min(remaining, self.policy.max_calls_per_plan)

    @property
    def elapsed_ms(self) -> int:
        if self.wall_deadline is not None:
            return max(0, int((self.effective_seconds - (self.wall_deadline - time.time())) * 1000))
        return max(0, int((time.perf_counter() - self.started_at) * 1000))

    @property
    def deadline(self) -> float:
        """规划和工具执行共用的单调时钟截止时间，不在续轮时重新计时。"""

        if self.wall_deadline is not None:
            return time.perf_counter() + (self.wall_deadline - time.time())
        return self.started_at + self.effective_seconds

    def extend(self, seconds: float) -> None:
        """只补回审批或用户暂停期间已释放租约的时长。"""
        if self.wall_deadline is not None:
            self.wall_deadline += seconds
        else:
            self.started_at += seconds

    @property
    def remaining_wall_clock_ms(self) -> int:
        return max(0, self.effective_seconds * 1000 - self.elapsed_ms)

    def terminal_limit_reason(self) -> str | None:
        if self.elapsed_ms >= self.effective_seconds * 1000:
            return "tool_wall_clock_budget_exhausted"
        if self.remaining_planning_rounds == 0:
            return "tool_round_budget_exhausted"
        if self.remaining_tool_calls == 0:
            return "tool_call_budget_exhausted"
        return None

    def begin_round(self) -> None:
        reason = self.terminal_limit_reason()
        if reason:
            raise ValueError(reason)
        self.planning_rounds_used += 1

    def record_attempted_tool_calls(self, count: int) -> None:
        self.tool_calls_used += max(0, int(count))
        if self.policy.max_total_tool_calls is not None:
            self.tool_calls_used = min(self.tool_calls_used, self.policy.max_total_tool_calls)

    def can_replan(self) -> bool:
        return self.replan_limit_reason() is None

    def consume_replan(self) -> None:
        if reason := self.replan_limit_reason():
            raise ValueError(reason)
        self.replans_used += 1

    def replan_limit_reason(self) -> str | None:
        if reason := self.terminal_limit_reason():
            return reason
        if self.remaining_replans == 0:
            return "tool_replan_budget_exhausted"
        return None

    def to_trace_payload(self) -> dict[str, int | str | bool | None]:
        return {
            **self.policy.to_public_dict(),
            "planning_rounds_used": self.planning_rounds_used,
            "tool_calls_used": self.tool_calls_used,
            "remaining_tool_calls": self.remaining_tool_calls,
            "replans_used": self.replans_used,
            "remaining_replans": self.remaining_replans,
            "elapsed_ms": self.elapsed_ms,
            "estimated_round_ms": self.round_cost_ms,
            "effective_wall_clock_seconds": self.effective_seconds,
            "granted_seconds": self.granted_seconds,
            "remaining_wall_clock_ms": self.remaining_wall_clock_ms,
        }
