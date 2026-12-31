"""父图节点按依赖波次调度。单成员只占一个槽，接管时保留已完成项。"""

import asyncio
from contextvars import Context
import json
import time

from app.services.agent_team.board import project, seal, unseal
from app.services.agent_team.member import Denied, investigate
from app.services.chat_run_service import ChatRunService
from app.services.chat_tool_runtime import ChatToolStateUnavailable
from app.services.team_budget import MAX_PARALLEL, TeamBudgetExceeded
from app.services.tool_invocation_runtime import InvocationRuntimeError


def failure(reason):
    return dict(status="failed", locators=[], reason=reason)


def _sync(persistence, board, step, *, resume=False):
    with persistence.sessions() as db:
        run = persistence._lock(db)
        progress = json.loads(run.tool_progress_json)
        prior = progress.get("team")
        if progress.get("team_round") == step:
            if resume:
                # 写入已派发状态后才启动成员。进程丢失时宁可明确重派，也不猜测请求是否送达。
                saved = unseal(run.id, progress["team_receipt"])
                if saved["round"] != step:
                    raise ChatToolStateUnavailable("团队恢复轮次不匹配")
                for row, result in zip(board["tasks"], saved["results"], strict=True):
                    row.update(result)
                    if row["status"] == "running":
                        row.update(failure("interrupted"))
            for row, public in zip(board["tasks"], prior["tasks"], strict=True):
                if public["status"] == "cancelled":
                    row.update(status="cancelled", reason="cancelled", locators=[])
            board["version"] = prior["version"]
        elif prior and prior["version"] not in {board["version"], board["version"] - 1}:
            raise ChatToolStateUnavailable("团队任务版本已变化")
        public = project(board)
        if public == prior:
            return
        if prior and board["version"] <= prior["version"]:
            board["version"] = public["version"] = prior["version"] + 1
        results = [{key: row[key] for key in ("status", "reason", "locators")} for row in board["tasks"]]
        progress.update(team=public, team_round=step, team_receipt=seal(run.id, {"round": step, "results": results}))
        run.tool_progress_json = json.dumps(progress)
        ChatRunService(db)._event(run, {"type": "team_board", "team_board": public})
        db.commit()


async def _worker(context, state, row, public_id, refs):
    try:
        return await investigate(context, state, row, public_id, refs)
    except TeamBudgetExceeded:
        return failure("budget_exhausted")
    except (Denied, InvocationRuntimeError):
        return failure("access_denied")
    except TimeoutError:
        return failure("timeout")


async def _wave(context, state, board, ready, sync):
    rows = board["tasks"]
    for index in ready:
        rows[index]["status"] = "running"
    await sync()
    jobs = {}
    try:
        for index in ready:
            row = rows[index]
            if row["status"] != "running":
                continue
            refs = [*row["locators"], *(ref for other in rows if other["id"] in row["depends_on"]
                                        for ref in other["locators"])]
            # 清空继承的 LangGraph 配置、父 Task 回执和持久化 ContextVar。
            job = asyncio.create_task(_worker(context, state, row, f"T{index + 1}", refs), context=Context())
            jobs[job] = row
        while jobs:
            done, _ = await asyncio.wait(jobs, timeout=0.5, return_when=asyncio.FIRST_COMPLETED)
            for job in done:
                row = jobs.pop(job)
                if row["status"] != "cancelled":
                    row.update(job.result())
            await sync()
            for job, row in jobs.items():
                if row["status"] == "cancelled":
                    job.cancel()
    finally:
        for job in jobs:
            job.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)


async def run_batch(state, context):
    persistence = context.persistence
    if not getattr(persistence, "team_mode", False) or context.skill_context or not context.adaptive:
        raise ChatToolStateUnavailable("协作授权已变化")
    agent = state["agent_state"]
    board = unseal(persistence.claim.run_id, agent.pop("team_proposal"))
    rows = board["tasks"]
    by_id = {row["id"]: row for row in rows}

    async def sync(*, resume=False):
        async with persistence.write_lock:
            await asyncio.to_thread(_sync, persistence, board, state["round_index"], resume=resume)

    started = time.perf_counter()
    await sync(resume=True)
    while True:
        ready = []
        busy = set()
        for index, row in enumerate(rows):
            if row["status"] not in {"queued", "blocked"} or row["member"] in busy:
                continue
            if all(by_id[key]["status"] == "completed" for key in row["depends_on"]):
                if time.perf_counter() >= state["budget"].deadline:
                    row.update(failure("timeout"))
                    continue
                ready.append(index)
                busy.add(row["member"])
                if len(ready) >= min(MAX_PARALLEL, context.service.run_policy.max_parallel_calls):
                    break
        if not ready:
            for row in rows:
                if row["status"] == "queued":
                    row.update(status="blocked", reason="dependency_failed", locators=[])
            await sync()
            break
        await _wave(context, state, board, ready, sync)
    state["execution_elapsed_ms"] += int(1000 * (time.perf_counter() - started))
    # 新定位可以支持下一轮核验，不增加生产性证据或时间额度。
    seen = set(board.get("seen", []))
    observed = {json.dumps(ref, sort_keys=True) for row in rows for ref in row["locators"]}
    board["seen"] = sorted(seen | observed)
    agent["team_state"] = seal(persistence.claim.run_id, board)
    return "team_locator" if observed - seen else "none"
