"""计划保存日历和范围。触发、实际执行与结果均沿用 ChatRun。"""

import json
import logging

from fastapi import HTTPException
from sqlalchemy import and_, select, tuple_

from app.core.config import settings
from app.models.chat_run import ChatRun
from app.models.conversation import Conversation
from app.models.personal import FollowupCheck, FollowupState, PersonalHandoff, PersonalTask as Plan
from app.models.project import Project
from app.models.user import User
from app.models.user_setting import UserSetting
from app.schemas.message import ChatStreamRequest
from app.services.personal_tasks import lock_owner, now, owner_id, utc
from app.services.personal_threads import _before, _cursor, owned_project
from app.services.schedule_calendar import occurrence

logger = logging.getLogger(__name__)
WORKSPACE = 'workspace'


def followup_enabled():
    return settings.personal_followup


def _lock_followup(db, task):
    # 调用方先持有计划行锁，后续条件修改和运行入队共用同一版本。
    state = db.get(FollowupState, task.id, with_for_update=True, populate_existing=True)
    if not state:
        raise HTTPException(409, '跟进条件不可用')
    return state


def _active():
    from app.services.chat_run_service import ACTIVE
    return select(ChatRun.id).where(ChatRun.schedule_id == Plan.id, ChatRun.status.in_(ACTIVE)).exists()


def require_interactive(db, conversation_id, *, uid=None):
    query = select(Plan.id).where(Plan.scheduler == WORKSPACE, Plan.conversation_id == conversation_id)
    if uid is not None:
        query = query.where(Plan.user_id == uid)
    previous = select(PersonalHandoff.task_id).where(PersonalHandoff.conversation_id == conversation_id)
    if uid is not None:
        previous = previous.where(PersonalHandoff.user_id == uid)
    if conversation_id and (db.scalar(query) or db.scalar(previous)):
        raise HTTPException(409, '计划专属会话只接受计划触发，不能直接修改或分享')


def attach_schedule_ids(db, uid, rows):
    if rows and uid and uid == owner_id():
        ids = [row.id for row in rows]
        query = select(Plan.conversation_id, Plan.id, Plan.status, _active()).where(
            _scope(uid), Plan.conversation_id.in_(ids))
        by_conversation = {cid: (key, state == 'cancelled' and not busy) for cid, key, state, busy in db.execute(query)}
        for row in rows:
            if row.id in by_conversation:
                row.schedule_id, row.schedule_deletable = by_conversation[row.id]
    return rows


def protect_schedule(db, *, conversation_id=None, project_id=None):
    # 取消计划不会强制终止在途运行。运行结束后才可删除相关会话。
    scope = Plan.conversation_id == conversation_id if conversation_id else Plan.project_id == project_id
    if db.scalar(select(Plan.id).where(Plan.scheduler == WORKSPACE, scope,
                 Plan.status.in_(('active', 'paused')) | _active()).limit(1)):
        raise HTTPException(409, '请先取消关联计划并等待在途运行结束')


def _scope(uid):
    if not uid or uid != owner_id():
        raise HTTPException(404, '计划不存在')
    return and_(Plan.user_id == uid, Plan.scheduler == WORKSPACE, owned_project(uid))


def get(db, uid, key, *, lock=False):
    query = select(Plan).where(_scope(uid), Plan.id == key).execution_options(populate_existing=True)
    task = db.scalar(query.with_for_update() if lock else query)
    if not task:
        raise HTTPException(404, '计划不存在')
    return task


def check_scope(db, task, *, for_history=False):
    from app.services.schedule_resources import check_enabled, validate_resources
    if task.scheduler != WORKSPACE or task.user_id != owner_id():
        raise HTTPException(404, '计划未启用')
    if task.delivery == 'followup':
        if not for_history and not followup_enabled():
            raise HTTPException(409, '持续跟进未开启')
        if (not task.project_id or not task.file_ids or not task.followup_spec or task.schedule != 'manual'
                or task.public_query or task.urls):
            raise HTTPException(409, '持续跟进仅支持手动检查所选工作区资料')
    from app.services.research_scope import enabled, safe_topic, safe_link, forbids_network
    if task.public_query and (not enabled(db, task.user_id, task.project_id) or not safe_topic(task.public_query)
                               or forbids_network(task.goal)):
        raise HTTPException(409, '公开检索未启用或主题不符合授权范围')
    if (task.notify_feishu or task.delivery not in ('conversation', 'attachment', 'report', 'followup')
            or (task.delivery == 'report') != bool(task.report_file_id) or task.report_file_id in task.file_ids
            or task.urls and (not task.public_query or not all(safe_link(u) for u in task.urls))):
        raise HTTPException(409, '该交付方式不可用')
    if task.source_conversation_id:
        source = db.scalar(select(Conversation.id).where(Conversation.user_id == task.user_id,
            Conversation.project_id == task.project_id, Conversation.id == task.source_conversation_id))
        if not source:
            raise HTTPException(409, '来源会话已不可用或已移动')
        require_interactive(db, source)
    if task.status != 'draft' and not db.scalar(select(Conversation.id).where(
            Conversation.user_id == task.user_id, Conversation.project_id == task.project_id,
            Conversation.id == task.conversation_id)):
        raise HTTPException(409, '计划会话不可用或已移动')
    try:
        validate_resources(db, user_id=task.user_id, project_id=task.project_id,
                           file_ids=task.file_ids, urls=task.urls, report_file_id=task.report_file_id)
        if task.file_ids or task.report_file_id:
            check_enabled(db, task, 'workspace.files.read')
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from None


def describe(task):
    fields = ('id', 'title', 'goal', 'delivery', 'project_id', 'source_conversation_id', 'conversation_id',
              'file_ids', 'urls', 'report_file_id', 'schedule', 'timezone', 'at', 'weekday', 'once_at',
              'next_run_at', 'status', 'created_at', 'updated_at', 'progress')
    result = {name: getattr(task, name) for name in fields}
    if task.delivery == 'followup':
        result['followup_spec'] = task.followup_spec
    for key in ('once_at', 'next_run_at', 'created_at', 'updated_at'):
        if result[key]:
            result[key] = utc(result[key])
    return dict(network=bool(task.public_query), public_query=task.public_query, followup_enabled=followup_enabled(), **result)


def page(db, uid, project_id, cursor, limit):
    query = select(Plan).where(_scope(uid))
    if project_id:
        query = query.where(Plan.project_id == (None if project_id == 'none' else project_id))
    if cursor:
        query = query.where(tuple_(Plan.created_at, Plan.id) < _before(cursor))
    rows = db.scalars(query.order_by(Plan.created_at.desc(), Plan.id.desc()).limit(limit + 1)).all()
    after = _cursor(rows[limit-1].created_at, rows[limit-1].id) if len(rows) > limit else None
    return dict(items=[describe(row) for row in rows[:limit]], next_cursor=after, followup_enabled=followup_enabled())


def detail(db, uid, key):
    task = get(db, uid, key)
    query = select(ChatRun.id.label('run_id'), ChatRun.status, ChatRun.scheduled_at, ChatRun.created_at).where(
        ChatRun.user_id == uid, ChatRun.schedule_id == key, ChatRun.project_id == task.project_id,
        ChatRun.conversation_id == task.conversation_id).order_by(ChatRun.created_at.desc(), ChatRun.id.desc())
    if task.delivery == 'followup':
        query = query.outerjoin(FollowupCheck, and_(FollowupCheck.run_id == ChatRun.id,
            FollowupCheck.task_id == key)).add_columns(FollowupCheck.version, FollowupCheck.outcome)
    handoff = db.scalar(select(PersonalHandoff.task_id).where(PersonalHandoff.task_id == task.id,
        PersonalHandoff.user_id == uid, PersonalHandoff.returned_at.is_(None)))
    return dict(**describe(task), handoff=bool(handoff), recent_runs=db.execute(query.limit(20)).mappings().all())


def _save(db, task):
    db.flush()
    result = describe(task)
    db.commit()
    return result


def draft(db, uid, payload):
    lock_owner(db, uid)
    key = 'schedule:' + payload.idempotency_key
    values = payload.model_dump(exclude={'idempotency_key', 'network'})
    old = db.scalar(select(Plan).where(Plan.user_id == uid, Plan.key == key))
    if old:
        task = get(db, uid, old.id)
        for field, value in values.items():
            actual = getattr(task, field)
            if field == 'once_at' and actual:
                actual = utc(actual)
            if actual != value:
                raise HTTPException(409, '请为不同计划提供新的请求标识')
        return describe(task)
    stamp = now()
    task = Plan(**values, scheduler=WORKSPACE, status='draft', key=key, user_id=uid, notify_feishu=False,
                created_at=stamp, updated_at=stamp)
    check_scope(db, task)
    task.next_run_at = occurrence(task, stamp, 1)
    db.add(task)
    if task.delivery == 'followup':
        db.flush()
        db.add(FollowupState(task_id=task.id, **task.followup_spec))
    return _save(db, task)


def control(db, uid, key, action):
    task = get(db, uid, key, lock=True)
    stamp = now()
    if action == 'confirm' and task.status == 'draft':
        # 与项目删除串行，避免确认事务提交时专属会话已经脱离工作区。
        model = db.scalar(select(Project.default_model).filter_by(user_id=uid, id=task.project_id)
                          .with_for_update(read=True)) if task.project_id else None
        check_scope(db, task)
        model = model or db.scalar(select(UserSetting.default_model).filter_by(user_id=uid)) or settings.ollama_default_model
        conversation = Conversation(user_id=uid, project_id=task.project_id, title=task.title, model_name=model)
        db.add(conversation)
        db.flush()
        task.conversation_id = conversation.id
        task.next_run_at = occurrence(task, stamp, 1)
        task.status = 'active'
    elif action == 'pause' and task.status == 'active':
        task.status = 'paused'
    elif action == 'resume' and task.status == 'paused':
        check_scope(db, task)
        task.status = 'active'
    elif action == 'cancel' and task.status != 'cancelled':
        task.status = 'cancelled'
        task.next_run_at = None
    else:
        raise HTTPException(409, '计划状态与操作不匹配')
    if task.delivery == 'followup' and action != 'confirm':
        state = _lock_followup(db, task)
        state.version += 1
        state.review_from_version = state.version
        state.pending_question = ''
    task.updated_at, task.progress = stamp, ''
    return _save(db, task)


def _enqueue(db, task, *, request_id, scheduled_at, parallel_analysis=False):
    from app.services.chat_run_service import ChatRunService
    if task.status != 'active':
        raise HTTPException(409, '请先确认或恢复计划')
    if task.delivery == 'followup' and (parallel_analysis or scheduled_at is not None):
        raise HTTPException(422, '持续跟进仅支持手动检查，不能使用并行分析')
    if db.scalar(select(Plan.id).where(Plan.id == task.id, _active())):
        raise HTTPException(409, '该计划已有在途运行')
    payload = ChatStreamRequest(conversation_id=task.conversation_id, content=task.goal, execution_mode='background',
        **(dict(tool_run_mode='auto', parallel_analysis=True) if parallel_analysis else {}))
    run = ChatRunService(db).create(user=db.get(User, task.user_id), payload=payload, request_id=request_id,
                                    schedule_id=task.id, scheduled_at=scheduled_at, commit=False)
    if task.delivery == 'followup':
        state = _lock_followup(db, task)
        db.add(FollowupCheck(task_id=task.id, run_id=run.id, version=state.version))
    return run


def manual(db, uid, key, payload):
    task = get(db, uid, key, lock=True)
    request_id = f'manual:{key}:{payload.idempotency_key}'
    run = db.scalar(select(ChatRun).where(ChatRun.user_id == uid, ChatRun.schedule_id == key,
        ChatRun.conversation_id == task.conversation_id, ChatRun.project_id == task.project_id,
        ChatRun.client_request_id == request_id))
    if run is None:
        check_scope(db, task)
        run = _enqueue(db, task, request_id=request_id, scheduled_at=None, parallel_analysis=payload.parallel_analysis)
    elif json.loads(run.request_json)['payload'].get('parallel_analysis', False) != payload.parallel_analysis:
        raise HTTPException(409, '请为不同的运行方式提供新的请求标识')
    result = dict(schedule_id=key, run_id=run.id, conversation_id=run.conversation_id)
    db.commit()
    return result


def schedule_due(db):
    """逐计划短事务。候选页不持锁，取得行锁后再次判断到期和在途状态。"""
    uid = owner_id()
    if not uid:
        return 0
    stamp = now()
    due = and_(Plan.scheduler == WORKSPACE, Plan.user_id == uid, Plan.status == 'active',
               Plan.next_run_at <= stamp, ~_active())
    keys = db.scalars(select(Plan.id).where(due).order_by(Plan.next_run_at, Plan.id).limit(100)).all()
    db.rollback()
    count = 0
    for key in keys:
        try:
            with db.begin():
                task = db.scalar(select(Plan).where(due, Plan.id == key).with_for_update(skip_locked=True))
                if not task:
                    continue
                instant = occurrence(task, stamp, -1)
                try:
                    check_scope(db, task)
                except HTTPException as exc:
                    task.status, task.progress, task.updated_at = 'paused', exc.detail, stamp
                    continue
                request_id = f'scheduled:{key}:{instant.isoformat()}'
                _enqueue(db, task, request_id=request_id, scheduled_at=instant)
                task.next_run_at = None if task.schedule == 'once' else occurrence(task, stamp, 1)
                task.updated_at = stamp
            count += 1
        except HTTPException as exc:
            if exc.status_code == 429:
                break
            if exc.status_code != 409:
                raise
        except Exception:
            logger.error('计划触发事务已回滚')
            raise
    return count
