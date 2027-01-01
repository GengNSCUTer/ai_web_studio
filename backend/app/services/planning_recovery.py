"""Auto 规划退避的持久化边界。调用方在 ChatRun 行锁内读写，等待期间不持有连接。"""

from datetime import datetime, timedelta
import hmac
import json

from sqlalchemy import select

from app.models.chat_run import ChatRunEvent
from app.services.chat_tool_runtime import ChatToolStateUnavailable, _same_public_state
from app.services.runtime_lease import aware, utcnow
from app.services.secret_service import SecretService
from app.services.tools.schemas import tool_execution_snapshot


def _reject():
    raise ChatToolStateUnavailable("规划补试回执、检查点或请求范围已变化，无法安全继续。")


def _checkpoint(db, chat, round_index):
    from app.services.agent_graph import checkpoint_layout
    from app.services.agent_graph.agent_graph import checkpoint_snapshot
    saved = checkpoint_snapshot(db, f"chat-run:{chat.id}")
    if not saved:
        return None
    return checkpoint_layout.planning_id(saved, round_index)


def _identity(store, chat, receipt, request, disclosures):
    # 同一轮的模型端点、上下文或工具定义可能变化。复用受保护参数的带密钥比对，
    # 不存储完整请求、响应、地址或 API 密钥。
    return store._argument_hash(SecretService(), {
        "planning_retry": receipt, "run": chat.id, "generation": chat.generation_id,
        "deadline": aware(chat.deadline_at).isoformat(), "request": request,
        "tools": [tool_execution_snapshot(item) for item in disclosures],
        "balance": store._remaining(chat) if store.shared_budget else None,
    })


def schedule(store, db, chat, state, round_index, delay, charge, maximum, disclosures, request, wall_ms):
    receipt = dict(status="scheduled", round=round_index, lease=store.claim.version,
                   due_at=(utcnow() + timedelta(seconds=delay)).isoformat(),
                   charge=charge, maximum=maximum, total=state["planning_tokens"], wall_ms=wall_ms)
    if (request and store.policy and store.policy["mode"] == "auto"
            and json.loads(chat.request_json)["payload"].get("tool_run_mode") == "auto"
            and state.get("plan_repair", {}).get("round") != round_index):
        receipt["checkpoint"] = _checkpoint(db, chat, round_index)
    receipt["identity"] = _identity(store, chat, receipt, request, disclosures)
    state["planning_retry"] = receipt


def recover(store, db, chat, progress, state, next_node):
    if store.claim.version > 1 and (not state or next_node == "plan"):
        # 历史任务可能缺少部分或整份进度。重试事件可阻止误发，不能用来重建预扣授权。
        events = db.scalars(select(ChatRunEvent.event_json).where(ChatRunEvent.run_id == chat.id,
                            ChatRunEvent.event_json.contains("provider_retry")))
        for event in map(json.loads, events):
            if (event.get("type") == "provider_retry" and event.get("stage") == "planning"
                    and (not state or event.get("round") == state["round_index"])
                    and progress.get("planning_busy_round") != event.get("round")):
                _reject()
    if "planning_busy_pending" not in progress:
        if progress.get("planning_retry", {}).get("status") == "scheduled":
            _reject()
        return None
    item = progress.get("planning_retry")
    if (not state or next_node != "plan" or not item or item.get("status") != "scheduled"
            or not item.get("checkpoint") or item["checkpoint"] != _checkpoint(db, chat, state["round_index"])
            or json.loads(chat.request_json)["payload"].get("tool_run_mode") != "auto"
            or state["budget"].policy.mode != "auto" or state["budget"].planning_rounds_used != state["round_index"]
            or item["round"] != state["round_index"] or progress.get("planning_busy_round") != item["round"]
            or item["lease"] != progress["planning_busy_pending"] or not 0 < item["lease"] < store.claim.version
            or item["total"] != progress.get("planning_tokens") or item["total"] > item["maximum"]
            or not 0 <= delay_left(item) <= 10 or item["charge"] <= 0
            or item["total"] != state["agent_state"]["planning_tokens"] + 2 * item["charge"]
            or progress.get("plan_repair", {}).get("round") == item["round"]):
        _reject()
    return item


def delay_left(item):
    return max(0, (datetime.fromisoformat(item["due_at"]) - utcnow()).total_seconds())


def start(store, db, chat, state, round_index, total, disclosures, request):
    receipt = state.get("planning_retry", {})
    if (receipt.get("status") != "scheduled" or receipt.get("round") != round_index
            or state.get("planning_busy_round") != round_index or state.get("planning_tokens") != total
            or receipt["total"] != total or receipt["lease"] != state.pop("planning_busy_pending", None)
            or delay_left(receipt) > 0):
        _reject()
    if receipt["lease"] != store.claim.version:
        if (not _same_public_state(store.pending_retry, receipt)
                or receipt["checkpoint"] != _checkpoint(db, chat, round_index)):
            _reject()
        if store.parallel:
            from app.services.branch_analysis import verify_parent
            verify_parent(db, chat)
    identity = receipt.pop("identity")
    if not hmac.compare_digest(identity, _identity(store, chat, receipt, request, disclosures)):
        _reject()
    # 即使此后连接断开，也不能推断请求未送达。
    state["planning_retry"] = dict(status="started", round=round_index, lease=store.claim.version)
    store.pending_retry = None


def stalled_attempts(db, run, attempts):
    """只在接管时对账。同一工具及参数换调用 ID 或反复读取同一检查点不算新进展。"""
    try:
        return _count_stalls(db, run, attempts)
    except (ValueError, KeyError, TypeError, AttributeError, IndexError, OverflowError):
        # 旧格式或损坏数据不授予额外次数。数据库错误仍由调用方回滚。
        return attempts


def _count_stalls(db, run, attempts):
    from app.services.agent_graph.agent_graph import checkpoint_values
    from app.services.chat_tool_runtime import CHECKPOINT_SCHEMA
    from app.services.tools.schemas import ToolTraceEvent

    progress = json.loads(run.tool_progress_json or "{}")
    reads = progress.get("read_attempts", {})
    if not reads and "team_receipt" not in progress:
        return attempts
    prior = progress.get("worker_progress", {})
    if prior and (type(prior.get("attempt")) is not int or not 0 < prior["attempt"] < attempts
                  or not isinstance(prior.get("reads"), list) or not prior["reads"]):
        return attempts
    seen = set(prior.get("reads", ()))
    state = checkpoint_values(db, f"chat-run:{run.id}")
    if not state or state.get("checkpoint_schema") != CHECKPOINT_SCHEMA or state.get("policy", {}).get("mode") != "auto":
        return attempts
    # 只有同时具备已预扣的真实调用、成功回执及可用于提示的质量判定，才抵扣此前停滞次数。
    charged = {key.partition(":")[2] for key, count in reads.items() if type(count) is int and count > 0}
    confirmed = set()
    for event in state.get("events", ()):
        if not isinstance(event, ToolTraceEvent) or event.type != "tool_workflow_step_outcome":
            continue
        step = event.payload
        fingerprint = step.get("call_fingerprint")
        if (fingerprint and step.get("execution_status") == "succeeded" and step.get("quality_status") == "valid"
                and step.get("prompt_eligible") is True and f"{step.get('call_id')}:{fingerprint}" in charged):
            confirmed.add(fingerprint)
    if not seen.issubset(confirmed):
        return attempts
    parent = attempts - prior.get("attempt", 0)
    if confirmed - seen:
        progress["worker_progress"] = dict(attempt=attempts, reads=sorted(seen | confirmed))
        parent = 0
    member = _team_stalls(db, run, attempts, progress, state) if "team_receipt" in progress else attempts
    if not parent or not member:
        run.tool_progress_json = json.dumps(progress)
    return min(parent, member)


def _team_stalls(db, run, attempts, progress, state):
    """不同成员跨尝试读取同一页只抵扣一次。按当前回执核验，不解包成员图或工具正文。"""
    from app.services import team_budget
    from app.services.agent_team.access import verify_locators
    from app.services.agent_team.board import add_locator_page, covered, locator_pages, seal, unseal
    from app.services.tools.catalog import ToolCatalog

    if not team_budget.enabled(run):
        return attempts
    saved = unseal(run.id, progress["team_receipt"])
    if saved["round"] != progress["team_round"] or saved["round"] > state["round_index"]:
        return attempts
    history = unseal(run.id, progress["team_worker_progress"]) if "team_worker_progress" in progress else None
    last, seen = (history["attempt"], history["pages"]) if history else (0, [])
    if type(last) is not int or not 0 <= last < attempts or (last and not seen):
        return attempts
    current = [{key: row[key] for key in ("id", "member", "attempt")} for row in progress["team"]["tasks"]
               if row["status"] in {"running", "completed"}]
    used = progress["team_budget"]["used"]["tools"]
    pages = locator_pages(seen)
    fresh = []
    for item in saved.get("worker_reads", ()):
        ref = item["page"]
        if (item["lease"] == run.lease_version and item["reader"] in current
                and type(used) is int and 0 < item["debit"] <= used and not covered(pages, ref)):
            fresh.append(ref)
            add_locator_page(pages, ref)
    if not fresh:
        return attempts - last
    if state["round_index"] != saved["round"] or not state["agent_state"].get("team_proposal"):
        return attempts - last
    catalog = ToolCatalog(db=db, user_id=run.user_id, project_id=run.project_id)
    verify_locators(db, run, catalog, fresh, None)
    progress["team_worker_progress"] = seal(run.id, dict(attempt=attempts, pages=seen + fresh))
    return 0
