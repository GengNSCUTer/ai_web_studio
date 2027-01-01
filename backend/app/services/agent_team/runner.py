"""父图节点按依赖就绪调度。单成员只占一个槽，接管时保留已完成项。"""

import asyncio
from contextvars import Context
import json
import time

from app.services import agent_plugins
from app.services.agent_team import resources, session, work
from app.services.agent_team.board import (covered, dependency_owners, parent_refs, project, public_board, seal,
                                           unseal, validate_dependencies)
from app.services.agent_team.member import Denied, investigate
from app.services.agent_team.exchange import Peer
from app.services.chat_run_service import ChatRunService
from app.services.chat_tool_runtime import ChatToolStateUnavailable, _same_public_state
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


def _sync(persistence, board, step, previous, capacity, *, resume=False, settle=False):
    with persistence.sessions() as db:
        run = work.lock_run(db, persistence)
        progress = json.loads(run.tool_progress_json)
        prior = progress.get("team")
        saved = {"round": step}
        if progress.get("team_round") == step:
            saved = unseal(run.id, progress["team_receipt"])
            if saved["round"] != step:
                raise ChatToolStateUnavailable("团队恢复轮次不匹配")
            identities = ("id", "member", "attempt", "depends_on")
            proposed = project(board)["tasks"]
            if len(proposed) != len(prior["tasks"]) or any(
                    not _same_public_state(task[key], stored[key])
                    for task, stored in zip(proposed, prior["tasks"]) for key in identities):
                raise ChatToolStateUnavailable("团队成员或尝试归属已变化")
            if resume:
                # 未发出请求或已有完整回执时继续原尝试。只有尚无结果的在途请求需要人工或父级重新判断。
                for row, result, public in zip(board["tasks"], saved["results"], prior["tasks"], strict=True):
                    row.update(result)
                    if row["status"] == "running" and not session.recover(saved, public):
                        row.update(status="failed", reason="interrupted")
                        entry = saved.get("sessions", {}).get(public["id"], {})
                        for item in entry.get("history", ()):
                            row["locators"].extend(ref for ref in item["refs"] if ref not in row["locators"])
            for row, public in zip(board["tasks"], prior["tasks"], strict=True):
                if public["status"] == "cancelled":
                    row.update(status="cancelled", reason="cancelled")
                reads = saved.get("reads", {}).get(public["id"], ())
                if reads and saved.get("readers", {}).get(public["id"]) != {
                        key: public[key] for key in ("id", "member", "attempt")}:
                    raise ChatToolStateUnavailable("团队读页与当前尝试不匹配")
                _merge_reads(row, reads)
            validate_dependencies({row["id"]: row for row in board["tasks"]})
            # 已收消息只表示对方作出了规划决策，不推断查证成功。
            if saved.get("messages"):
                history = [m for m in board.get("exchanges", []) if m["round"] != step]
                board["exchanges"] = history + list(_exchanges(saved, project(board)["tasks"]))
            if settle:
                _settle_verifications(board, saved, project(board)["tasks"])
            board["version"] = prior["version"]
        elif not _same_public_state(prior, previous):
            raise ChatToolStateUnavailable("团队任务版本已变化")
        public = project(board)
        pool = saved.setdefault("work", board.get("work", []))
        changed = work.reconcile(pool, public["tasks"])
        if pool:
            board["work"] = pool
        # 同一批次的接管者可进一步降并发，不能放宽已登记的限制。
        if "parallel" in saved:
            capacity = min(capacity, saved["parallel"])
            changed |= capacity != saved["parallel"]
        saved["parallel"] = capacity
        changed = session.track(saved, public) or changed
        if public == prior:
            # 单项取消先更新公开状态。单独保存由此释放的归属，不额外产生公开版本。
            if changed:
                progress["team_receipt"] = seal(run.id, saved)
                run.tool_progress_json = json.dumps(progress)
                db.commit()
            return capacity
        if prior and board["version"] <= prior["version"]:
            board["version"] = public["version"] = prior["version"] + 1
        results = [{key: row[key] for key in ("status", "reason", "locators", "dependency_owners") if key in row}
                   for row in board["tasks"]]
        saved["results"] = results
        progress.update(team=public, team_round=step, team_receipt=seal(run.id, saved))
        run.tool_progress_json = json.dumps(progress)
        ChatRunService(db)._event(run, {"type": "team_board", "team_board": public_board(run)})
        db.commit()
        return capacity


async def _worker(context, state, row, public_id, refs):
    try:
        with agent_plugins.lifecycle("member_start", "member_finish") as outcome:
            result = await investigate(context, state, row, public_id, refs)
            outcome.status = "completed" if result["status"] == "completed" else "failed"
            return result
    except TeamBudgetExceeded:
        return failure("budget_exhausted")
    except (Denied, InvocationRuntimeError):
        return failure("access_denied")
    except TimeoutError:
        return failure("timeout")
    finally:
        async with context.persistence.write_lock:
            state["team_peers"][public_id].close()


def _claim_ready(rows, by_id, running, capacity, deadline):
    """执行中的成员直到退出才释放槽位，包括正在取消的成员。"""
    free = capacity - len(running)
    busy = {row["member"] for row in running}
    ready = []
    for index, row in enumerate(rows):
        if len(ready) >= free:
            break
        if (row["status"] not in {"queued", "blocked"} or row["member"] in busy
                or row.get("reason") == "dependency_revoked"):
            continue
        if not all(by_id[key]["status"] == "completed" for key in row["depends_on"]):
            continue
        if time.perf_counter() >= deadline:
            row.update(status="failed", reason="timeout")
            continue
        if row["depends_on"]:
            row["dependency_owners"] = dependency_owners(row, by_id)
        row.update(status="running", reason="")
        busy.add(row["member"])
        ready.append(index)
    return ready


async def _schedule(context, state, board, sync, capacity):
    rows = board["tasks"]
    by_id = {row["id"]: row for row in rows}
    # 同一提案内任务和尝试编号固定。只建一次地址表，实际收件资格仍由持锁读取的运行状态决定。
    peers = {row["id"]: Peer({k: row[k] for k in ("id", "member", "attempt")}, accepting=False)
             for row in project(board)["tasks"]}
    state = {**state, "team_peers": peers}
    jobs = {}
    resumed = [i for i, row in enumerate(rows) if row["status"] == "running"]
    try:
        while True:
            ready = resumed[:capacity - len(jobs)]
            del resumed[:len(ready)]
            if not ready:
                ready = _claim_ready(rows, by_id, jobs.values(), capacity, state["budget"].deadline)
            if ready:
                # 派发前落盘并合并外部取消。恢复中的成员沿用原尝试和账本。
                await sync()
                for index in ready:
                    row = rows[index]
                    if row["status"] != "running":
                        continue
                    # 接管后并发可能收窄。尚未获槽的 running 任务不能收件或成为等待目标。
                    peers[f"T{index + 1}"].accepting = True
                    # 有依赖的重查不沿用自己上次基于旧上游产生的线索。
                    refs = list(row["locators"]) if row["depends_on"] else parent_refs(row)
                    for key in row["depends_on"]:
                        refs.extend(by_id[key]["locators"])
                    # 清空继承的 LangGraph 配置、父 Task 回执和持久化 ContextVar。
                    job = asyncio.create_task(_worker(context, state, row, f"T{index + 1}", refs),
                                              context=agent_plugins.bind_member(Context()))
                    jobs[job] = row
            elif not jobs:
                for row in rows:
                    if row["status"] == "queued":
                        row.update(status="blocked", reason="dependency_failed")
                validate_dependencies(by_id)
                await sync(settle=True)
                return
            for job, row in jobs.items():
                if row["status"] == "cancelled" and not job.cancelling():
                    job.cancel()
            if ready and len(jobs) < capacity:
                # 提交时可能已有候选被取消，立即检查能否补位。
                continue
            done, _ = await asyncio.wait(jobs, timeout=0.5, return_when=asyncio.FIRST_COMPLETED)
            for job in done:
                row = jobs.pop(job)
                if row["status"] != "cancelled":
                    row.update(job.result())
            # 先确认完成与取消的竞态，再让下游任务消费结果。
            await sync()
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
    previous = project(unseal(persistence.claim.run_id, agent["team_state"])) if "team_state" in agent else None
    if not agent_plugins.restrict("team", True, status="dispatch"):
        raise agent_plugins.AgentPolicyError("生命周期策略拒绝协作派发")
    requested = {key for row in board["tasks"] if row["status"] in {"queued", "blocked", "running"}
                 for key in row.get("resources", ())}
    if requested and not requested <= resources.readers(context).keys():
        raise agent_plugins.AgentPolicyError("协作资源授权已变化")

    limit = agent_plugins.restrict("team_parallel", min(MAX_PARALLEL, context.service.run_policy.max_parallel_calls))

    async def sync(*, resume=False, settle=False):
        async with persistence.write_lock:
            return await asyncio.to_thread(_sync, persistence, board, state["round_index"], previous, limit,
                                           resume=resume, settle=settle)

    started = time.perf_counter()
    capacity = await sync(resume=True)
    await _schedule(context, state, board, sync, capacity)
    rows = board["tasks"]
    state["execution_elapsed_ms"] += int(1000 * (time.perf_counter() - started))
    # 新定位可以支持下一轮核验，不增加生产性证据或时间额度。
    seen = set(board.get("seen", []))
    observed = {json.dumps(ref, sort_keys=True) for row in rows for ref in row["locators"]}
    board["seen"] = sorted(seen | observed)
    await resources.review(context, board)
    agent["team_state"] = seal(persistence.claim.run_id, board)
    # 下一次规划直接使用最新缺项，不能等父级先做一次决策才刷新。
    from app.services.agent_graph.tool_rounds import update_team_gaps
    update_team_gaps(agent, board, state["sources"])
    return "team_locator" if observed - seen else "none"
