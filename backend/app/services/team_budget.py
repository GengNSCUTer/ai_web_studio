"""同一 ChatRun 下的团队预算。调用方必须先锁定父任务，核对执行租约并在派发前提交。"""

import json

from app.core.config import settings
from app.services.personal_tasks import owner_id
from app.services.runtime_lease import aware, utcnow
from app.services.tools.run_policy import resolve_tool_run_policy


_AUTO = resolve_tool_run_policy("auto")
MAX_PARALLEL = _AUTO.max_parallel_calls
# 预留主任务生成、首审、修订复审。接管和额外审核恢复只用同一总额内的余额。
FINAL_REQUESTS = 3


class TeamBudgetExceeded(Exception):
    code = "team_budget_exhausted"


def available(uid):
    return bool(settings.team_mode and uid and uid == owner_id())


def enabled(run):
    return (run.source == "chat" and bool(run.project_id) and not run.schedule_id and run.branch_requests is None
            and json.loads(run.request_json)["payload"].get("team_mode") is True and available(run.user_id))


def _limits():
    return dict(requests=_AUTO.max_planning_rounds + FINAL_REQUESTS, tools=_AUTO.max_total_tool_calls,
                planning_tokens=max(1, settings.agent_planner_total_token_limit))


def initialize(run):
    progress = json.loads(run.tool_progress_json or "{}")
    limits = _limits()
    progress["team_budget"] = dict(limits=limits, used=dict.fromkeys(limits, 0))
    run.tool_progress_json = json.dumps(progress)


def _balance(run, progress, *, child, final=False):
    if not enabled(run) or run.status != "running" or not run.deadline_at or aware(run.deadline_at) <= utcnow():
        raise TeamBudgetExceeded()
    ledger = progress.get("team_budget")
    if not ledger:
        raise TeamBudgetExceeded()
    result = {}
    for key, limit in _limits().items():
        # 恢复任务既不能利用配置放宽追加授权，也受新配置收紧约束。
        cap = min(limit, ledger["limits"][key])
        if key == "requests" and not final:
            cap = max(0, cap - FINAL_REQUESTS)
        if child:
            # 预留至少四分之一给父任务补查原文及核验子任务提供的线索。
            cap = cap * 3 // 4
        result[key] = max(0, cap - ledger["used"][key])
    return result


def remaining(run, *, child=True):
    return _balance(run, json.loads(run.tool_progress_json or "{}"), child=child)


def charge_review_recovery(run):
    """锁内确认还够恢复和独立复审，实际只登记即将发出的恢复请求。"""
    progress = json.loads(run.tool_progress_json or "{}")
    if _balance(run, progress, child=False, final=True)["requests"] < 2:
        return False
    _charge(run, progress, child=False, final=True, requests=1)
    return True


def _charge(run, progress, *, child, final=False, requests=0, tools=0, planning_tokens=0):
    cost = dict(requests=requests, tools=tools, planning_tokens=planning_tokens)
    left = _balance(run, progress, child=child, final=final)
    if any(type(n) is not int or n < 0 or n > left[key] for key, n in cost.items()):
        raise TeamBudgetExceeded()
    for key, n in cost.items():
        progress["team_budget"]["used"][key] += n
    run.tool_progress_json = json.dumps(progress)


def charge_child(run, *, requests=0, tools=0, planning_tokens=0):
    _charge(run, json.loads(run.tool_progress_json), child=True,
            requests=requests, tools=tools, planning_tokens=planning_tokens)


def charge_parent(run, *, progress=None, requests=0, tools=0, planning_tokens=0, final=False):
    # 工具与规划还要写入同一份进度，复用短事务中即将提交的字典，避免覆盖计数。
    _charge(run, progress if progress is not None else json.loads(run.tool_progress_json), child=False,
            requests=requests, tools=tools, planning_tokens=planning_tokens, final=final)
