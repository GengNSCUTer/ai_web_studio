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

    Planner 只能在这些固定上限内产生计划，不能通过 Prompt、Tool 返回或自身
    JSON 扩大轮次、调用次数、并发度或时长。``durable_task`` 仅作为后续显式
    handoff 的目标模式，不能直接在同步 Chat 中运行。
    """

    mode: str
    max_planning_rounds: int
    max_total_tool_calls: int
    max_calls_per_plan: int
    max_parallel_calls: int
    max_replans: int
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
        if self.max_calls_per_plan > self.max_total_tool_calls:
            raise ValueError("max_calls_per_plan cannot exceed max_total_tool_calls")
        if self.max_parallel_calls > self.max_calls_per_plan:
            raise ValueError("max_parallel_calls cannot exceed max_calls_per_plan")

    def to_public_dict(self) -> dict[str, int | str | bool]:
        """返回安全的预算配置，不包含用户输入、工具参数或 Provider 信息。"""

        payload: dict[str, int | str | bool] = {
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

    def legacy_public_dict(self) -> dict[str, int | str | bool]:
        """仅完整匹配默认同步策略时，允许恢复层比对旧检查点。"""
        legacy = _LEGACY_POLICIES[self.mode]
        if legacy.synchronous and self == _default_policy(legacy) and self._covers(legacy):
            return legacy.to_public_dict()
        return self.to_public_dict()

    def _covers(self, previous: ToolRunPolicy) -> bool:
        return all(getattr(self, name) >= getattr(previous, name) for name in (
            "max_planning_rounds", "max_total_tool_calls", "max_calls_per_plan", "max_parallel_calls",
            "max_replans", "max_wall_clock_seconds", "max_evidence_chars", "stagnant_limit", "duplicate_limit",
        )) and (self.target_wall_clock_seconds or self.max_wall_clock_seconds) >= previous.max_wall_clock_seconds

    def compatible_public_policies(self):
        """仅接管完整匹配的历史策略，配置收紧后不能借旧任务突破现行上限。"""
        yield self.to_public_dict()
        yield self.legacy_public_dict()
        legacy = _LEGACY_POLICIES[self.mode]
        if self.mode == "auto" and self == _default_policy(legacy):
            previous = _with_headroom(legacy)
            if self._covers(previous):
                yield previous.to_public_dict()


# 这些常量是当前产品的明确能力边界，不从模型输出、请求体或数据库自由读取。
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
    if legacy.mode == "auto":
        if not settings.auto_parallel_calls <= settings.auto_calls_per_plan <= settings.auto_target_calls:
            raise ValueError("需要 AUTO_PARALLEL_CALLS <= AUTO_CALLS_PER_PLAN <= AUTO_TARGET_CALLS")
        if settings.auto_target_seconds > settings.auto_max_seconds:
            raise ValueError("需要 AUTO_TARGET_SECONDS <= AUTO_MAX_SECONDS")
        legacy = replace(legacy, max_planning_rounds=settings.auto_target_rounds,
                         max_total_tool_calls=settings.auto_target_calls,
                         max_calls_per_plan=settings.auto_calls_per_plan,
                         max_parallel_calls=settings.auto_parallel_calls,
                         stagnant_limit=settings.auto_stagnant_limit, duplicate_limit=settings.auto_duplicate_limit,
                         productive_threshold=settings.auto_productive_threshold,
                         target_wall_clock_seconds=settings.auto_target_seconds,
                         max_wall_clock_seconds=settings.auto_max_seconds)
    return _with_headroom(legacy)


def _with_headroom(legacy: ToolRunPolicy) -> ToolRunPolicy:
    if not legacy.synchronous:
        return legacy

    def with_headroom(target: int) -> int:
        return target + target * settings.tool_run_headroom_percent // 100

    rounds = with_headroom(legacy.max_planning_rounds)
    return replace(
        legacy,
        target_planning_rounds=legacy.max_planning_rounds,
        target_tool_calls=legacy.max_total_tool_calls,
        max_planning_rounds=rounds,
        max_total_tool_calls=with_headroom(legacy.max_total_tool_calls),
        max_replans=rounds - 1,
    )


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
    def remaining_tool_calls(self) -> int:
        return max(0, self.policy.max_total_tool_calls - self.tool_calls_used)

    @property
    def remaining_replans(self) -> int:
        return max(0, self.policy.max_replans - self.replans_used)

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
        if self.planning_rounds_used >= self.policy.max_planning_rounds:
            return "tool_round_budget_exhausted"
        if self.remaining_tool_calls <= 0:
            return "tool_call_budget_exhausted"
        return None

    def begin_round(self) -> None:
        reason = self.terminal_limit_reason()
        if reason:
            raise ValueError(reason)
        self.planning_rounds_used += 1

    def record_attempted_tool_calls(self, count: int) -> None:
        normalized = max(0, int(count))
        self.tool_calls_used = min(
            self.policy.max_total_tool_calls,
            self.tool_calls_used + normalized,
        )

    def can_replan(self) -> bool:
        return bool(
            self.replans_used < self.policy.max_replans
            and self.remaining_tool_calls > 0
            and self.remaining_wall_clock_ms > 0
            and self.planning_rounds_used < self.policy.max_planning_rounds
        )

    def consume_replan(self) -> None:
        if not self.can_replan():
            raise ValueError(self.replan_limit_reason() or "tool_replan_budget_exhausted")
        self.replans_used += 1

    def replan_limit_reason(self) -> str | None:
        if self.remaining_wall_clock_ms <= 0:
            return "tool_wall_clock_budget_exhausted"
        if self.planning_rounds_used >= self.policy.max_planning_rounds:
            return "tool_round_budget_exhausted"
        if self.remaining_tool_calls <= 0:
            return "tool_call_budget_exhausted"
        if self.replans_used >= self.policy.max_replans:
            return "tool_replan_budget_exhausted"
        return None

    def to_trace_payload(self) -> dict[str, int | str | bool]:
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
