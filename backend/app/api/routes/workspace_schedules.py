"""仅绑定本人可见的计划入口。"""

from fastapi import APIRouter, Query

from app.api.personal_access import DB, Owner, Current
from app.services import workspace_authorization as auth
from app.schemas.schedule import Draft, FollowupFeedback, FollowupMethodRequest, FollowupSuggestionRequest, Grant, Policy, Trigger
from app.services import followup_inbox, followup_learning, followup_service, followup_suggestion, schedule_service

router = APIRouter(tags=["workspace_schedules"])


@router.get("/workspace/followups")
def followup_inbox_page(db: DB, uid: Owner, project_id: str = Query(min_length=1, max_length=36),
                        cursor: str | None = Query(None, max_length=512), limit: int = Query(20, ge=1, le=100)):
    return followup_inbox.page(db, uid, project_id, cursor, limit)


@router.get("/workspace/schedules")
def schedules(db: DB, uid: Owner, project_id: str | None = None,
              cursor: str | None = Query(None, max_length=512), limit: int = Query(20, ge=1, le=100)):
    return schedule_service.page(db, uid, project_id, cursor, limit)


@router.get("/workspace/schedules/{key}")
def schedule_detail(key: str, db: DB, uid: Owner):
    return schedule_service.detail(db, uid, key)


@router.get("/workspace/schedules/{key}/followup")
def followup_detail(key: str, db: DB, uid: Owner, project_id: str = Query(min_length=1, max_length=36),
                    run_id: str | None = Query(None, min_length=1, max_length=36)):
    return followup_service.detail(db, uid, key, project_id, run_id)


@router.get("/workspace/schedules/{key}/followup/methods")
def followup_methods(key: str, db: DB, uid: Owner, project_id: str = Query(min_length=1, max_length=36)):
    return followup_learning.describe(db, uid, key, project_id)


@router.post("/workspace/schedules/{key}/followup/methods")
def followup_method_change(key: str, payload: FollowupMethodRequest, db: DB, uid: Owner,
                           project_id: str = Query(min_length=1, max_length=36)):
    return followup_learning.manage(db, uid, key, project_id, payload)


@router.post("/workspace/schedules/{key}/followup/methods/suggest")
async def suggest_method(key: str, payload: FollowupSuggestionRequest, db: DB, uid: Owner,
                         project_id: str = Query(min_length=1, max_length=36)):
    return await followup_suggestion.suggest(db, uid, key, project_id, payload)


@router.post("/workspace/schedules/{key}/followup/feedback")
def followup_feedback(key: str, payload: FollowupFeedback, db: DB, uid: Owner,
                      project_id: str = Query(min_length=1, max_length=36)):
    return followup_service.feedback(db, uid, key, project_id, payload)


@router.post("/workspace/schedules")
def schedule_draft(payload: Draft, db: DB, uid: Owner):
    return schedule_service.draft(db, uid, payload)


@router.post("/workspace/schedules/{key}/run")
def schedule_run(key: str, payload: Trigger, db: DB, uid: Owner):
    return schedule_service.manual(db, uid, key, payload)


@router.get("/workspace/research-policy")
def research_policy(db: DB, user: Current, project_id: str):
    return auth.policy(db, user.id, project_id)


@router.patch("/workspace/research-policy")
def update_research_policy(db: DB, user: Current, project_id: str, payload: Policy):
    return auth.policy(db, user.id, project_id, payload)


@router.get("/workspace/schedules/{key}/grants")
def schedule_grants(key: str, db: DB, uid: Owner):
    return auth.grants(db, uid, key)


@router.post("/workspace/schedules/{key}/grants")
def grant_schedule(key: str, db: DB, uid: Owner, payload: Grant):
    return auth.grants(db, uid, key, payload=payload)


@router.post("/workspace/schedules/{key}/grants/{grant_id}/revoke")
def revoke_schedule(key: str, grant_id: str, db: DB, uid: Owner):
    return auth.grants(db, uid, key, revoke=grant_id)


@router.post("/workspace/schedules/{key}/{action}")
def schedule_control(key: str, action: str, db: DB, uid: Owner):
    return schedule_service.control(db, uid, key, action)
