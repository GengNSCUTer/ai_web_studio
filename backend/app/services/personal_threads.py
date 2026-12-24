"""旧对话分页和一次性导入。只选取对话字段，不读取工具参数、授权和执行记录正文。"""

from base64 import b64decode, urlsafe_b64encode
from datetime import datetime
import re

from fastapi import HTTPException
from sqlalchemy import and_, case, func, select, tuple_
from sqlalchemy.orm import aliased

from app.core.config import settings
from app.models.conversation import Conversation
from app.models.message import Message
from app.models.personal import PersonalRun as Run, PersonalTask as Task, PersonalThreadLink as Link
from app.models.project import Project
from app.models.user_setting import UserSetting
from app.services.memory_extraction_policy import REDACTED, redact_source
from app.services.personal_tasks import lock_owner, owned
from app.services.tools.schemas import SENSITIVE_TEXT_PATTERNS


# 为 JSON、授权头和含密码的 URL 补充常规键值文本以外的脱敏。
_INLINE_SECRET = re.compile(
    r"(?i)https?://[^/\s]+:[^/\s]+@|(?:authorization|cookie)\s*:\s*\S+|"
    r"[\x22\x27](?:[\w-]*(?:password|passwd|secret|token|credential|api[_-]?key)|authorization|密码|密钥)[\x22\x27]\s*:"
)


def safe_summary(text):
    if _INLINE_SECRET.search(text):
        return REDACTED
    text = redact_source(text)
    for pattern in SENSITIVE_TEXT_PATTERNS:
        text = pattern.sub('***', text)
    return text


def _cursor(stamp, key):
    return urlsafe_b64encode(f"{stamp.isoformat()} {key}".encode()).decode()


def _before(cursor):
    try:
        stamp, key = b64decode(cursor, altchars=b'-_', validate=True).decode().split(' ', 1)
        if not key or '\0' in key or len(key) > 80:
            raise ValueError
        return datetime.fromisoformat(stamp), key
    except ValueError:
        raise HTTPException(422, "历史游标无效") from None


def _nonempty(value):
    for char in '\t\r\n':
        value = func.replace(value, char, ' ')
    return func.trim(value) != ''


_USABLE = and_(Run.status == 'succeeded', Run.error == '', _nonempty(Task.goal), _nonempty(Run.summary))


def _rounds(uid, *columns):
    return select(*columns).select_from(Task).outerjoin(Run, and_(
        Run.task_id == Task.id, Run.user_id == uid)).where(Task.user_id == uid, Task.thread_id.is_not(None))


def owned_project(uid):
    return Task.project_id.is_(None) | Task.project_id.in_(select(Project.id).where(Project.user_id == uid))


def visible_threads(uid, thread_id=None):
    # 按完整线程判定，不能通过指定项目读取混合线程中的部分内容。
    query = select(Task.thread_id).where(Task.user_id == uid, Task.thread_id.is_not(None))
    if thread_id is not None:
        query = query.where(Task.thread_id == thread_id)
    return query.group_by(Task.thread_id).having(
        func.count(func.distinct(func.coalesce(Task.project_id, ''))) == 1,
        func.min(case((owned_project(uid), 1), else_=0)) == 1)


def _threads(uid, thread_id, project_id):
    grouped = _rounds(uid, Task.thread_id, func.max(Task.updated_at).label('updated_at'),
        func.min(Task.project_id).label('project_id'),
        func.sum(case((Run.status.not_in(('succeeded', 'failed', 'cancelled')), 1), else_=0)).label('busy'),
        func.sum(case((_USABLE, 1), else_=0)).label('usable'), func.count().label('total'))
    grouped = grouped.where(Task.thread_id.in_(visible_threads(uid, thread_id)))
    g = grouped.group_by(Task.thread_id).subquery().c
    first = aliased(Task)
    title = select(first.title).where(first.user_id == uid, first.thread_id == g.thread_id).order_by(
        first.created_at, first.id).limit(1).scalar_subquery()
    query = select(*g, title.label('title'), Link.thread_id.label('linked'),
        Conversation.id.label('conversation_id'), Conversation.project_id.label('target_project')).outerjoin(
        Link, and_(Link.thread_id == g.thread_id, Link.user_id == uid)).outerjoin(
        Conversation, and_(Conversation.id == Link.conversation_id, Conversation.user_id == uid))
    if project_id:
        query = query.where(g.project_id == (None if project_id == 'none' else project_id))
    return query, g


def _describe(row):
    reason = None
    if row.busy:
        reason = '请等待旧对话结束'
    elif row.linked and not row.conversation_id:
        reason = '续聊会话已删除或不可用'
    elif row.linked and row.target_project != row.project_id:
        reason = '续聊会话已移动到其他项目'
    elif not row.usable:
        reason = '没有可导入的完整问答'
    return dict(thread_id=row.thread_id, title=safe_summary(row.title), updated_at=row.updated_at,
                project_id=row.project_id, gap_count=row.total - row.usable,
                can_continue=not reason, blocked_reason=reason, conversation_id=None if reason else row.conversation_id)


def threads(db, uid, project_id, cursor, limit):
    query, g = _threads(uid, None, project_id)
    if cursor:
        query = query.where(tuple_(g.updated_at, g.thread_id) < _before(cursor))
    rows = db.execute(query.order_by(g.updated_at.desc(), g.thread_id.desc()).limit(limit + 1)).all()
    after = _cursor(rows[limit-1].updated_at, rows[limit-1].thread_id) if len(rows) > limit else None
    return dict(items=[_describe(row) for row in rows[:limit]], next_cursor=after)


def _thread(db, uid, thread_id):
    row = db.execute(_threads(uid, thread_id, None)[0]).one_or_none()
    if not row:
        raise HTTPException(404, '旧对话不存在')
    return _describe(row)


def _messages(uid, thread_id):
    return _rounds(uid, Task.id, Task.created_at, Task.updated_at, Task.goal, Run.id.label('run_id'),
                   Run.status, Run.summary, _USABLE.label('usable')).where(Task.thread_id == thread_id)


def messages(db, uid, thread_id, cursor, limit):
    thread = _thread(db, uid, thread_id)
    query = _messages(uid, thread_id)
    if cursor:
        stamp, key = _before(cursor)
        try:
            task_id, run_id = key.split(':', 1)
        except ValueError:
            raise HTTPException(422, '历史游标无效') from None
        query = query.where(tuple_(Task.created_at, Task.id, func.coalesce(Run.id, '')) < (stamp, task_id, run_id))
    rows = db.execute(query.order_by(Task.created_at.desc(), Task.id.desc(), Run.id.desc()).limit(limit + 1)).all()
    after = None
    if len(rows) > limit:
        rows.pop()
        last = rows[-1]
        after = _cursor(last.created_at, f"{last.id}:{last.run_id or ''}")
    result = []
    for row in reversed(rows):
        common = dict(run_id=row.run_id, run_status=row.status or 'missing', gap=not row.usable)
        result.append(dict(**common, id=row.id, role='user', content=safe_summary(row.goal), created_at=row.created_at))
        result.append(dict(**common, id=row.run_id or 'missing-' + row.id, role='assistant', created_at=row.updated_at,
                           content=safe_summary(row.summary) if row.usable else '本轮没有完整答复，续聊将跳过。'))
    return dict(thread=thread, items=result, next_cursor=after)


def continue_thread(db, uid, thread_id):
    # 发旧消息使用同一把锁。映射即使在目标删除后也保留，重试不能复活已删内容。
    lock_owner(db, uid)
    thread = _thread(db, uid, thread_id)
    if thread['blocked_reason']:
        raise HTTPException(409, thread['blocked_reason'])
    pid = thread['project_id']
    project = owned(db, Project, uid, pid) if pid else None
    if thread['conversation_id']:
        target = owned(db, Conversation, uid, thread['conversation_id'])
        if target.project_id != pid:
            raise HTTPException(409, '续聊会话已移动到其他项目')
        link = db.get(Link, (uid, thread_id))
    else:
        model = (project and project.default_model) or db.scalar(select(UserSetting.default_model).where(
            UserSetting.user_id == uid)) or settings.ollama_default_model
        target = Conversation(user_id=uid, project_id=pid, title=thread['title'][:255], model_name=model)
        db.add(target)
        db.flush()
        query = _messages(uid, thread_id).where(_USABLE).order_by(Task.created_at, Task.id, Run.id)
        sequence = 0
        for row in db.execute(query.execution_options(yield_per=100)):
            for role, text in (('user', row.goal), ('assistant', row.summary)):
                sequence += 1
                db.add(Message(conversation_id=target.id, role=role, content=safe_summary(text), sequence=sequence,
                               origin='personal_history', personal_run_id=row.run_id))
            if sequence % 200 == 0:
                db.flush()
        target.message_sequence_high_water = target.memory_scan_cursor = target.memory_extraction_cursor = sequence
        link = Link(user_id=uid, thread_id=thread_id, conversation_id=target.id,
                    imported_pairs=sequence // 2, gap_count=thread['gap_count'])
        db.add(link)
    result = dict(thread_id=thread_id, conversation_id=target.id, imported_pairs=link.imported_pairs,
                  gap_count=link.gap_count)
    db.commit()
    return result
