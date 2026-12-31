"""父 ChatRun 的只读分析分支。所有状态更新先锁父记录，已领取的子请求不重发。"""

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta
import os
from types import SimpleNamespace

from fastapi import HTTPException
from sqlalchemy import func, select

from app.core.config import settings
from app.models.chat_run import ChatBranch, ChatRun
from app.models.conversation import Conversation
from app.models.message import Message
from app.models.project import Project
from app.models.project_file import ProjectFile
from app.services.chat_agent_wait import ChatAgentWait, wait_metadata
from app.services.chat_run_service import ChatLeaseLost, ChatRunService
from app.services.personal_tasks import owner_id
from app.services.resource_quota_service import quota_lock
from app.services.runtime_lease import aware, owns_live_lease, utcnow, watch_lease

REQUESTS = 12
TOOLS = 12
# 父任务首次审核前不得让规划、改写或摘录占用生成和审核额度。
FINAL_REQUESTS = 2
MAX_SECONDS = 60
FINAL_SECONDS = 30
LIVE = ('queued', 'running')


class BranchBudgetExceeded(Exception):
    code = 'branch_budget_exhausted'


def enabled(uid):
    return bool(uid and uid == owner_id() and os.getenv('AIWS_PARALLEL_ANALYSIS') == '1')


def remaining(run):
    return dict(requests=max(0, REQUESTS - run.branch_requests - FINAL_REQUESTS),
                tools=max(0, TOOLS - run.branch_tools))


def _charge(run, *, requests=0, tools=0, final=False):
    if run.branch_requests is None:
        return
    if (min(requests, tools) < 0 or not run.deadline_at or aware(run.deadline_at) <= utcnow()
            or run.branch_requests + requests > REQUESTS - (0 if final else FINAL_REQUESTS) or run.branch_tools + tools > TOOLS):
        raise BranchBudgetExceeded()
    run.branch_requests += requests
    run.branch_tools += tools


def reserve(db, run_id, *, requests=0, tools=0):
    """由父运行对应的短事务调用，和规划、工具持久化一起提交。"""
    from app.services.chat_tool_runtime import current_tool_persistence
    run = db.scalar(select(ChatRun).where(ChatRun.id == run_id, ChatRun.branch_requests.is_not(None))
                    .with_for_update())
    if not run:
        return
    claim = getattr(current_tool_persistence.get(), 'claim', None)
    if (run.status != 'running' or not claim or claim.run_id != run.id
            or not owns_live_lease(run, owner=claim.owner, version=claim.version)):
        raise ChatLeaseLost()
    _charge(run, requests=requests, tools=tools, final=run.phase in ('generate', 'review'))


def _scope(db, run):
    return bool(run.project_id and db.scalar(select(Conversation.id).join(Project, Project.id == Conversation.project_id)
        .join(Message, Message.conversation_id == Conversation.id).where(Conversation.id == run.conversation_id,
            Project.id == run.project_id, Project.user_id == run.user_id, Conversation.user_id == run.user_id,
            Message.id == run.assistant_message_id, Message.generation_id == run.generation_id)))


def _ordered(db, run):
    return db.scalars(select(ChatBranch).where(ChatBranch.run_id == run.id).order_by(ChatBranch.position)).all()


def _capacity():
    return min(settings.chat_worker_concurrency - 1, settings.chat_run_global_concurrency - 1,
               settings.user_chat_concurrency)


def prepare_branches(db, run, context, claim):
    if run.branch_requests is None or not enabled(run.user_id):
        return False
    from app.services import branch_analysis
    service = ChatRunService(db)
    parent = service._locked_claim(claim)
    if not parent:
        raise ChatLeaseLost()
    if not _scope(db, parent):
        raise ChatLeaseLost()
    rows = _ordered(db, parent)
    if rows:
        results = [(row.payload, row.result) for row in rows if row.status == 'succeeded' and row.result
                   and branch_analysis.visible(db, parent, row.payload, result=row.result)]
        if results:
            branch_analysis.merge(db, parent, context, results)
        db.commit()
        return False
    size = min(3, remaining(parent)['requests'])
    if (size < 2 or _capacity() < 1 or context.verified_file_edit_answer is not None
            or aware(parent.deadline_at) <= utcnow() + timedelta(seconds=FINAL_SECONDS)):
        db.commit()
        return False
    inputs = branch_analysis.select_inputs(db, parent, context)[:size]
    if len(inputs) < 2:
        db.commit()
        return False
    stamp = utcnow()
    rows = [ChatBranch(run_id=parent.id, position=i, payload=payload, created_at=stamp)
            for i, payload in enumerate(inputs, 1)]
    db.add_all(rows)
    db.flush()
    refs = [dict(kind='branch', id=row.id) for row in rows]
    if not service.park_for_tools(claim, ChatAgentWait(-1, refs, [])):
        raise ChatLeaseLost()
    return True


def _stop(row, status, code, now):
    row.status, row.error_code, row.finished_at = status, code, now
    row.lease_owner = row.lease_expires_at = None


def cancel_submissions(db, run):
    from app.models.plugin import SandboxJob
    from app.services.chat_tool_operations import operations
    from app.services.sandbox_service import SandboxService
    from app.services.tools.sandbox_keys import SANDBOX_EXECUTE
    ids = {op.business_receipt.get('id') for op in operations(run) if op.tool_key == SANDBOX_EXECUTE
           and op.business_receipt and op.business_receipt.get('kind') == 'sandbox'}
    if ids:
        service = SandboxService(db)
        for job in db.scalars(select(SandboxJob).where(SandboxJob.id.in_(ids), SandboxJob.user_id == run.user_id,
                SandboxJob.project_id == run.project_id).order_by(SandboxJob.id).with_for_update()
                .execution_options(populate_existing=True)):
            service.cancel_locked(job)


def cancel_children(db, run, status):
    rows = _ordered(db, run)
    changed = False
    for row in rows:
        if row.status in LIVE:
            _stop(row, 'expired' if status == 'expired' else 'cancelled', 'parent_' + status, utcnow())
            changed = True
    if changed:
        ChatRunService(db).progress(run, waits=[dict(kind='branch', id=row.id, status=row.status) for row in rows])


def _end(run, row):
    return min(aware(run.deadline_at) - timedelta(seconds=FINAL_SECONDS),
               aware(row.created_at) + timedelta(seconds=MAX_SECONDS))


def wait_state(db, run, key, now):
    row = db.get(ChatBranch, key)
    if not row or row.run_id != run.id:
        return 'unavailable'
    if row.status in LIVE:
        if not enabled(run.user_id) or not _scope(db, run) or _capacity() < 1:
            _stop(row, 'cancelled', 'branch_disabled', now)
        elif now >= _end(run, row) or row.lease_expires_at and now >= aware(row.lease_expires_at):
            _stop(row, 'expired', 'branch_timeout', now)
    return row.status


def occupancy(db, now):
    """在现有全局领取锁内用一次查询统计运行中的父子。等待中的父不占槽。"""
    live = select(ChatRun.user_id).where(ChatRun.status.in_(('running', 'cancel_requested'))).union_all(
        select(ChatRun.user_id).join(ChatBranch).where(ChatBranch.status == 'running',
                                                    ChatBranch.lease_expires_at > now)).subquery()
    return dict(db.execute(select(live.c.user_id, func.count()).group_by(live.c.user_id)).all())


@dataclass(frozen=True)
class BranchClaim:
    run_id: str
    branch_id: str
    owner: str
    version: int
    payload: dict
    expires: datetime


def claim_next(db, owner):
    uid = owner_id()
    if not enabled(uid) or _capacity() < 1:
        return None
    # 父锁与生成、取消、补偿路径同序。全局锁与聊天领取共享，查询和写入在一个事务内。
    run = db.scalar(select(ChatRun).join(ChatBranch).where(ChatRun.status == 'waiting_tool',
        ChatRun.user_id == uid, ChatRun.branch_requests.is_not(None), ChatBranch.status == 'queued')
        .order_by(ChatBranch.created_at, ChatBranch.position).with_for_update(of=ChatRun, skip_locked=True).limit(1))
    if not run:
        return None
    service = ChatRunService(db)
    waiting = wait_metadata(run)
    if service._reject_old_runtime(run):
        return None
    quota_lock(db, '__chat_claim_global__')
    now = utcnow()
    refs = {ref['id'] for ref in waiting['refs'] if ref['kind'] == 'branch'}
    row = next((b for b in _ordered(db, run) if b.id in refs and b.status == 'queued'), None)
    if not row:
        return None
    if now >= _end(run, row) or not _scope(db, run):
        service.resume_waiting(run, now=now, waiting=waiting)
        return None
    slots = occupancy(db, now)
    if (sum(slots.values()) >= settings.chat_run_global_concurrency - 1
            or slots.get(uid, 0) >= settings.user_chat_concurrency):
        return None
    if not remaining(run)['requests']:
        # 旧版本可能已排入超出可用额度的摘录。释放等待，让父任务继续收口。
        _stop(row, 'cancelled', 'branch_budget_exhausted', now)
        db.flush()
        service.resume_waiting(run, now=now, waiting=waiting)
        return None
    _charge(run, requests=1)
    row.status, row.lease_owner, row.lease_version = 'running', owner, row.lease_version + 1
    row.lease_expires_at = _end(run, row)
    db.flush()
    service.resume_waiting(run, now=now, waiting=waiting)
    return BranchClaim(run.id, row.id, owner, row.lease_version, row.payload, row.lease_expires_at)


def _current(db, claim):
    run = db.scalar(select(ChatRun).where(ChatRun.id == claim.run_id, ChatRun.status == 'waiting_tool')
                    .with_for_update().execution_options(populate_existing=True))
    if not run:
        return None
    row = db.get(ChatBranch, claim.branch_id, populate_existing=True)
    if not row or row.run_id != run.id or row.status != 'running' or row.payload != claim.payload:
        return None
    if not owns_live_lease(row, owner=claim.owner, version=claim.version) or not enabled(run.user_id) or not _scope(db, run):
        ChatRunService(db).resume_waiting(run, now=utcnow(), waiting=wait_metadata(run))
        return None
    return run, row


def _live(db, claim):
    return bool(_current(db, claim))


def finish(db, claim, *, result=None, error=None):
    current = _current(db, claim)
    if not current:
        return False
    run, row = current
    if not error:
        from app.services import branch_analysis
        if not isinstance(result, dict) or not branch_analysis.visible(db, run, row.payload, result=result):
            error = 'source_unavailable'
        else:
            row.result = {key: result[key] for key in ('label', 'quote', 'conclusion')}
            for key in ('estimated_input_tokens', 'estimated_output_tokens'):
                if type(result.get(key)) is int and result[key] >= 0:
                    row.result[key] = result[key]
    now = utcnow()
    if now >= _end(run, row) or not owns_live_lease(row, owner=claim.owner, version=claim.version, now=now):
        row.result = None
        ChatRunService(db).resume_waiting(run, now=now, waiting=wait_metadata(run))
        return False
    _stop(row, 'failed' if error else 'succeeded', error, now)
    db.flush()
    ChatRunService(db).resume_waiting(run, now=now, waiting=wait_metadata(run))
    return True


async def run_once(sessions, owner, provider_factory):
    if not enabled(owner_id()):
        return False
    from app.services import branch_analysis
    from app.services.chat_provider_service import bounded_requests

    def call(operation, *args, **kwargs):
        with sessions.begin() as db:
            return operation(db, *args, **kwargs)

    claim = await asyncio.to_thread(call, claim_next, owner)
    if not claim:
        return False
    if not await asyncio.to_thread(call, _live, claim):
        return True
    # 核验来源可能耗时，发送前再次确认原租约。子运行没有工具、流式生成或重试入口。
    sent = False

    async def complete_chat(**options):
        nonlocal sent
        if sent or 'tools' in options:
            raise branch_analysis.BranchUnavailable('branch_request_denied')
        sent = True
        if not await asyncio.to_thread(call, _live, claim):
            raise branch_analysis.BranchUnavailable('branch_interrupted')
        return await provider_factory().complete_chat(**options)

    provider = SimpleNamespace(complete_chat=complete_chat)
    stop = asyncio.Event()
    token = bounded_requests.set(True)
    try:
        task = asyncio.create_task(branch_analysis.analyze(sessions, claim.run_id, claim.payload, provider))
        guard = asyncio.create_task(watch_lease(stop, interval=1,
            renew=lambda: call(_live, claim), lost=task.cancel))
        try:
            value = await asyncio.wait_for(task, timeout=max(0, (claim.expires - utcnow()).total_seconds()))
        finally:
            stop.set()
            await guard
    except asyncio.CancelledError:
        await asyncio.to_thread(call, finish, claim, error='branch_interrupted')
        if asyncio.current_task().cancelling():
            raise
    except branch_analysis.BranchUnavailable as exc:
        await asyncio.to_thread(call, finish, claim, error=exc.code)
    except Exception:
        await asyncio.to_thread(call, finish, claim, error='branch_failed')
    else:
        await asyncio.to_thread(call, finish, claim, result=value)
    finally:
        bounded_requests.reset(token)
    return True


def detail(db, run):
    from app.services.personal_threads import safe_summary
    parallel = run.branch_requests is not None
    if parallel and (not _scope(db, run) or owner_id() != run.user_id):
        raise HTTPException(404, '分析记录不存在')
    items = []
    if parallel:
        from app.services import branch_analysis
        for row in _ordered(db, run):
            payload = row.payload
            item = dict(id=row.id, status=row.status, error_code=row.error_code)
            if ((row.status != 'succeeded' or row.result)
                    and branch_analysis.visible(db, run, payload, result=row.result)):
                item.update({key: payload[key] for key in ('kind', 'file_id', 'job_id', 'revision_id', 'release_id', 'artifact_count')
                             if payload.get(key)})
                item['label'] = safe_summary(payload['label'])[:120]
                if item.get('file_id'):
                    name = db.scalar(select(ProjectFile.file_name).filter_by(id=item['file_id'], user_id=run.user_id,
                                                                            project_id=run.project_id))
                    item['source_name'] = safe_summary(name or '')[:200]
                if row.result:
                    for key in ('conclusion', 'quote'):
                        item[key] = safe_summary(row.result[key])[:1000]
                    for key in ('estimated_input_tokens', 'estimated_output_tokens'):
                        item[key] = row.result.get(key)
            else:
                item.update(kind='unavailable', label='来源已不可用', error_code='source_unavailable')
            items.append(item)
    return dict(parallel_analysis=parallel, items=items, budget=dict(requests_used=run.branch_requests or 0,
        requests_limit=REQUESTS, tools_used=run.branch_tools or 0, tools_limit=TOOLS, deadline_at=run.deadline_at))
