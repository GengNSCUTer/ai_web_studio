"""按工作区列出本人此刻仍能处理的建议。"""

from collections import defaultdict

from fastapi import HTTPException
from sqlalchemy import select, tuple_

from app.models.chat_run import ChatRun
from app.models.personal import FollowupCheck as Check, FollowupState as State, PersonalTask as Plan
from app.services import schedule_service
from app.services.followup_service import _HISTORY_BATCH, snoozed_until
from app.services.personal_tasks import utc
from app.services.personal_threads import _before, _cursor


def _visible(db, rows):
    from app.services.followup_context import historical_sources

    # 同计划一批只核对一次范围和历史修订。撤权记录不参与分页计数。
    grouped = defaultdict(list)
    for task, check in rows:
        if not snoozed_until(check):
            grouped[task].append(check)
    allowed = set()
    for task, checks in grouped.items():
        try:
            schedule_service.check_scope(db, task)
        except HTTPException:
            continue
        allowed.update(historical_sources(db, task, checks))
    for task, check in rows:
        if check.run_id in allowed:
            yield dict(task_id=task.id, title=task.title, run_id=check.run_id,
                       created_at=utc(check.created_at), reason=check.reason)


def page(db, uid, project_id, cursor, limit):
    query = (select(Plan, Check).join(State, State.task_id == Plan.id).join(Check, Check.task_id == Plan.id)
             .join(ChatRun, ChatRun.id == Check.run_id)
             .where(schedule_service._scope(uid), Plan.project_id == project_id, Plan.delivery == "followup",
                    Plan.status == "active", Check.outcome == "notify",
                    Check.handled.is_(False), Check.version.between(State.review_from_version, State.version),
                    ChatRun.status == "succeeded", ChatRun.source == "schedule", ChatRun.schedule_id == Plan.id,
                    ChatRun.user_id == uid, ChatRun.project_id == project_id, ChatRun.conversation_id == Plan.conversation_id)
             .order_by(Check.created_at.desc(), Check.run_id.desc()))
    if not schedule_service.followup_enabled():
        return dict(items=[], next_cursor=None)
    before = _before(cursor) if cursor else None
    items = []
    # 侧栏通常只查一条。首批不足时按历史批量继续，避免大量暂缓卡导致每两条往返一次。
    batch_size = limit + 1
    while len(items) <= limit:
        batch = query.where(tuple_(Check.created_at, Check.run_id) < before) if before else query
        rows = db.execute(batch.limit(batch_size)).all()
        items.extend(_visible(db, rows))
        if len(rows) < batch_size:
            break
        last = rows[-1][1]
        before = (last.created_at, last.run_id)
        batch_size = max(batch_size, _HISTORY_BATCH)
    tail = items[limit - 1] if len(items) > limit else None
    return dict(items=items[:limit], next_cursor=_cursor(tail["created_at"], tail["run_id"]) if tail else None)
