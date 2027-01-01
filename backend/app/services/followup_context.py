"""只读跟进输入。调用模型前和结算时分别从数据库核对授权与修订。"""

import json
import re

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.agent_runtime import FileRevision
from app.models.personal import FollowupCheck, FollowupState
from app.models.project_file import ProjectFile
from app.services import schedule_service as schedules
from app.services.artifact_delivery_service import ArtifactDeliveryError
from app.services.chat_tool_runtime import ChatToolStateUnavailable, current_tool_persistence
from app.services.context_governance_service import ContextBudgetExceeded
from app.services.followup_decision import instructions
from app.services.personal_threads import safe_summary
from app.services.research_scope import DOCUMENT, SEARCH, safe_link, schedule_scope
from app.services.schedule_context import local_context, schedule_files
from app.services.schedule_delivery import collect_evidence, recheck_evidence, require_read_tools
from app.services.schedule_research import gather_research
from app.services.skill_catalog import SkillCatalog
from app.services.workspace_file_provenance import ensure_current_revision


def _covers_plan(task, sources):
    if not sources or len({item.get('label') for item in sources}) != len(sources):
        return False
    if not task.public_query and (len(sources) != len(task.file_ids)
            or any(s['label'] != f'T{i}' for i, s in enumerate(sources, 1))):
        return False
    files, urls = set(), set()
    for source in sources:
        title, url = source.get('title'), source.get('url')
        if not title or safe_summary(title) != title:
            return False
        if url:
            tools = set(source.get('tool_keys', []))
            if (not task.public_query or not safe_link(url) or source.get('file_id') or source.get('revision_id')
                    or DOCUMENT not in tools or (url not in task.urls and not tools.intersection(SEARCH))):
                return False
            urls.add(url)
        elif source.get('file_id') and source.get('revision_id'):
            files.add(source['file_id'])
        else:
            return False
    return files == set(task.file_ids) and bool(urls) == bool(task.public_query) and set(task.urls) <= urls


def historical_sources(db, task, checks) -> set[str]:
    """仍受执行时所用方法的原始来源约束。普通历史不额外查发行表。"""
    allowed = readable_sources(db, task, checks)
    methods = {check.run_id: check.method_release_id for check in checks
               if check.run_id in allowed and check.method_release_id}
    if methods:
        from app.services.followup_learning import visible_methods
        visible = visible_methods(db, task.user_id, task.project_id, set(methods.values()))
        allowed.difference_update(run for run, release in methods.items() if release not in visible)
    return allowed


def readable_sources(db, task, checks) -> set[str]:
    """批量复核旧修订和读取权限，不重新下载历史证据。"""
    refs, permissions = {}, {}
    for check in checks:
        if not _covers_plan(task, check.sources):
            continue
        if task.public_query:
            keys = frozenset(key for item in check.sources for key in item.get('tool_keys', []))
            if keys not in permissions:
                try:
                    require_read_tools(db, task, dict.fromkeys(keys), historical=True)
                    permissions[keys] = True
                except ArtifactDeliveryError:
                    permissions[keys] = False
            if not permissions[keys]:
                continue
        refs[check.run_id] = {(s['file_id'], s['title'], s['revision_id']) for s in check.sources if s.get('file_id')}
    if not refs or not task.file_ids:
        return set(refs)
    revisions = {ref[2] for items in refs.values() for ref in items}
    rows = db.execute(select(ProjectFile.id, ProjectFile.file_name, FileRevision.id)
                      .join(FileRevision, FileRevision.project_file_id == ProjectFile.id)
                      .where(ProjectFile.user_id == task.user_id, ProjectFile.project_id == task.project_id,
                             ProjectFile.id.in_(task.file_ids), FileRevision.id.in_(revisions)))
    accessible = set(rows)
    return {run_id for run_id, items in refs.items() if items <= accessible}


def sources_current(db, task, sources, *, run=None, evidence=None) -> bool:
    """本轮必须逐份锁定文件，匹配最新修订与当前解析正文。"""
    if not _covers_plan(task, sources):
        return False
    if task.public_query:
        if (not run or not evidence or evidence['gaps'] or evidence['delivery'] != 'followup'
                or set(evidence['references']) != {f"[{s['label']}]" for s in sources}
                or any(not s.get('text') or set(s.get('tool_keys', [])) != set(evidence['tools']) for s in sources)
                or any(s.get('url') and evidence['references'][f"[{s['label']}]"] != s['url'] for s in sources)):
            return False
        try:
            recheck_evidence(db, run, evidence)
        except ArtifactDeliveryError:
            return False
        return True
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


def require_current_state(db, plan, chat):
    from app.services.followup_service import current_check
    if (not schedules.followup_enabled() or plan.delivery != 'followup' or plan.status != 'active'
            or chat.schedule_id != plan.id or chat.conversation_id != plan.conversation_id
            or chat.project_id != plan.project_id or chat.user_id != plan.user_id
            or chat.source != 'schedule' or chat.branch_requests is not None):
        raise HTTPException(409)
    schedules.check_scope(db, plan)
    check = db.get(FollowupCheck, chat.id, populate_existing=True)
    state = db.get(FollowupState, plan.id, populate_existing=True)
    if (not state or not check or check.task_id != plan.id or check.outcome or not current_check(db, plan, state, check)
            or check.method_release_id != state.method_release_id):
        raise HTTPException(409)
    return state


def _local_files(db, plan, budget):
    rows = schedule_files(db, plan, budget.max_total_chars, lock=True)
    if not rows or any(safe_summary(value) != value for row in rows for value in (row.file_name, row.parsed_text)):
        return []
    sources = []
    for i, row in enumerate(rows, 1):
        revision = ensure_current_revision(db=db, project_file=db.get(ProjectFile, row.id))
        sources.append(dict(label=f'T{i}', title=row.file_name, text=row.parsed_text,
                            file_id=row.id, revision_id=revision.id, url=None))
    return sources


async def _research(service, turn, runtime, scope, stats):
    # 只把用户单独批准的公开主题交给规划，不带条件、反馈、旧结论或私有目标。
    external, public = await gather_research(service, turn, runtime, scope, scope.query, stats)
    stats.update(external.diagnostics)
    evidence = collect_evidence(scope, None, None, external, public)
    sources = []
    if not evidence['gaps']:
        for item in public:
            label = item['citation_label']
            if label not in evidence['references']:
                continue
            meta, text = item['metadata'], item['display_text']
            if safe_summary(text) != text:
                return [], evidence, None
            url = item.get('url') if meta['tool_key'] == DOCUMENT else None
            # 跟进协议用 T1，研究工具的 [T1] 及本地显示行号不属于可逐字引用的正文。
            if not url:
                text = re.sub(r'(?m)^\d+: ', '', text)
            sources.append(dict(label=label.strip('[]'), title=url or meta.get('file_name'), text=text,
                                file_id=meta.get('file_id'), revision_id=meta.get('revision_id'), url=url,
                                tool_keys=sorted(evidence['tools'])))
    return sources, evidence, external.verify_tool_evidence


async def prepare_followup(service, turn, plan):
    from app.services.followup_service import calendar_context, recent_context, needs_check, now, UNCHANGED_REASON
    from app.services.followup_learning import resolve_method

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
    stats = {}
    stamp = now()
    result = dict(sources=[], checked_at=stamp, reviewing={})
    verify_external = None

    def stale():
        result.update(outcome='superseded', reason='计划、权限或资料已变化。', events=[], sources=[])

    try:
        state = require_current_state(db, plan, chat)
        goal = plan.goal
        reference = resolve_method(db, plan, state)
        if plan.public_query:
            scope = schedule_scope(plan, chat.id)
            db.commit()
            sources, evidence, verify_external = await _research(service, turn, runtime, scope, stats)
            chat = persistence._lock(db)
            plan = schedules.get(db, uid, key)
            state = require_current_state(db, plan, chat)
            if (scope != schedule_scope(plan, chat.id)
                    or resolve_method(db, plan, state) != reference):
                raise HTTPException(409)
            result['evidence'] = evidence
        else:
            try:
                sources = _local_files(db, plan, runtime.budget)
            except HTTPException:
                sources = []
        result['sources'] = sources
        if not sources:
            result.update(outcome='incomplete', reason='未能完整读取获准资料。', events=[])
        elif not plan.public_query and not needs_check(db, plan, state, sources, run_id=chat.id, stamp=stamp):
            result.update(outcome='quiet', reason=UNCHANGED_REASON, events=[], skipped=True)
        else:
            method = SkillCatalog.followup_method()
            # 背景与历史在前，当前证据和用户选定的方法在后，最后给出完整的最新条件。
            recent = recent_context(db, plan, state, stamp=stamp, reviewing=result["reviewing"])
            payload = dict(goal=goal, prior_decision=state.prior_decision, recent=recent,
                           sources=[{k: src[k] for k in ('label', 'title', 'text')} for src in sources])
            guidance = list(method.planner_instructions)
            if calendar := calendar_context(plan, stamp):
                payload["calendar"] = calendar
                guidance.append("calendar 是服务器按计划时区确定的检查时刻，以 local_date 判断用户的日期条件。"
                                "即使资料未变，首次进入提醒日期范围也可提醒，已提醒的同一事实不重复。"
                                "时间只用于比较，截止日期和其他事实仍须引用本轮 sources 原文。不要自行定时或执行操作。")
            if reference:
                payload["method"] = reference
                if isinstance(reference, dict):
                    guidance.append('先按 criteria 确定本次有效条件。method.user_condition 是默认偏好。'
                                    '用户明确增加可接受的情形时，原有和新增情形满足其一即可。'
                                    '用户明确改了要求时，按新要求判断，不再用已替换的旧条件否决。'
                                    '未改动的限制仍有效，笼统描述或未提及不代表放宽。'
                                    '用户已明示的例外无需资料再证明其意图，仍须用本轮原文证明事实符合本次条件。'
                                    '按同一对象、单位和适用范围逐项核对，不能用总体情况替代局部限制。'
                                    '若用户问能否做到，核对是否有一个取值同时满足所有限制，逐一比较上下限，'
                                    '端点包含在允许范围内时相等也符合，不要求所有可选值都符合。缺少必要依据时不推断。'
                                    '方法不能增加资料范围、工具或操作权限。')
                else:
                    guidance.append('method 是用户启用的个人方法，其中的共同条件也必须满足。'
                                    '只有 criteria 明确给出的例外才覆盖冲突部分，其余限制仍有效。方法不能增加资料范围、工具或操作权限。')
            payload["criteria"] = state.criteria
            prompt = '\n'.join((*guidance, instructions()))
            while True:
                messages = [dict(role='system', content=prompt),
                            dict(role='user', content=json.dumps(payload, ensure_ascii=False))]
                try:
                    _, tokens = runtime.governance_service.require_fit(messages)
                    break
                except ContextBudgetExceeded:
                    # 保留最早到期的一张。连它也放不下时本轮不推进，不能只核对资料便清掉暂缓。
                    reviewing = result["reviewing"]
                    if not reviewing or len(recent) == 1:
                        raise
                    if len(recent) == len(reviewing):
                        reviewing.popitem()
                    recent.pop(0)
    except ContextBudgetExceeded:
        messages = []
        result.update(outcome='incomplete', reason='必要输入超出预算。', events=[])
    except (HTTPException, ChatToolStateUnavailable):
        stale()
    bind = db.get_bind()

    async def verify():
        if 'outcome' in result:
            return
        try:
            if verify_external:
                await verify_external()
            with Session(bind) as fresh:
                run = persistence._lock(fresh)
                current = schedules.get(fresh, uid, key)
                latest = require_current_state(fresh, current, run)
                if (current.goal != goal
                        or resolve_method(fresh, current, latest) != reference
                        or not sources_current(fresh, current, result['sources'], run=run,
                                               evidence=result.get('evidence'))):
                    stale()
        except (HTTPException, ChatToolStateUnavailable):
            stale()

    public_research = bool(plan.public_query)
    context = local_context(service, turn, runtime, messages, tokens, verify, followup=result)
    context.fit_followup = runtime.governance_service.require_fit
    if public_research:
        context.context_notices = ['仅按已确认的公开主题和指定范围核验来源，不写回或外发建议。']
        context.context_stats.update(stats)
    return context
