"""父图节点按依赖波次调度。单成员只占一个槽，接管时保留已完成项。"""

import asyncio
from contextvars import Context
import json
import time

from app.services.agent_team.board import covered, project, public_board, seal, unseal
from app.services.agent_team.member import Denied, investigate
from app.services.agent_team.exchange import Peer
from app.services.chat_run_service import ChatRunService
from app.services.chat_tool_runtime import ChatToolStateUnavailable
from app.services.team_budget import MAX_PARALLEL, TeamBudgetExceeded
from app.services.tool_invocation_runtime import InvocationRuntimeError


def failure(reason):
    return dict(status="failed", locators=[], reason=reason)


def _merge_reads(row, refs):
    for ref in refs:
        if ref["kind"] == "workspace_file_read" and ref not in row["locators"]:
            row["locators"].append(ref)


def _read_pages(saved):
    pages = {}
    for key, refs in saved.get("reads", {}).items():
        groups = pages.setdefault(key, {})
        for ref in refs:
            start = ref["line_start"], ref["start_char"]
            end = ref.get("next_line"), ref.get("next_char")
            groups.setdefault((ref["file_id"], ref["revision_id"]), []).append((start, end))
        for group in groups.values():
            group.sort(key=lambda pair: pair[0])
    return pages


def _exchanges(saved, current):
    """按本轮收件者自己的原文区间核对。覆盖不代表在收件之后读取或认同结论。"""
    pages = _read_pages(saved)
    done = [{key: row[key] for key in ("id", "member", "attempt")}
            for row in current if row["status"] == "completed"]
    for msg in saved.get("messages", ()):
        recipient = msg["recipient"]
        key = recipient["id"]
        sender = msg["sender"]
        read = (msg["delivered"] and recipient in done and sender["member"] != recipient["member"]
                and sender["id"] != key and saved.get("readers", {}).get(key) == recipient
                and covered(pages.get(key, {}), msg["locator"]))
        yield dict(round=saved["round"], sender=sender, recipient=recipient,
                   purpose=msg["purpose"], delivered=msg["delivered"],
                   recipient_read=read, peer_read=read and sender in done)


def _settle_verifications(board, saved, current):
    """从密封回执结算核对。历次累计的父级定位不能证明本次成员查读。"""
    addresses = {row["id"]: {k: row[k] for k in ("id", "member", "attempt")} for row in current
                 if row["status"] != "cancelled" and row["reason"] != "access_denied"}
    pages = _read_pages(saved)
    for row, public in zip(board["tasks"], current, strict=True):
        key = public["id"]
        recipient = addresses.get(key)
        pending = []
        for item in row.get("pending_verifications", ()):
            sender = item["sender"]
            if not recipient or sender["id"] not in addresses or item["recipient"]["id"] != key:
                continue
            if (public["status"] == "completed" and sender["member"] != recipient["member"]
                    and item["recipient"]["attempt"] < recipient["attempt"]
                    and saved.get("readers", {}).get(key) == recipient
                    and covered(pages.get(key, {}), item["locator"])):
                row["recheck_read_count"] = row.get("recheck_read_count", 0) + 1
            else:
                pending.append(item)
        row["pending_verifications"] = pending
    if board.get("exchanges"):
        # 撤销或失权后，后续换人也不得重新披露原投递。
        board["exchanges"] = [item for item in board["exchanges"]
                              if not item["delivered"] or (item["sender"]["id"] in addresses
                                                           and item["recipient"]["id"] in addresses)]
    by_id = {public["id"]: row for row, public in zip(board["tasks"], current, strict=True)}
    for msg, result in zip(saved.get("messages", ()), _exchanges(saved, current), strict=True):
        sender, recipient = msg["sender"], msg["recipient"]
        if (msg["purpose"] != "verify" or result["recipient_read"]
                or addresses.get(sender["id"]) != sender or addresses.get(recipient["id"]) != recipient
                or sender["member"] == recipient["member"]):
            continue
        row = by_id[recipient["id"]]
        if msg["delivered"] or row["reason"] == "interrupted":
            row["pending_verifications"].append(dict(round=saved["round"], sender=sender, recipient=recipient,
                                                       delivered=msg["delivered"], locator=msg["locator"]))


def _sync(persistence, board, step, *, resume=False, settle=False):
    with persistence.sessions() as db:
        run = persistence._lock(db)
        progress = json.loads(run.tool_progress_json)
        prior = progress.get("team")
        saved = {"round": step}
        if progress.get("team_round") == step:
            saved = unseal(run.id, progress["team_receipt"])
            if saved["round"] != step:
                raise ChatToolStateUnavailable("团队恢复轮次不匹配")
            if resume:
                # 写入已派发状态后才启动成员。进程丢失时宁可明确重派，也不猜测请求是否送达。
                for row, result in zip(board["tasks"], saved["results"], strict=True):
                    row.update(result)
                    if row["status"] == "running":
                        row.update(status="failed", reason="interrupted")
            for row, public in zip(board["tasks"], prior["tasks"], strict=True):
                if public["status"] == "cancelled":
                    row.update(status="cancelled", reason="cancelled")
                _merge_reads(row, saved.get("reads", {}).get(public["id"], []))
            # 已收消息只表示对方作出了规划决策，不推断查证成功。
            if saved.get("messages"):
                history = [m for m in board.get("exchanges", []) if m["round"] != step]
                board["exchanges"] = history + list(_exchanges(saved, project(board)["tasks"]))
            if settle:
                _settle_verifications(board, saved, project(board)["tasks"])
            board["version"] = prior["version"]
        elif prior and prior["version"] not in {board["version"], board["version"] - 1}:
            raise ChatToolStateUnavailable("团队任务版本已变化")
        public = project(board)
        if public == prior:
            return
        if prior and board["version"] <= prior["version"]:
            board["version"] = public["version"] = prior["version"] + 1
        results = [{key: row[key] for key in ("status", "reason", "locators")} for row in board["tasks"]]
        saved["results"] = results
        progress.update(team=public, team_round=step, team_receipt=seal(run.id, saved))
        run.tool_progress_json = json.dumps(progress)
        ChatRunService(db)._event(run, {"type": "team_board", "team_board": public_board(run)})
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
    finally:
        async with context.persistence.write_lock:
            state["team_peers"][public_id].close()


async def _wave(context, state, board, ready, sync):
    rows = board["tasks"]
    for index in ready:
        rows[index]["status"] = "running"
    await sync()
    public = project(board)["tasks"]
    peers = {public[i]["id"]: Peer({k: public[i][k] for k in ("id", "member", "attempt")})
             for i in ready if rows[i]["status"] == "running"}
    state = {**state, "team_peers": peers}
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
                    previous = row["locators"]
                    row.update(job.result())
                    _merge_reads(row, previous)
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

    async def sync(*, resume=False, settle=False):
        async with persistence.write_lock:
            await asyncio.to_thread(_sync, persistence, board, state["round_index"], resume=resume, settle=settle)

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
                    row.update(status="failed", reason="timeout")
                    continue
                ready.append(index)
                busy.add(row["member"])
                if len(ready) >= min(MAX_PARALLEL, context.service.run_policy.max_parallel_calls):
                    break
        if not ready:
            for row in rows:
                if row["status"] == "queued":
                    row.update(status="blocked", reason="dependency_failed")
            await sync(settle=True)
            break
        await _wave(context, state, board, ready, sync)
    state["execution_elapsed_ms"] += int(1000 * (time.perf_counter() - started))
    # 新定位可以支持下一轮核验，不增加生产性证据或时间额度。
    seen = set(board.get("seen", []))
    observed = {json.dumps(ref, sort_keys=True) for row in rows for ref in row["locators"]}
    board["seen"] = sorted(seen | observed)
    agent["team_state"] = seal(persistence.claim.run_id, board)
    # 下一次规划直接使用最新缺项，不能等父级先做一次决策才刷新。
    from app.services.agent_graph.tool_rounds import update_team_gaps
    update_team_gaps(agent, board, state["sources"])
    return "team_locator" if observed - seen else "none"
