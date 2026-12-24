"""任务日历、授权和收件箱共用的事务操作。"""

import os
from datetime import UTC, datetime

from fastapi import HTTPException
from sqlalchemy import case, func, select

from app.models.personal import PersonalEvent, PersonalHandoff, PersonalRun, PersonalTask
from app.models.user import User


def owner_id():
    return os.getenv("AIWS_PERSONAL_USER_ID", "").strip()


def now():
    return datetime.now(UTC)


def utc(value):
    return value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)


def lock_owner(db, uid):
    # 同一账号的创建请求串行检查幂等键，避免并发重试重复建任务。
    if not db.scalar(select(User.id).where(User.id == uid).with_for_update()):
        raise HTTPException(404, "账号不存在")


def legacy_history(uid):
    """已移交计划只开放原有回执，不给新建的工作区计划增加旧入口。"""
    transferred = select(PersonalHandoff.task_id).where(PersonalHandoff.user_id == uid,
        PersonalHandoff.task_id == PersonalTask.id, PersonalHandoff.returned_at.is_(None)).exists()
    return (PersonalTask.scheduler == "legacy") | ((PersonalTask.scheduler == "workspace") & transferred)


def owned(db, model, uid, key, *, lock=True):
    query = select(model).where(model.user_id == uid, model.id == key)
    obj = db.scalar(query.with_for_update() if lock else query)
    if not obj:
        raise HTTPException(404, "记录不存在")
    return obj


def changed(db, uid):
    db.add(PersonalEvent(user_id=uid, created_at=now()))


def receipt_fields(postgres):
    """只在数据库内展开对象，缺损的历史回执不能中断分页或被当作有效交付。"""
    raw = PersonalRun.calls
    valid = (func.json_typeof(raw) if postgres else func.json_type(raw)) == "object"
    columns = ("key", "value") if postgres else ("key", "value", "type")
    calls = func.json_each(case((valid, raw))).table_valued(*columns, joins_implicitly=True)

    def field(*path):
        if postgres:
            return func.json_extract_path_text(calls.c.value, *path)
        return case((calls.c.type == "object", func.json_extract(calls.c.value, "$." + ".".join(path))))

    return valid, calls, field
