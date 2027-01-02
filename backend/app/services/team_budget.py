"""同一 ChatRun 下的团队预算。调用方必须先锁定父任务，核对执行租约并在派发前提交。"""

import json

from app.core.config import settings
from app.services.personal_tasks import owner_id
from app.services.runtime_lease import aware, utcnow
from app.services.tools.run_policy import resolve_tool_run_policy


_AUTO = resolve_tool_run_policy("auto")
MAX_PARALLEL = _AUTO.max_parallel_calls
# 仅预留一次父任务最终回答请求。
FINAL_REQUESTS = 1


class TeamBudgetExceeded(Exception):
    code = "team_budget_exhausted"


def available(uid):
    return bool(settings.team_mode and uid and uid == owner_id())


def enabled(run):
    return (run.source == "chat" and bool(run.project_id) and not run.schedule_id and run.branch_requests is None
            and json.loads(run.request_json)["payload"].get("team_mode") is True and available(run.user_id))


def _limits():
    return dict(requests=None, tools=None,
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
    if not isinstance(ledger, dict) or not all(isinstance(ledger.get(k), dict) for k in ("limits", "used")):
        raise TeamBudgetExceeded()
    limits = ledger["limits"]
    if (limits.get("requests") is None) != (limits.get("tools") is None):
        raise TeamBudgetExceeded()
    result = {}
    for key, limit in _limits().items():
        # 恢复任务既不能利用配置放宽追加授权，也受新配置收紧约束。
        cap = limits.get(key)
        used = ledger["used"].get(key)
        if key not in limits or type(used) is not int or used < 0:
            raise TeamBudgetExceeded()
        if cap is None and limit is None:
            result[key] = None
            continue
        if type(cap) is not int or cap < 1:
            raise TeamBudgetExceeded()
        if limit is not None:
            cap = min(limit, cap)
        if key == "requests" and not final:
            cap = max(0, cap - FINAL_REQUESTS)
        if child:
            # 预留至少四分之一给父任务补查原文及核验子任务提供的线索。
            cap = cap * 3 // 4
        result[key] = max(0, cap - used)
    return result


def remaining(run, *, child=True):
    return _balance(run, json.loads(run.tool_progress_json or "{}"), child=child)


def _charge(run, progress, *, child, final=False, requests=0, tools=0, planning_tokens=0):
    cost = dict(requests=requests, tools=tools, planning_tokens=planning_tokens)
    left = _balance(run, progress, child=child, final=final)
    if any(type(n) is not int or n < 0 or (left[key] is not None and n > left[key]) for key, n in cost.items()):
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
