"""绑定账号的 Web 权限，与旧网关在线状态无关。"""

from typing import Annotated

from fastapi import Depends, HTTPException
from sqlalchemy.orm import Session

from app.api.deps import get_current_user, get_db
from app.models.user import User
from app.services.personal_tasks import owner_id

DB = Annotated[Session, Depends(get_db)]
Current = Annotated[User, Depends(get_current_user)]


def require_owner(user: Current):
    if not owner_id() or user.id != owner_id():
        raise HTTPException(404, "个人助手未启用")
    return user.id


Owner = Annotated[str, Depends(require_owner)]
