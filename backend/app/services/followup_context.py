"""只读跟进输入。调用模型前和结算时分别从数据库核对授权与修订。"""

import json

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.agent_runtime import FileRevision
from app.models.personal import FollowupCheck, FollowupState
from app.models.project_file import ProjectFile
from app.services import schedule_service as schedules
from app.services.chat_tool_runtime import current_tool_persistence
from app.services.context_governance_service import ContextBudgetExceeded
from app.services.followup_decision import instructions
from app.services.personal_threads import safe_summary
from app.services.schedule_context import local_context, schedule_files
from app.services.skill_catalog import SkillCatalog
from app.services.workspace_file_provenance import ensure_current_revision


def _local_sources(task, sources):
    if (not sources or len(sources) != len(task.file_ids)
            or {s.get('file_id') for s in sources} != set(task.file_ids)):
        return False
    for i, source in enumerate(sources, 1):
        title = source.get('title')
        if (source.get('label') != f'T{i}' or source.get('url') or not source.get('revision_id')
                or not title or safe_summary(title) != title):
            return False
    return True


def historical_sources(db, task, checks) -> set[str]:
    """按页一次核对旧修订归属、当前文件名和授权范围，既不加锁也不载入正文。"""
    refs = {check.run_id: {(item['file_id'], item['title'], item['revision_id']) for item in check.sources}
            for check in checks if _local_sources(task, check.sources)}
    if not refs:
        return set()
    revisions = {ref[2] for items in refs.values() for ref in items}
    rows = db.execute(select(ProjectFile.id, ProjectFile.file_name, FileRevision.id)
                      .join(FileRevision, FileRevision.project_file_id == ProjectFile.id)
                      .where(ProjectFile.user_id == task.user_id, ProjectFile.project_id == task.project_id,
                             ProjectFile.id.in_(task.file_ids), FileRevision.id.in_(revisions)))
    accessible = set(rows)
    return {run_id for run_id, items in refs.items() if items <= accessible}


def sources_current(db, task, sources) -> bool:
    """本轮必须逐份锁定文件，匹配最新修订与当前解析正文。"""
    if not _local_sources(task, sources):
        return False
    for source in sources:
        if not source.get('text'):
            return False
        fid = source['file_id']
        file = select(ProjectFile.id).filter_by(id=fid, user_id=task.user_id, project_id=task.project_id,
                                                file_name=source['title'], parsed_text=source['text']).with_for_update()
        revisions = (select(FileRevision.id).where(FileRevision.project_file_id == fid)
                     .order_by(FileRevision.revision_number.desc()).limit(1))
        if not db.scalar(file) or db.scalar(revisions) != source['revision_id']:
            return False
    return True


def _state(db, plan, chat):
    if (not schedules.followup_enabled() or plan.delivery != 'followup' or plan.status != 'active'
            or chat.schedule_id != plan.id or chat.conversation_id != plan.conversation_id
            or chat.project_id != plan.project_id or chat.user_id != plan.user_id
            or chat.source != 'schedule' or chat.branch_requests is not None):
        raise HTTPException(409)
    schedules.check_scope(db, plan)
    check = db.get(FollowupCheck, chat.id)
    state = db.get(FollowupState, plan.id)
    if not state or not check or check.task_id != plan.id or check.outcome or check.version != state.version:
        raise HTTPException(409)
    return state


async def prepare_followup(service, turn, plan):
    from app.services.followup_service import recent_context

    db, uid, key = service.db, service.current_user.id, plan.id
    runtime = service._build_runtime_config(turn.conversation, output_token_limit=turn.output_token_limit)
    persistence = current_tool_persistence.get()
    if not persistence:
        raise HTTPException(409)
    chat = persistence._lock(db)
    if (turn.user_message.origin != 'schedule' or turn.assistant_message.origin != 'schedule'
            or chat.user_message_id != turn.user_message.id or chat.assistant_message_id != turn.assistant_message.id
            or turn.conversation.user_id != uid or turn.user_message.conversation_id != chat.conversation_id
            or turn.assistant_message.conversation_id != chat.conversation_id
            or turn.assistant_message.generation_id != chat.generation_id
            or turn.user_message.content != plan.goal or turn.conversation.id != plan.conversation_id):
        raise HTTPException(409)
    messages, tokens = [], 0
    result = dict(sources=[])

    def stale():
        result.update(outcome='superseded', reason='计划、权限或资料已变化。', events=[], sources=[])

    try:
        state = _state(db, plan, chat)
    except HTTPException:
        stale()
    else:
        version, goal = state.version, plan.goal
        try:
            rows = schedule_files(db, plan, runtime.budget.max_total_chars, lock=True)
            if not rows or any(safe_summary(value) != value for row in rows for value in (row.file_name, row.parsed_text)):
                raise HTTPException(409)
            sources = []
            for i, row in enumerate(rows, 1):
                revision = ensure_current_revision(db=db, project_file=db.get(ProjectFile, row.id))
                sources.append(dict(label=f'T{i}', title=row.file_name, text=row.parsed_text,
                                    file_id=row.id, revision_id=revision.id, url=None))
            method = SkillCatalog.followup_method()
            payload = dict(goal=goal, criteria=state.criteria, prior_decision=state.prior_decision,
                           recent=recent_context(db, plan, state),
                           sources=[{k: src[k] for k in ('label', 'title', 'text')} for src in sources])
            prompt = '\n'.join((*method.planner_instructions, '待查问题见获准历史摘要 recent。', instructions()))
            messages = [dict(role='system', content=prompt),
                        dict(role='user', content=json.dumps(payload, ensure_ascii=False))]
            _, tokens = runtime.governance_service.require_fit(messages)
            result['sources'] = sources
        except (HTTPException, ContextBudgetExceeded):
            messages = []
            result.update(outcome='incomplete', reason='未能完整读取获准资料或必要输入超出预算。', events=[])
    bind = db.get_bind()

    async def verify():
        if 'outcome' in result:
            return
        try:
            with Session(bind) as fresh:
                run = persistence._lock(fresh)
                current = schedules.get(fresh, uid, key)
                latest = _state(fresh, current, run)
                if (latest.version != version or current.goal != goal
                        or not sources_current(fresh, current, result['sources'])):
                    stale()
        except HTTPException:
            stale()

    return local_context(service, turn, runtime, messages, tokens, verify, followup=result)
