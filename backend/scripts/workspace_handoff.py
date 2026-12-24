"""本人旧计划交接。默认只读，--apply 转工作区，--rollback 安全交还旧调度器。"""

import argparse
from collections import Counter, defaultdict
import json

from fastapi import HTTPException
from sqlalchemy import func, select, text
from sqlalchemy.orm import load_only

from app.core.config import settings
from app.core.database import SessionLocal, engine
from app.core.migrations import require_current_schema
from app.models.agent_runtime import AgentApproval, AgentRun, FileRevision
from app.models.chat_run import ChatRun
from app.models.conversation import Conversation
from app.models.personal import (ACTIVE, PersonalGrant, PersonalHandoff, PersonalInbox, PersonalRun,
                                 PersonalTask, PersonalThreadLink)
from app.models.plugin import SandboxJob
from app.models.project import Project
from app.models.project_file import ProjectFile
from app.models.user import User
from app.models.user_setting import UserSetting
from app.schemas.schedule import Draft
from app.services.chat_run_service import ACTIVE as CHAT_ACTIVE
from app.services.personal_tasks import changed, now, owner_id, utc
from app.services.personal_tools import check_enabled, validate_resources
from app.services.schedule_calendar import occurrence
from app.services.schedule_service import check_scope


def _scope(task):
    # 原始范围留在数据库。输出只含行标识、计数、时刻和预定义原因。
    values = {name: getattr(task, name) for name in ('key', 'title', 'goal', 'project_id', 'file_ids',
        'report_file_id', 'schedule', 'at', 'timezone', 'notify_feishu', 'urls')}
    values['once_at'] = utc(task.once_at).isoformat() if task.once_at else None
    return values


def _inventory(db, uid, stamp):
    counts, latest, runs = defaultdict(Counter), {}, {}
    def tick(key, instant):
        if instant and (key not in latest or utc(instant) > latest[key]):
            latest[key] = utc(instant)

    for rid, key, status, instant in db.execute(select(PersonalRun.id, PersonalRun.task_id,
            PersonalRun.status, PersonalRun.scheduled_at).where(PersonalRun.user_id == uid)):
        runs[rid] = key
        counts[key]['personal_runs'] += 1
        if status in ACTIVE:
            counts[key]['in_flight'] += 1
        tick(key, instant)
    for key, status, instant in db.execute(select(ChatRun.schedule_id, ChatRun.status, ChatRun.scheduled_at)
            .where(ChatRun.user_id == uid, ChatRun.schedule_id.is_not(None))):
        counts[key]['workspace_runs'] += 1
        if status in CHAT_ACTIVE:
            counts[key]['in_flight'] += 1
        tick(key, instant)
    for key, rid, status in db.execute(select(PersonalInbox.task_id, PersonalInbox.run_id, PersonalInbox.status)
            .where(PersonalInbox.user_id == uid)):
        counts[key]['inbox'] += 1
        if runs.get(rid) != key:
            counts[key]['broken_reference'] += 1
        if status == 'pending':
            counts[key]['pending'] += 1
        if status in {'queued', 'sending', 'unknown', 'failed', 'blocked', 'unconfigured'}:
            counts[key]['unconfirmed_delivery'] += 1
    for key, expires, revoked, used, limit in db.execute(select(PersonalGrant.task_id, PersonalGrant.expires_at,
            PersonalGrant.revoked_at, PersonalGrant.used, PersonalGrant.max_uses).where(PersonalGrant.user_id == uid)):
        counts[key]['grants'] += 1
        if not revoked and utc(expires) > stamp and limit > used:
            counts[key]['grant_remaining'] += limit - used
    # 计划报告对应的审批可能晚于 ChatRun 结束，不能仅以运行终态判定已收口。
    for key in db.scalars(select(ChatRun.schedule_id).join(AgentRun,
            AgentRun.assistant_message_id == ChatRun.assistant_message_id).join(AgentApproval,
            AgentApproval.run_id == AgentRun.id).where(ChatRun.user_id == uid, AgentRun.user_id == uid,
            AgentApproval.user_id == uid, ChatRun.schedule_id.is_not(None), AgentApproval.status == 'pending')):
        counts[key]['pending'] += 1
    # 按原任务的目标文件和用户核实修订关联，不把工具正文或参数带出数据库。
    calls = func.json_each(PersonalRun.calls).table_valued('key', 'value', joins_implicitly=True)
    def field(*path):
        if db.get_bind().dialect.name == 'postgresql':
            return func.json_extract_path_text(calls.c.value, *path)
        return func.json_extract(calls.c.value, '$.' + '.'.join(path))
    valid = select(FileRevision.id).join(ProjectFile, ProjectFile.id == FileRevision.project_file_id).where(
        FileRevision.id == field('result', 'data', 'revision_id'), ProjectFile.id == PersonalTask.report_file_id,
        ProjectFile.id == field('result', 'data', 'file_id'), ProjectFile.project_id == PersonalTask.project_id,
        ProjectFile.user_id == uid).correlate(PersonalTask, calls).exists()
    for key, present in db.execute(select(PersonalTask.id, valid).select_from(PersonalRun, PersonalTask, calls).where(
            PersonalRun.user_id == uid, PersonalTask.user_id == uid, PersonalTask.id == PersonalRun.task_id,
            field('group') == 'studio_document', field('action') == 'update_report', field('result', 'status') == 'ok')):
        counts[key]['report_references'] += 1
        if not present:
            counts[key]['broken_reference'] += 1
    job_id = func.coalesce(field('result', 'data', 'job_id'), field('preview', 'job_id'))
    jobs = select(PersonalRun.task_id, PersonalRun.id, PersonalTask.project_id, job_id).select_from(PersonalRun, PersonalTask, calls).where(
        PersonalRun.user_id == uid, PersonalTask.user_id == uid, PersonalTask.id == PersonalRun.task_id,
        field('group') == 'studio_sandbox', job_id.is_not(None)).distinct()
    _sandbox(db, uid, counts, runs, set(db.execute(jobs)))
    _attachments(db, uid, counts)
    return counts, latest


def _sandbox(db, uid, counts, runs, references):
    from app.services.sandbox_service import SandboxService, TERMINAL
    service = SandboxService(db)
    for job in db.scalars(select(SandboxJob).where(SandboxJob.user_id == uid,
            SandboxJob.plan_json.contains('"personal"')).execution_options(yield_per=50)):
        binding = json.loads(job.plan_json).get('personal') or {}
        rid = binding.get('run_id')
        if rid not in runs:
            continue
        key = runs[rid]
        ref = key, rid, job.project_id, job.id
        if ref not in references:
            counts[key]['broken_reference'] += 1
        references.discard(ref)
        if job.status not in TERMINAL:
            counts[key]['sandbox_in_flight'] += 1
        for index, _ in enumerate(json.loads(job.result_json or '{}').get('artifacts', [])):
            counts[key]['artifacts'] += 1
            counts[key]['sandbox_artifacts'] += 1
            try:
                service.artifact(job, index)
            except (ValueError, KeyError, TypeError, OSError):
                counts[key]['broken_reference'] += 1
    for key, *_ in references:
        counts[key]['broken_reference'] += 1


def _attachments(db, uid, counts):
    from app.services.agent_artifact_store import AgentArtifactStore
    from app.services.artifact_delivery_service import artifact_payload, private_artifact
    store = AgentArtifactStore(db)
    chats = select(ChatRun).options(load_only(ChatRun.id, ChatRun.user_id, ChatRun.project_id,
        ChatRun.schedule_id, ChatRun.assistant_message_id)).where(ChatRun.user_id == uid,
        ChatRun.schedule_id.is_not(None)).execution_options(yield_per=100)
    for chat in db.scalars(chats):
        stats = counts[chat.schedule_id]
        targets = set(db.scalars(select(AgentApproval.target_id).join(AgentRun, AgentRun.id == AgentApproval.run_id)
            .where(AgentRun.user_id == uid, AgentApproval.user_id == uid,
                   AgentRun.assistant_message_id == chat.assistant_message_id,
                   AgentApproval.action == 'workspace.files.apply_edit')))
        for item in store.for_run(chat, kind='rendered_file'):
            stats['artifacts'] += 1
            stats['chat_attachments'] += 1
            targets.discard(item.id)
            try:
                source = private_artifact(db, uid, item.id)
                if not source or source.chat_run_id != chat.id:
                    raise ValueError()
                artifact_payload(source)
            except (ValueError, KeyError, TypeError, OSError):
                stats['broken_reference'] += 1
        if targets:
            stats['broken_reference'] += len(targets)


def _calendar(task, latest, stamp):
    next_at = utc(task.next_run_at) if task.next_run_at else None
    if task.schedule == 'manual':
        if next_at:
            raise ValueError('manual')
        return None
    if not next_at:
        if task.schedule == 'once' and latest == utc(task.once_at):
            return None
        raise ValueError('missing')
    if occurrence(task, next_at, -1) != next_at:
        raise ValueError('off calendar')
    # 两个执行器各自有唯一键。即使原游标滞后，也不得重新领取任何一端已消费的时刻。
    if latest and latest >= next_at:
        if latest > stamp or occurrence(task, latest, -1) != latest:
            raise ValueError('invalid history')
        return None if task.schedule == 'once' else occurrence(task, latest, 1)
    return next_at


def _inspect(db, task, link, counts, latest, stamp, reverse):
    reasons = [key for key in ('in_flight', 'sandbox_in_flight', 'grant_remaining', 'pending',
               'unconfirmed_delivery', 'broken_reference') if counts[key]]
    if task.scheduler not in {'legacy', 'workspace'}:
        reasons.append('invalid_binding')
    if task.status not in ('active', 'paused'):
        reasons.append('inactive')
    if task.thread_id:
        reasons.append('thread')
    if task.notify_feishu:
        reasons.append('notification')
    if task.urls or task.public_query:
        reasons.append('external_sources')
    if task.source_conversation_id or task.weekday is not None:
        reasons.append('unsupported_scope')
    if link:
        if (link.user_id != task.user_id or link.original_scope != _scope(task)
                or bool(link.returned_at) != (task.scheduler == 'legacy')):
            reasons.append('scope_changed')
        if not db.scalar(select(Conversation.id).where(Conversation.id == link.conversation_id,
                Conversation.user_id == task.user_id, Conversation.project_id == task.project_id)):
            reasons.append('conversation_missing')
    if task.scheduler == 'legacy' and (task.conversation_id or task.delivery):
        reasons.append('invalid_binding')
    if task.scheduler == 'workspace' and (not link or task.conversation_id != link.conversation_id
            or task.delivery != ('report' if task.report_file_id else 'conversation')):
        reasons.append('not_transferred')
    if task.scheduler == ('legacy' if reverse else 'workspace'):
        reasons.append('already_legacy' if reverse else 'already_workspace')
    next_at = utc(task.next_run_at) if task.next_run_at else None
    if not reasons:
        try:
            Draft(idempotency_key=task.id, title=task.title, goal=task.goal, project_id=task.project_id,
                  file_ids=task.file_ids, report_file_id=task.report_file_id, schedule=task.schedule, at=task.at,
                  once_at=utc(task.once_at) if task.once_at else None, timezone=task.timezone,
                  delivery='report' if task.report_file_id else 'conversation')
            next_at = _calendar(task, latest, stamp)
        except (TypeError, ValueError, OverflowError, KeyError):
            reasons.append('invalid_calendar_or_scope')
        try:
            validate_resources(db, user_id=task.user_id, project_id=task.project_id, file_ids=task.file_ids,
                               report_file_id=task.report_file_id, urls=[])
            if task.file_ids or task.report_file_id:
                check_enabled(db, task, 'workspace.files.read')
            if task.report_file_id:
                from app.services.artifact_edit import target_bytes_match
                check_enabled(db, task, 'workspace.files.apply_edit')
                if not target_bytes_match(db, db.get(ProjectFile, task.report_file_id)):
                    reasons.append('report_bytes_changed')
            if reverse:
                check_scope(db, task)
        except (HTTPException, ValueError, OSError, TypeError):
            reasons.append('resource_unavailable')
    return reasons, next_at


def _transfer(db, task, link, next_at, stamp, reverse):
    if reverse:
        # 继续使用当前暂停状态与已推进的游标，不能回放切换前的旧时刻。
        task.scheduler, task.conversation_id, task.delivery = 'legacy', None, None
        task.progress = link.original_progress
        link.returned_at = stamp
    else:
        if not link:
            model = db.scalar(select(Project.default_model).filter_by(user_id=task.user_id, id=task.project_id)
                              .with_for_update(read=True)) if task.project_id else None
            model = model or db.scalar(select(UserSetting.default_model).filter_by(user_id=task.user_id))
            conversation = Conversation(user_id=task.user_id, project_id=task.project_id, title=task.title,
                                        model_name=model or settings.ollama_default_model)
            db.add(conversation)
            db.flush()
            link = PersonalHandoff(task_id=task.id, user_id=task.user_id, conversation_id=conversation.id,
                original_scope=_scope(task), original_progress=task.progress, original_status=task.status,
                original_next_run_at=task.next_run_at, original_updated_at=task.updated_at)
            db.add(link)
        link.transferred_at, link.returned_at = stamp, None
        task.scheduler, task.conversation_id, task.progress = 'workspace', link.conversation_id, ''
        task.delivery = 'report' if task.report_file_id else 'conversation'
        check_scope(db, task)
    task.next_run_at, task.updated_at = next_at, stamp


def _time(value):
    return utc(value).isoformat() if value else None


def _state(task):
    return dict(scheduler=task.scheduler if task.scheduler in ('workspace', 'legacy') else 'unknown',
                status=task.status if task.status in ('active', 'paused', 'draft', 'cancelled') else 'unknown',
                next_run_at=_time(task.next_run_at))


def _account(tasks, counts, imported):
    total = Counter()
    for stats in counts.values():
        total.update(stats)
    return dict(tasks=len(tasks), threads=len({t.thread_id for t in tasks if t.thread_id}),
                thread_links=imported, active_plans=sum(not t.thread_id and t.status == 'active' for t in tasks),
                paused_plans=sum(not t.thread_id and t.status == 'paused' for t in tasks),
                by_scheduler=dict(Counter(_state(t)['scheduler'] for t in tasks)), **{key: total[key] for key in (
                    'personal_runs', 'workspace_runs', 'inbox', 'pending', 'unconfirmed_delivery', 'grants',
                    'grant_remaining', 'report_references', 'artifacts', 'chat_attachments', 'sandbox_artifacts', 'broken_reference', 'in_flight',
                    'sandbox_in_flight')})


def handoff(db, uid, *, mode='preview', task_ids=()):
    if not uid or uid != owner_id() or mode not in {'preview', 'apply', 'rollback'}:
        raise ValueError('账号或操作不可用')
    preview, reverse = mode == 'preview', mode == 'rollback'
    user = select(User.id).where(User.id == uid)
    if not db.scalar(user if preview else user.with_for_update()):
        raise ValueError('账号不可用')
    query = select(PersonalTask).filter_by(user_id=uid).order_by(PersonalTask.id)
    tasks = db.scalars(query if preview else query.with_for_update()).all()
    requested = set(task_ids)
    if requested.difference(t.id for t in tasks):
        raise ValueError('任务不可用')
    links = {h.task_id: h for h in db.scalars(select(PersonalHandoff).filter_by(user_id=uid))}
    imported = db.scalar(select(func.count()).select_from(PersonalThreadLink).filter_by(user_id=uid))
    stamp = now()
    counts, latest = _inventory(db, uid, stamp)
    before = _account(tasks, counts, imported)
    items = []
    for task in tasks:
        if requested and task.id not in requested:
            continue
        link, tick = links.get(task.id), latest.get(task.id)
        stats = counts.get(task.id, Counter())
        reasons, next_at = _inspect(db, task, link, stats, tick, stamp, reverse)
        item = dict(task_id=task.id, before=_state(task), counts=dict(stats), last_claimed_at=_time(tick),
                    reasons=reasons, eligible=not reasons, proposed_next_run_at=_time(next_at))
        if not preview and not reasons:
            _transfer(db, task, link, next_at, stamp, reverse)
        items.append(dict(item, after=_state(task)))
    eligible = sum(item['eligible'] for item in items)
    if eligible and not preview:
        changed(db, uid)
        db.flush()
        if _inventory(db, uid, stamp) != (counts, latest):
            raise RuntimeError('历史对账不一致')
    return dict(mode=mode, eligible=eligible, changed=0 if preview else eligible, before=before,
                after=_account(tasks, counts, imported), items=items)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--user-id', required=True)
    parser.add_argument('--task-id', action='append', default=[])
    modes = parser.add_mutually_exclusive_group()
    for mode in ('apply', 'rollback'):
        modes.add_argument('--' + mode, action='store_const', dest='mode', const=mode)
    args = parser.parse_args()
    try:
        require_current_schema(engine)
        with SessionLocal.begin() as db:
            if engine.dialect.name == 'postgresql':
                db.execute(text('SET TRANSACTION ISOLATION LEVEL SERIALIZABLE' if args.mode else
                                'SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY'))
            result = handoff(db, args.user_id, mode=args.mode or 'preview', task_ids=args.task_id)
    except Exception:
        parser.exit(1, '交接未确认，请核查版本、绑定账号和任务，再只读预览核对。\n')
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
