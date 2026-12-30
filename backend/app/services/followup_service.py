"""在既有运行事务里复核计划、证据、事件和交付状态。"""

import re
import unicodedata
from datetime import datetime

from fastapi import HTTPException
from sqlalchemy import func, or_, select

from app.core.config import settings
from app.models.chat_run import ChatRun
from app.models.personal import FollowupCheck, FollowupState
from app.services import schedule_service
from app.services.followup_decision import validated, version_key
from app.services.personal_tasks import now, utc
from app.services.personal_threads import safe_summary
from app.services.research_scope import RESEARCH_KEYS, forbids_network


_SUMMARY = {
    "quiet": "无需提醒。本次检查已完成。",
    "prepare": "已备好草稿。可在计划详情中查看待核实的变化。",
    "notify": "建议查看。请在计划详情中核对变化、原文和下一步建议。",
    "incomplete": "检查不完整。未能核验全部资料或判断，请稍后重试。",
    "superseded": "已失效。计划、授权或资料已变化，本次未发布建议。",
}
_HISTORY_BATCH = 64
_COMPLETE = ("quiet", "prepare", "notify")
UNCHANGED_REASON = "所选资料修订和提醒条件未变，本次未调用模型。"
_SOURCE_KEYS = ("label", "title", "file_id", "revision_id", "url")


def _source_ref(source):
    return {key: source.get(key) for key in _SOURCE_KEYS}


def needs_check(db, task, state, sources, *, run_id, skipped=False) -> bool:
    """只有完整的本地快照可免模型。按上一轮实际终态判定，不能跳过失败或缺口去找旧成功。"""
    from app.services.followup_context import sources_current
    if (task.public_query or task.urls or not task.file_ids or not state.last_success_run_id
            or state.pending_question or (state.snooze_until and utc(state.snooze_until) <= now())):
        return True
    previous = db.execute(
        select(ChatRun.status, FollowupCheck).outerjoin(FollowupCheck, FollowupCheck.run_id == ChatRun.id)
        .where(ChatRun.schedule_id == task.id, ChatRun.id != run_id, ChatRun.user_id == task.user_id,
               ChatRun.project_id == task.project_id, ChatRun.conversation_id == task.conversation_id,
               ChatRun.source == "schedule")
        .order_by(ChatRun.finished_at.desc().nulls_first(), ChatRun.created_at.desc()).limit(1)
    ).first()
    if not previous:
        return True
    status, last = previous
    if (status != "succeeded" or not last or last.task_id != task.id or last.run_id != state.last_success_run_id
            or last.outcome not in _COMPLETE or not state.accepts(last.version)
            or (not skipped and last.version != state.version)
            or last.sources != [_source_ref(item) for item in sources]):
        return True
    return not sources_current(db, task, sources)


def _successful(task):
    return (select(FollowupCheck).join(ChatRun, ChatRun.id == FollowupCheck.run_id)
            .where(FollowupCheck.task_id == task.id, ChatRun.schedule_id == task.id,
                   ChatRun.project_id == task.project_id, ChatRun.conversation_id == task.conversation_id,
                   ChatRun.user_id == task.user_id, ChatRun.source == "schedule", ChatRun.status == "succeeded")
            .execution_options(populate_existing=True))


def current_check(db, task, state, check):
    """运行跨版本时逐次确认变更来源，无法解释的版本跳跃必须阻断后续工具与交付。"""
    if not state.accepts(check.version):
        return False
    if check.version == state.version:
        return True
    query = _successful(task).with_only_columns(FollowupCheck.feedback).where(
        FollowupCheck.outcome == "notify", func.json_array_length(FollowupCheck.feedback) > 0)
    confirmed = set()
    with db.scalars(query.execution_options(yield_per=_HISTORY_BATCH)) as rows:
        for feedback in rows:
            for item in feedback:
                version = item.get("version")
                if type(version) is not int or not check.version < version <= state.version:
                    continue
                if (version in confirmed or item.get("actor_id") != task.user_id
                        or item.get("action") not in ("useful", "handled", "snooze")):
                    return False
                confirmed.add(version)
    return len(confirmed) == state.version - check.version


def _history(task, *columns):
    """按既有计划时间索引倒序读取，批量大小不限制可回溯的历史范围。"""
    return (_successful(task).with_only_columns(FollowupCheck.run_id, *columns)
            .order_by(FollowupCheck.created_at.desc(), FollowupCheck.run_id.desc()))


def _summary(check, state, *, deadline=None):
    parts = []
    if (check.run_id == state.last_success_run_id and check.outcome == "prepare" and check.events
            and state.pending_question == check.events[0]["next_step"]):
        parts.append("待查问题：" + state.pending_question)
    summary = _SUMMARY[check.outcome].split("。")[0]
    if check.outcome == "notify":
        summary = "已提醒且已处理" if check.handled else "已提醒"
        if deadline:
            summary = ("仍在暂缓，仅跳过下列相同事实，其他变化正常判断。" if deadline > now()
                       else "暂缓已到期，须按本轮原文重新核验下列事实。")
        # 先保留对象和版本，避免较长的理由挤掉已通知的范围。
        for event in check.events:
            parts.append(event["subject"] + (" 版本 " + event["version"] if event.get("version") else ""))
    parts.extend(event["fact"] for event in check.events)
    # 引文只供识别转载，并与本轮证据区分。先留出空间给对象、事实和适用条件。
    for event in check.events:
        parts.append("适用：" + event["condition"])
        if event["evidence"]:
            parts.append("旧引文：" + event["evidence"][0]["quote"][:100])
    parts.append(check.reason)
    for part in parts:
        if len(summary) + len(part) + 1 <= 400:
            summary += " " + part
    return summary if safe_summary(summary) == summary else None


def recent_context(db, task, state) -> list[str]:
    """保留已处理记录，条件变更前的结论不再注入。旧引文和用户反馈不作为新证据。"""
    from app.services.followup_context import historical_sources
    query = (_history(task, FollowupCheck.outcome, FollowupCheck.handled, FollowupCheck.events,
                      FollowupCheck.reason, FollowupCheck.sources, FollowupCheck.method_release_id, FollowupCheck.feedback)
             .where(FollowupCheck.version.between(state.review_from_version, state.version),
                    FollowupCheck.outcome.in_(_COMPLETE),
                    or_(ChatRun.model_attempts > 0, FollowupCheck.reason != UNCHANGED_REASON)))
    history = []
    # 暂缓期间可能已有多次其他检查，优先保留最近到期或仍在等待的建议。
    if state.snooze_until:
        prior = query.where(FollowupCheck.outcome == "notify", FollowupCheck.handled.is_(False),
                            func.json_array_length(FollowupCheck.feedback) > 0)
        with db.execute(prior.execution_options(yield_per=_HISTORY_BATCH)) as rows:
            for batch in rows.partitions():
                waiting = [row for row in batch if (deadline := snoozed_until(row))
                           and deadline >= utc(state.snooze_until)]
                allowed = historical_sources(db, task, waiting)
                for row in waiting:
                    if row.run_id in allowed and (summary := _summary(row, state, deadline=snoozed_until(row))):
                        history.append(summary)
                        if len(history) == 3:
                            return history[::-1]
    # 首批通常已足够，遇到不可见或不安全的摘要再按大批量继续查。
    with db.execute(query.execution_options(yield_per=3)) as rows:
        batch = rows.fetchmany(3)
        while batch:
            visible = historical_sources(db, task, batch)
            for check in batch:
                # 暂缓的事实到期须基于本轮证据重判，不能作为“已经提醒”抑制模型回答。
                if check.run_id in visible and not snoozed_until(check) and (summary := _summary(check, state)):
                    history.append(summary)
                    if len(history) == 3:
                        return history[::-1]
            batch = rows.fetchmany(_HISTORY_BATCH)
    return history[::-1]


def _normalize(value: str) -> str:
    # 忽略排版空白和句末标点，保留单词与独立数字之间的分隔。
    text = " ".join(unicodedata.normalize("NFKC", value).casefold().split())
    return re.sub(r"(?<![a-z0-9]) | (?![a-z0-9])", "", text).rstrip("。.;,!?")


def _identity(event: dict) -> tuple:
    subject = _normalize(event["subject"])
    version = version_key(event.get("version", ""))
    if version:
        # 同一发布版本有时也被附在对象名称末尾，不删除名称中的型号或不同数字。
        prefix = "v?" if re.match(r"\d+\.\d", version) else ""
        subject = re.sub(r"(?<![a-z0-9_.])" + prefix + re.escape(_normalize(version)) + "$", "", subject).strip() or subject
    return (subject, version, _normalize(event["fact"]), _normalize(event["condition"]))


def _merge(events: list[dict], notified) -> list[dict]:
    """只合并已核验且对象、版本、事实、范围一致的事件，同一段引文可能包含多项变化。"""
    previous = {_identity(event) for check in notified for event in check.events}
    kept = {}
    for event in events:
        key = _identity(event)
        if key in previous:
            continue
        if key not in kept:
            kept[key] = {**event, "evidence": []}
        refs = kept[key]["evidence"]
        for ref in event["evidence"]:
            if ref not in refs and len(refs) < 8:
                refs.append(ref)
    return list(kept.values())


def snoozed_until(check):
    """暂缓以整张建议为单位，即使已到期也不恢复旧卡。"""
    return max((utc(datetime.fromisoformat(item["until"])) for item in check.feedback
                if item["action"] == "snooze" and item.get("until")), default=None)


def _next_deadline(db, task, stamp):
    # 仅在成功复核到期建议时重算。保留条件变化前仍有期限的反馈，不反复触发过期项。
    query = _history(task, FollowupCheck.feedback).where(
        FollowupCheck.outcome == "notify", FollowupCheck.handled.is_(False),
        func.json_array_length(FollowupCheck.feedback) > 0)
    with db.execute(query.execution_options(yield_per=_HISTORY_BATCH)) as rows:
        return min((deadline for row in rows if (deadline := snoozed_until(row)) and deadline > stamp), default=None)


def _matching_notices(db, task, events, stamp):
    """只为精确命中的候选批量查权限。隐藏的记录不能挡住更早的可见提醒。"""
    from app.services.followup_context import historical_sources
    pending = {_identity(event) for event in events}
    query = _history(task, FollowupCheck.events).where(FollowupCheck.outcome == "notify")
    matches = []
    with db.execute(query.execution_options(yield_per=_HISTORY_BATCH)) as rows:
        for batch in rows.partitions():
            hits = {row.run_id: row for row in batch if any(_identity(e) in pending for e in row.events)}
            if not hits:
                continue
            checks = db.execute(select(FollowupCheck.run_id, FollowupCheck.sources, FollowupCheck.method_release_id,
                                       FollowupCheck.handled, FollowupCheck.feedback)
                                .where(FollowupCheck.run_id.in_(hits)))
            # 暂缓到期只放行被暂缓的那次建议，仍须有本轮重新取得的证据。
            eligible = [check for check in checks if check.handled
                        or not (deadline := snoozed_until(check)) or deadline > stamp]
            for run_id in historical_sources(db, task, eligible):
                row = hits[run_id]
                keys = pending.intersection(_identity(event) for event in row.events)
                if keys:
                    matches.append(row)
                    pending.difference_update(keys)
                if not pending:
                    return matches
    return matches


def _result(db, task, decision, stamp):
    if decision["outcome"] == "quiet":
        return decision
    events = _merge(decision["events"], _matching_notices(db, task, decision["events"], stamp))
    if not events:
        return dict(outcome="quiet", events=[], reason="相同事实已经提醒、暂缓或处理。")
    if len(events) != len(decision["events"]):
        return dict(outcome=decision["outcome"], events=events, reason="已合并重复信息，以下为本轮变化。")
    return {**decision, "events": events}


def _save(db, check, outcome, *, reason=None, events=None, sources=None) -> str:
    check.outcome = outcome
    check.reason = reason or _SUMMARY[outcome]
    check.events = events or []
    refs = []
    for source in sources or []:
        ref = _source_ref(source)
        # 仅保留回查公开授权所需的工具名。执行快照和工具参数均不落库。
        if source.get("tool_keys"):
            ref["tool_keys"] = sorted((RESEARCH_KEYS | {"workspace.files.read"}).intersection(source["tool_keys"]))
        refs.append(ref)
    check.sources = refs
    db.flush()
    return _SUMMARY[outcome]


def settle(db, run, result: dict) -> str:
    """调用方已锁 ChatRun。按计划、状态的次序加锁，和正式消息共用一次提交。"""
    from app.services.followup_context import sources_current
    try:
        task = schedule_service.get(db, run.user_id, run.schedule_id, lock=True)
    except HTTPException:
        task = None
    state = db.get(FollowupState, run.schedule_id, with_for_update=True, populate_existing=True)
    check = db.get(FollowupCheck, run.id, populate_existing=True)
    if not check or check.task_id != run.schedule_id:
        raise HTTPException(409, "未找到本次跟进的入队记录")
    if check.outcome:
        return _SUMMARY[check.outcome]
    if (not task or not state or not schedule_service.followup_enabled() or task.delivery != "followup"
            or task.status != "active" or not current_check(db, task, state, check) or run.source != "schedule"
            or check.method_release_id != state.method_release_id
            or run.branch_requests is not None
            or task.project_id != run.project_id or task.conversation_id != run.conversation_id
            or result.get("outcome") == "superseded"):
        return _save(db, check, "superseded")
    try:
        from app.services.followup_learning import resolve_method
        schedule_service.check_scope(db, task)
        resolve_method(db, task, state)
    except HTTPException:
        return _save(db, check, "superseded")
    sources = result.get("sources")
    if result.get("outcome") == "incomplete" or not sources:
        return _save(db, check, "incomplete")
    try:
        if result.get("skipped"):
            if (run.model_attempts or result.get("outcome") != "quiet" or result.get("reason") != UNCHANGED_REASON
                    or needs_check(db, task, state, sources, run_id=run.id, skipped=True)):
                return _save(db, check, "incomplete")
        elif not sources_current(db, task, sources, run=run, evidence=result.get("evidence")):
            return _save(db, check, "superseded")
        decision = validated(dict(action=result.get("outcome"), reason=result.get("reason"),
                                  events=result.get("events")), sources)
    except (ValueError, HTTPException):
        return _save(db, check, "incomplete")
    if decision["outcome"] == "incomplete":
        return _save(db, check, "incomplete")
    # 暂缓期间取得的资料不能因生成耗时跨过截止时间就算作到期后的重新核验。
    stamp = result.get("checked_at") or now()
    final = _result(db, task, decision, stamp)
    state.last_success_run_id = run.id
    state.pending_question = final["events"][0]["next_step"] if final["outcome"] == "prepare" else ""
    if state.snooze_until and utc(state.snooze_until) <= stamp:
        state.snooze_until = _next_deadline(db, task, stamp)
    return _save(db, check, **final, sources=sources)


def _load(db, uid, key, project_id, *, lock=False):
    task = schedule_service.get(db, uid, key, lock=lock)
    if task.delivery != "followup" or not project_id or task.project_id != project_id:
        raise HTTPException(404, "跟进计划不存在")
    state = db.get(FollowupState, task.id, with_for_update=lock, populate_existing=True)
    if not state:
        raise HTTPException(409, "跟进条件不可用")
    return task, state


def _actions(task, state, check, visible) -> list[str]:
    if not visible or check.outcome not in _COMPLETE or check.version > state.version:
        return []
    active = schedule_service.followup_enabled() and task.status == "active"
    if not active or check.version < state.review_from_version:
        if active and check.run_id == state.last_success_run_id:
            return ["revise"]
        # 旧纠正只可缩小复用范围，暂停或停止后仍允许撤回授权。
        previous = latest_revision(check, task.user_id)
        return ["restrict"] if previous and not previous.get("plan_only") else []
    actions = ["revise"]
    if check.outcome == "notify" and not check.handled and not snoozed_until(check):
        if not any(item["action"] == "useful" for item in check.feedback):
            actions.append("useful")
        actions.extend(("handled", "snooze"))
    return actions


def latest_revision(check, uid):
    """先定本次检查的最新纠正，再检查归属与有效性，失效时不能回退。"""
    revisions = [item for item in check.feedback if item.get("action") == "revise"]
    if not revisions or any(type(item.get("version")) is not int for item in revisions):
        return None
    latest = max(revisions, key=lambda item: item["version"])
    if (latest["version"] <= check.version or latest.get("actor_id") != uid
            or not isinstance(latest.get("criteria"), str) or not latest["criteria"].strip()
            or not latest.get("created_at") or type(latest.get("plan_only", False)) is not bool
            or sum(item["version"] == latest["version"] for item in revisions) != 1):
        return None
    return latest


def _feedback_view(item):
    fields = {key: item[key] for key in ("action", "created_at", "version", "until", "criteria") if key in item}
    if item["action"] == "revise" and item.get("plan_only") is True:
        fields["plan_only"] = True
    return fields


def _describe(db, task, state, run_id=None):
    from app.services.followup_context import historical_sources
    try:
        # 关闭开关仍能回查安全历史，禁用资料或撤权后不向页面返回任何派生文本。
        schedule_service.check_scope(db, task, for_history=True)
        readable = True
    except HTTPException:
        readable = False
    query = _successful(task).where(FollowupCheck.outcome.is_not(None))
    rows = db.scalars(query.order_by(FollowupCheck.created_at.desc(), FollowupCheck.run_id.desc()).limit(20)).all()
    if run_id and not any(row.run_id == run_id for row in rows):
        requested = db.scalar(query.where(FollowupCheck.run_id == run_id))
        if not requested:
            raise HTTPException(404, "跟进记录不存在")
        rows.append(requested)
    allowed = historical_sources(db, task, rows) if readable else set()
    checks, question = [], ""
    for check in rows:
        visible = check.run_id in allowed
        actions = _actions(task, state, check, visible)
        if (visible and check.run_id == state.last_success_run_id and check.outcome == "prepare" and check.events
                and state.pending_question == check.events[0]["next_step"]):
            question = state.pending_question
        if visible:
            reason = check.reason
        elif check.outcome in _COMPLETE:
            reason = "来源已不可用，相关内容已隐藏。"
        else:
            reason = _SUMMARY[check.outcome]
        checks.append(dict(run_id=check.run_id, version=check.version, created_at=utc(check.created_at),
                           outcome=check.outcome, reason=reason, events=check.events if visible else [],
                           sources=[_source_ref(s) for s in check.sources] if visible else [], handled=check.handled,
                           pending="handled" in actions, actions=actions,
                           feedback=[_feedback_view(item) for item in check.feedback]))
    return dict(task_id=task.id, version=state.version, enabled=schedule_service.followup_enabled(),
                plan_status=task.status, progress=task.progress,
                learning_enabled=settings.personal_followup_learning, method_release_id=state.method_release_id,
                criteria=state.criteria, prior_decision=state.prior_decision, pending_question=question,
                snooze_until=utc(state.snooze_until) if state.snooze_until else None, checks=checks)


def detail(db, uid, key, project_id, run_id=None):
    task, state = _load(db, uid, key, project_id)
    return _describe(db, task, state, run_id)


def feedback(db, uid, key, project_id, payload):
    """只锁计划和跟进状态。运行按已提交的成功状态读取，不与在途 Worker 逆序加锁。"""
    from app.services.followup_context import historical_sources
    task, state = _load(db, uid, key, project_id, lock=True)
    if state.version != payload.expected_version:
        raise HTTPException(409, "跟进状态已变化，请刷新后重试")
    schedule_service.check_scope(db, task, for_history=payload.action == "restrict")
    check = db.scalar(_successful(task).where(FollowupCheck.run_id == payload.run_id))
    if not check:
        raise HTTPException(404, "跟进记录不存在")
    visible = check.run_id in historical_sources(db, task, [check])
    if payload.action not in _actions(task, state, check, visible):
        raise HTTPException(409, "此操作已不可用，请刷新后重试")
    stamp = now()
    if payload.action == "snooze" and payload.until <= stamp:
        raise HTTPException(422, "暂缓时间必须晚于当前时间")
    if payload.action == "revise":
        previous = latest_revision(check, uid)
        restricted = bool(previous and previous.get("plan_only"))
        plan_only = payload.plan_only if "plan_only" in payload.model_fields_set else restricted
        if payload.criteria == state.criteria and not (
                previous and previous["criteria"] == state.criteria and plan_only != restricted):
            raise HTTPException(409, "提醒条件未变化")
    state.version += 1
    item = dict(action=payload.action, actor_id=uid, version=state.version, created_at=stamp.isoformat())
    if payload.action == "handled":
        check.handled = True
    elif payload.action == "snooze":
        deadline = utc(payload.until)
        item["until"] = deadline.isoformat()
        if not state.snooze_until or utc(state.snooze_until) > deadline:
            state.snooze_until = deadline
    elif payload.action == "restrict":
        # 只追加同一来源的新修订，让已保存的方法失效，绝不写回计划当前条件。
        item.update(action="revise", criteria=latest_revision(check, uid)["criteria"], plan_only=True)
    elif payload.action == "revise":
        state.criteria = item["criteria"] = payload.criteria
        if plan_only:
            item["plan_only"] = True
        if task.public_query and forbids_network(state.criteria):
            task.status = "paused"
            task.next_run_at = None
            task.progress = "新条件禁止联网，请新建仅使用本地资料的跟进。"
    if payload.action == "revise":
        state.review_from_version = state.version
        state.pending_question = ""
    check.feedback = [*check.feedback, item]
    task.updated_at = stamp
    db.flush()
    result = _describe(db, task, state, check.run_id)
    db.commit()
    return result
