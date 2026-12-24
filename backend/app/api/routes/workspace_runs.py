"""任务中心只读入口。操作和详情仍由各来源服务鉴权。"""

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from app.api.deps import get_current_user, get_db
from app.models.user import User
from app.services.workspace_runs import workspace_page

router = APIRouter(prefix="/workspace", tags=["workspace"])


def page_options(db: Annotated[Session, Depends(get_db)], user: Annotated[User, Depends(get_current_user)],
                 project_id: str | None = Query(None, min_length=1, max_length=36, pattern=r"^[^\x00]+$",
                     description="省略时查询全部项目，none 只查询无项目记录"),
                 limit: int = Query(30, ge=1, le=100), cursor: str | None = Query(None, max_length=512)):
    return dict(db=db, uid=user.id, project_id=project_id, limit=limit, cursor=cursor)


@router.get("/runs")
def runs(options: Annotated[dict, Depends(page_options)],
         source: Literal["chat", "agent", "personal"] | None = None,
         run: str | None = Query(None, min_length=1, max_length=36, pattern=r"^[^\x00]+$")):
    if (source is None) != (run is None) or (run and options["cursor"] is not None):
        raise HTTPException(422, "精确查询需同时指定 source 和 run，且不使用分页游标")
    return workspace_page(**options, pending=False, source=source, run=run)


@router.get("/pending")
def pending(options: Annotated[dict, Depends(page_options)]):
    return workspace_page(**options, pending=True)
