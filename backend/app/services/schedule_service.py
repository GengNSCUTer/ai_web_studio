"""计划保存日历和范围。触发、实际执行与结果均沿用 ChatRun。"""

import json
import logging

from fastapi import HTTPException
from sqlalchemy import and_, func, or_, select, tuple_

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
from app.services.runtime_lease import utcnow
from app.services.schedule_calendar import occurrence

logger = logging.getLogger(__name__)
WORKSPACE = 'workspace'
_SCHEDULE_BATCH_SIZE = 100


def followup_enabled():
    return settings.personal_followup


def _lock_followup(db, task):
    # 调用方先持有计划行锁，后续条件修改和运行入队共用同一版本。
    state = db.get(FollowupState, task.id, with_for_update=True, populate_existing=True)
    if not state:
        raise HTTPException(409, '跟进条件不可用')
    return state


def _require_method(db, task):
    if task.delivery == 'followup':
        from app.services.followup_learning import resolve_method
        resolve_method(db, task, _lock_followup(db, task))


def _invalidate_followup(db, task):
    state = db.get(FollowupState, task.id, with_for_update=True, populate_existing=True)
    if not state:
        if task.status not in ('paused', 'cancelled'):
            raise HTTPException(409, '跟进条件不可用')
        task.next_run_at = None
        task.progress = '跟进条件缺失，请核对记录后重新创建计划'
        logger.warning('跟进条件缺失，计划已隔离 task_id=%s', task.id)
        return
    state.version += 1
    state.review_from_version = state.version
    state.pending_question = ''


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
    from app.services.research_scope import enabled, safe_topic, safe_link, forbids_network
    if task.scheduler != WORKSPACE or task.user_id != owner_id():
        raise HTTPException(404, '计划未启用')
    if task.delivery == 'followup':
        if not for_history and not followup_enabled():
            raise HTTPException(409, '持续跟进未开启')
        if (not task.project_id or not (task.file_ids or task.public_query) or not task.followup_spec
                or task.schedule not in ('manual', 'daily', 'weekdays', 'weekly')):
            raise HTTPException(409, '持续跟进的工作区、资料或日历不可用')
        if task.public_query and not for_history:
            criteria = (db.scalar(select(FollowupState.criteria).where(FollowupState.task_id == task.id))
                        if task.id else task.followup_spec['criteria'])
            if not criteria or forbids_network(criteria):
                raise HTTPException(409, '当前条件禁止联网，请新建仅使用本地资料的跟进')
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
    # 未启用时沿用旧草稿的 JSON 形状，同一请求重放仍命中原计划。
    if payload.followup_spec and not payload.followup_spec.calendar_review:
        values['followup_spec'].pop('calendar_review')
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
        db.add(FollowupState(task_id=task.id, criteria=payload.followup_spec.criteria,
                             prior_decision=payload.followup_spec.prior_decision))
    return _save(db, task)


def control(db, uid, key, action):
    task = get(db, uid, key, lock=True)
    stamp = now()
    progress = ''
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
        _require_method(db, task)
        if task.schedule == 'once':
            if (settings.schedule_grace_minutes is not None and task.next_run_at
                    and utc(task.next_run_at) <= stamp):
                task.next_run_at = None
                progress = '已错过单次执行时间，不会自动补跑。如仍需执行，请点「立即试跑」。'
        elif task.delivery == 'followup' or settings.schedule_grace_minutes is not None:
            task.next_run_at = occurrence(task, stamp, 1)
        task.status = 'active'
    elif action == 'cancel' and task.status != 'cancelled':
        task.status = 'cancelled'
        task.next_run_at = None
    else:
        raise HTTPException(409, '计划状态与操作不匹配')
    task.updated_at, task.progress = stamp, progress
    if task.delivery == 'followup' and action != 'confirm':
        _invalidate_followup(db, task)
    return _save(db, task)


def _enqueue(db, task, *, request_id, scheduled_at, parallel_analysis=False):
    from app.services.chat_run_service import ChatRunService
    if task.status != 'active':
        raise HTTPException(409, '请先确认或恢复计划')
    if task.delivery == 'followup' and parallel_analysis:
        raise HTTPException(422, '持续跟进不能使用并行分析')
    if db.scalar(select(Plan.id).where(Plan.id == task.id, _active())):
        raise HTTPException(409, '该计划已有在途运行')
    payload = ChatStreamRequest(conversation_id=task.conversation_id, content=task.goal, execution_mode='background',
        **(dict(tool_run_mode='auto', parallel_analysis=True) if parallel_analysis else {}))
    run = ChatRunService(db).create(user=db.get(User, task.user_id), payload=payload, request_id=request_id,
                                    schedule_id=task.id, scheduled_at=scheduled_at, commit=False)
    if task.delivery == 'followup':
        state = _lock_followup(db, task)
        db.add(FollowupCheck(task_id=task.id, run_id=run.id, version=state.version, created_at=utcnow(),
                             method_release_id=state.method_release_id))
    return run


def manual(db, uid, key, payload):
    task = get(db, uid, key, lock=True)
    request_id = f'manual:{key}:{payload.idempotency_key}'
    run = db.scalar(select(ChatRun).where(ChatRun.user_id == uid, ChatRun.schedule_id == key,
        ChatRun.conversation_id == task.conversation_id, ChatRun.project_id == task.project_id,
        ChatRun.client_request_id == request_id))
    if run is None:
        check_scope(db, task)
        _require_method(db, task)
        run = _enqueue(db, task, request_id=request_id, scheduled_at=None, parallel_analysis=payload.parallel_analysis)
    elif json.loads(run.request_json)['payload'].get('parallel_analysis', False) != payload.parallel_analysis:
        raise HTTPException(409, '请为不同的运行方式提供新的请求标识')
    result = dict(schedule_id=key, run_id=run.id, conversation_id=run.conversation_id)
    db.commit()
    return result


def _revoked_scope(db, uid):
    """用一次范围查询筛选失去授权的跟进，避免每轮调度逐计划加载资料和历史。"""
    from app.models.project_file import ProjectFile
    from app.models.tool_config import WorkspaceAgentPolicy, WorkspaceToolSetting

    expand = func.json_array_elements_text if db.get_bind().dialect.name == 'postgresql' else func.json_each
    selected = expand(Plan.file_ids).table_valued('value')
    readable = select(ProjectFile.id).where(ProjectFile.id == selected.c.value, ProjectFile.user_id == uid,
        ProjectFile.project_id == Plan.project_id).correlate(Plan, selected).exists()
    missing_file = select(1).select_from(selected).where(~readable).correlate(Plan).exists()
    read_disabled = select(WorkspaceToolSetting.id).where(WorkspaceToolSetting.project_id == Plan.project_id,
        WorkspaceToolSetting.tool_key == 'workspace.files.read', WorkspaceToolSetting.is_enabled.is_(False)).exists()
    public_allowed = select(WorkspaceAgentPolicy.project_id).where(WorkspaceAgentPolicy.project_id == Plan.project_id,
        WorkspaceAgentPolicy.public_research_enabled.is_(True)).exists()
    conversation = select(Conversation.id).where(Conversation.user_id == uid,
        Conversation.project_id == Plan.project_id)
    return or_(~owned_project(uid), ~conversation.where(Conversation.id == Plan.conversation_id).exists(),
        Plan.source_conversation_id.is_not(None) & ~conversation.where(Conversation.id == Plan.source_conversation_id).exists(),
        Plan.public_query.is_not(None) & ~public_allowed,
        (func.json_array_length(Plan.file_ids) > 0) & (read_disabled | missing_file))


def _pause_unavailable(db, uid, stamp):
    # 手动、未到期和仍有在途运行的跟进都必须失效。仅锁定需要暂停的计划。
    scope = select(Plan).where(Plan.user_id == uid, Plan.scheduler == WORKSPACE,
        Plan.status == 'active', Plan.delivery == 'followup')
    enabled = followup_enabled()
    if enabled:
        has_state = select(FollowupState.task_id).where(FollowupState.task_id == Plan.id).exists()
        scope = scope.where(~has_state | _revoked_scope(db, uid))
    for task in db.scalars(scope.order_by(Plan.id).limit(_SCHEDULE_BATCH_SIZE).with_for_update(skip_locked=True)):
        task.status, task.updated_at = 'paused', stamp
        task.progress = '资料或工作区授权已变化，请核对后手动恢复' if enabled else '持续跟进已停用，请在启用后手动恢复'
        _invalidate_followup(db, task)
    db.commit()


def schedule_due(db):
    """逐计划短事务。候选页不持锁，取得行锁后再次判断到期和在途状态。"""
    uid = owner_id()
    if not uid:
        return 0
    stamp = now()
    try:
        _pause_unavailable(db, uid, stamp)
    except Exception as exc:
        db.rollback()
        logger.error('跟进授权复核失败，保留原计划调度，异常类型 %s', type(exc).__name__)
    grace = settings.schedule_grace_minutes
    due = and_(Plan.scheduler == WORKSPACE, Plan.user_id == uid, Plan.status == 'active',
               Plan.next_run_at <= stamp, ~_active())
    if not followup_enabled():
        # 停用后由上方分批暂停跟进，积压项不能占满普通计划的调度名额。
        due = and_(due, Plan.delivery.is_distinct_from('followup'))
    keys = db.scalars(select(Plan.id).where(due).order_by(Plan.next_run_at, Plan.id).limit(_SCHEDULE_BATCH_SIZE)).all()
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
                    _require_method(db, task)
                except HTTPException as exc:
                    task.status, task.progress, task.updated_at = 'paused', exc.detail, stamp
                    if task.delivery == 'followup':
                        _invalidate_followup(db, task)
                    continue
                once = task.schedule == 'once'
                task.next_run_at = None if once else occurrence(task, stamp, 1)
                task.updated_at = stamp
                # 游标回退时只推进日历。复用旧 ChatRun 再建 FollowupCheck 会撞主键并阻塞后续计划。
                if db.scalar(select(ChatRun.id).where(ChatRun.schedule_id == key, ChatRun.scheduled_at == instant)):
                    continue
                if grace is not None and (stamp - instant).total_seconds() > grace * 60:
                    task.progress = f'已超过 {grace} 分钟补跑宽限期，跳过截至 {instant.isoformat()} 的执行。'
                    if once:
                        task.status = 'paused'
                        task.progress += '如仍需执行，请先恢复计划，再点「立即试跑」。'
                    continue
                task.progress = ''
                request_id = f'scheduled:{key}:{instant.isoformat()}'
                _enqueue(db, task, request_id=request_id, scheduled_at=instant)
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
