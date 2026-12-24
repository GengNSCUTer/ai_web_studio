"""仅绑定本人可见的计划入口。"""

from fastapi import APIRouter, Query

from app.api.personal_access import DB, Owner
from app.schemas.schedule import Draft, Trigger
from app.services import schedule_service

router = APIRouter(tags=["workspace_schedules"])


@router.get("/workspace/schedules")
def schedules(db: DB, uid: Owner, project_id: str | None = None,
              cursor: str | None = Query(None, max_length=512), limit: int = Query(20, ge=1, le=100)):
    return schedule_service.page(db, uid, project_id, cursor, limit)


@router.get("/workspace/schedules/{key}")
def schedule_detail(key: str, db: DB, uid: Owner):
    return schedule_service.detail(db, uid, key)


@router.post("/workspace/schedules")
def schedule_draft(payload: Draft, db: DB, uid: Owner):
    return schedule_service.draft(db, uid, payload)


@router.post("/workspace/schedules/{key}/run")
def schedule_run(key: str, payload: Trigger, db: DB, uid: Owner):
    return schedule_service.manual(db, uid, key, payload)


@router.post("/workspace/schedules/{key}/{action}")
def schedule_control(key: str, action: str, db: DB, uid: Owner):
    return schedule_service.control(db, uid, key, action)
