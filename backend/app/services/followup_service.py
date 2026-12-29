"""在既有运行事务里复核计划、证据、事件和交付状态。"""

from difflib import SequenceMatcher
import re
import unicodedata

from fastapi import HTTPException
from sqlalchemy import or_, select

from app.core.config import settings
from app.models.chat_run import ChatRun
from app.models.personal import FollowupCheck, FollowupState
from app.services import schedule_service
from app.services.followup_decision import validated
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
_COMPLETE = ("quiet", "prepare", "notify")
UNCHANGED_REASON = "所选资料修订和提醒条件未变，本次未调用模型。"
_SOURCE_KEYS = ("label", "title", "file_id", "revision_id", "url")


def _source_ref(source):
    return {key: source.get(key) for key in _SOURCE_KEYS}


def needs_check(db, task, state, sources, *, run_id) -> bool:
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
            or last.outcome not in _COMPLETE or last.version != state.version
            or last.sources != [_source_ref(item) for item in sources]):
        return True
    return not sources_current(db, task, sources)


def _successful(task):
    return (select(FollowupCheck).join(ChatRun, ChatRun.id == FollowupCheck.run_id)
            .where(FollowupCheck.task_id == task.id, ChatRun.schedule_id == task.id,
                   ChatRun.project_id == task.project_id, ChatRun.conversation_id == task.conversation_id,
                   ChatRun.user_id == task.user_id, ChatRun.source == "schedule", ChatRun.status == "succeeded")
            .execution_options(populate_existing=True))


def recent_context(db, task, state) -> list[str]:
    """保留已处理记录，条件变更前的结论不再注入。旧引文和用户反馈不作为新证据。"""
    from app.services.followup_context import historical_sources
    query = (_successful(task).where(FollowupCheck.version.between(state.review_from_version, state.version),
                                     FollowupCheck.outcome.in_(_COMPLETE),
                                     or_(ChatRun.model_attempts > 0, FollowupCheck.reason != UNCHANGED_REASON))
             .order_by(FollowupCheck.created_at.desc(), FollowupCheck.run_id.desc()).limit(3))
    history = []
    rows = db.scalars(query).all()
    visible = historical_sources(db, task, rows)
    for check in rows:
        if check.run_id not in visible:
            continue
        parts = []
        if (check.run_id == state.last_success_run_id and check.outcome == "prepare" and check.events
                and state.pending_question == check.events[0]["next_step"]):
            parts.append("待查问题：" + state.pending_question)
        summary = _SUMMARY[check.outcome].split("。")[0]
        if check.outcome == "notify":
            summary = "已提醒且已处理" if check.handled else "已提醒"
            # 先保留对象和版本，避免较长的理由挤掉已通知的范围。
            for event in check.events:
                parts.append(event["subject"] + (" 版本 " + event["version"] if event.get("version") else ""))
        parts.extend(event["fact"] for event in check.events)
        parts.append(check.reason)
        for part in parts:
            if len(summary) + len(part) + 1 <= 400:
                summary += " " + part
        if safe_summary(summary) == summary:
            history.append(summary)
    return history[::-1]


def _normalize(value: str) -> str:
    return re.sub(r"[\s，,。；;：:！!、]+", "", unicodedata.normalize("NFKC", value).casefold())


def _version_pattern(version: str) -> str:
    # 保留完整版本边界，避免将正式版与更长版本、预发布版混同。
    body = r"\s+".join(map(re.escape, version.split()))
    return r"(?<![a-z0-9_.])v?" + body + r"(?![a-z0-9_]|[.+-][a-z0-9])"


def _release(event: dict, version: str) -> tuple[str, set[str]]:
    """只有引文中对象与版本相邻才建立关联。保留发布原句供比较转载。"""
    subject = unicodedata.normalize("NFKC", event["subject"]).casefold().strip()
    if not re.search(r"\d", version):
        return _normalize(subject), set()
    pattern = _version_pattern(version)
    subject = re.sub(pattern + r"\s*(?:稳定版|正式版|测试版)?$", "", subject).strip()
    if not subject:
        return _normalize(event["subject"]), set()
    # “产品名 型号”常在引文中只写型号。跨轮比较仍须完整对象名一致。
    anchor = re.compile(r"(?<![\w-])" + re.escape(subject.split()[-1]) + r"\s*" + pattern)
    claims = set()
    for ref in event["evidence"]:
        quote = unicodedata.normalize("NFKC", ref["quote"]).casefold()
        for match in anchor.finditer(quote):
            claims.add(_normalize(re.split(r"[。！？\n]", quote[match.end():], maxsplit=1)[0]))
    return _normalize(subject), claims


def _identity(event: dict) -> tuple:
    # 版本内的空白只合并，不删除。否则两个独立数字也会拼成另一个版本。
    version = " ".join(_normalize(part) for part in event.get("version", "").split())
    version = re.sub(r"^v(?=\d)", "", version)
    subject, claims = _release(event, version)
    return (subject, version, _normalize(event["fact"]), _normalize(event["condition"]),
            {_normalize(ref["quote"]) for ref in event["evidence"]}, claims)


def _compare(current, previous, *, once=False) -> str:
    subject, version, fact, condition, quotes, claims = current
    old_subject, old_version, old_fact, old_condition, old_quotes, old_claims = previous
    if version and old_version and version != old_version:
        return "new"
    if subject == old_subject and claims and old_claims:
        if once:
            return "repeat"
        # 同一句可涉及多项变化，候选改写了事实或范围时先备稿。
        if (claims & old_claims) - {""} and (fact, condition) != (old_fact, old_condition):
            return "uncertain"
    same_quote = bool(quotes & old_quotes)
    if subject == old_subject and condition == old_condition:
        if fact == old_fact:
            return "repeat"
        # 相同引文可包含多项变化。事实不能确定为同一项时先留给用户核对。
        if same_quote or SequenceMatcher(None, fact, old_fact).ratio() >= 0.7:
            return "uncertain"
    if same_quote or (fact == old_fact and condition == old_condition):
        return "uncertain"
    return "new"


def _merge(events: list[dict], notified, sources: list[dict], *, criteria="") -> tuple[list[dict], bool]:
    """同轮转载合并出处，跨轮已提醒事件不发布。URL 和模型自拟的标题都不是事件标识。"""
    previous = [_identity(event) for check in notified for event in check.events]
    # 只接受完整、明确的限制，否定句或附带例外时沿用逐事实判断。
    once = bool(re.search(r"(?:^|[。，；,;\n])(?:请)?(?:每个?|同一)版本(?:[只仅]提醒一次|不重复提醒)(?=$|[。；;\n])",
                          re.sub(r"[^\S\n]+", "", criteria)))
    documents = {item["label"]: unicodedata.normalize("NFKC", item["text"]).casefold() for item in sources}
    kept, uncertain = [], False
    for event in events:
        key = _identity(event)
        comparisons = {_compare(key, other, once=once) for other in previous}
        if "repeat" in comparisons:
            continue
        match = next((item for item in kept if _compare(key, _identity(item)) == "repeat"), None)
        if match:
            for ref in event["evidence"]:
                if ref not in match["evidence"]:
                    match["evidence"].append(ref)
            continue
        # 版本必须在引用的正文里可查，不能靠更换模型生成的版本绕过判重。
        version = key[1]
        if version:
            pattern = re.compile(_version_pattern(version))
            if not any(pattern.search(documents[ref["label"]]) for ref in event["evidence"]):
                uncertain = True
        if "uncertain" in comparisons or any(_compare(key, _identity(item)) == "uncertain" for item in kept):
            uncertain = True
        kept.append(event)
    return kept, uncertain


def _result(db, task, state, decision, sources):
    if decision["outcome"] == "quiet":
        return decision
    notified = _successful(task).where(FollowupCheck.outcome == "notify")
    history = db.scalars(notified)
    # 暂缓到期只放行被暂缓的那次建议，仍须有本轮重新取得的证据。
    eligible = (check for check in history if check.handled or not any(
        item["action"] == "snooze" for item in check.feedback))
    events, uncertain = _merge(decision["events"], eligible, sources, criteria=state.criteria)
    if not events:
        return dict(outcome="quiet", events=[], reason="相同事实已经提醒或处理。")
    if state.snooze_until and utc(state.snooze_until) > now():
        return dict(outcome="quiet", events=[], reason="仍在暂缓期内，到期后重新核对。")
    if uncertain:
        return dict(outcome="prepare", events=events, reason="版本或变化是否独立尚待核对。")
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
            or task.status != "active" or check.version != state.version or run.source != "schedule"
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
                    or needs_check(db, task, state, sources, run_id=run.id)):
                return _save(db, check, "incomplete")
        elif not sources_current(db, task, sources, run=run, evidence=result.get("evidence")):
            return _save(db, check, "superseded")
        decision = validated(dict(action=result.get("outcome"), reason=result.get("reason"),
                                  events=result.get("events")), sources)
    except (ValueError, HTTPException):
        return _save(db, check, "incomplete")
    final = _result(db, task, state, decision, sources)
    state.last_success_run_id = run.id
    state.pending_question = final["events"][0]["next_step"] if final["outcome"] == "prepare" else ""
    if state.snooze_until and utc(state.snooze_until) <= now():
        state.snooze_until = None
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
    if (not visible or not schedule_service.followup_enabled() or task.status != "active"
            or check.outcome not in _COMPLETE or check.version > state.version):
        return []
    if check.version < state.review_from_version:
        # 最近一次有效检查仍可用于更正刚改错的条件，旧卡始终不会重新待看。
        return ["revise"] if check.run_id == state.last_success_run_id else []
    actions = ["revise"]
    if check.outcome == "notify" and not check.handled and not state.snooze_until:
        if not any(item["action"] == "useful" for item in check.feedback):
            actions.append("useful")
        actions.extend(("handled", "snooze"))
    return actions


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
                           pending="handled" in actions, actions=actions, feedback=[
                               {key: item[key] for key in ("action", "created_at", "version", "until", "criteria")
                                if key in item} for item in check.feedback]))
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
    schedule_service.check_scope(db, task)
    check = db.scalar(_successful(task).where(FollowupCheck.run_id == payload.run_id))
    if not check:
        raise HTTPException(404, "跟进记录不存在")
    visible = check.run_id in historical_sources(db, task, [check])
    if payload.action not in _actions(task, state, check, visible):
        raise HTTPException(409, "此操作已不可用，请刷新后重试")
    stamp = now()
    if payload.action == "snooze" and payload.until <= stamp:
        raise HTTPException(422, "暂缓时间必须晚于当前时间")
    if payload.action == "revise" and payload.criteria == state.criteria:
        raise HTTPException(409, "提醒条件未变化")
    state.version += 1
    item = dict(action=payload.action, actor_id=uid, version=state.version, created_at=stamp.isoformat())
    if payload.action == "handled":
        check.handled = True
    elif payload.action == "snooze":
        state.snooze_until = utc(payload.until)
        item["until"] = state.snooze_until.isoformat()
    elif payload.action == "revise":
        state.criteria = item["criteria"] = payload.criteria
        if task.public_query and forbids_network(state.criteria):
            task.status = "paused"
            task.next_run_at = None
            task.progress = "新条件禁止联网，请新建仅使用本地资料的跟进。"
    if payload.action in ("snooze", "revise"):
        state.review_from_version = state.version
        state.pending_question = ""
    check.feedback = [*check.feedback, item]
    task.updated_at = stamp
    db.flush()
    result = _describe(db, task, state, check.run_id)
    db.commit()
    return result
