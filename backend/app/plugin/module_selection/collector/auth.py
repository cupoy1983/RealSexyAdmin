import hashlib
import json
import os
import re
import secrets
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Annotated

from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.base_schema import AuthSchema, CoreUserSchema
from app.core.dependencies import db_getter
from app.core.exceptions import CustomException
from app.modules.system.menu.model import MenuModel
from app.modules.system.role.model import RoleMenusModel, RoleModel
from app.modules.system.user.model import UserModel, UserRolesModel

PERMISSION = "module_selection:research:access"
bearer = HTTPBearer(auto_error=False)


def registered_worker(token: str) -> dict:
    if not token.startswith("selw_") or not 48 <= len(token) <= 256:
        raise CustomException(msg="采集端凭据无效", status_code=401)
    location = os.environ.get("SELECTION_WORKER_REGISTRY")
    if not location:
        raise CustomException(msg="采集端未授权", status_code=401)
    try:
        path = Path(location)
        if path.is_symlink() or path.stat().st_size > 65536:
            raise ValueError("invalid registry")
        workers = json.loads(path.read_text(encoding="utf-8"))["workers"]
        if not isinstance(workers, list) or len(workers) > 100:
            raise ValueError("invalid workers")
        digest = hashlib.sha256(token.encode()).hexdigest()
        matches = []
        for item in workers:
            if not isinstance(item, dict) or not re.fullmatch(r"[a-f0-9]{64}", item.get("token_sha256", "")):
                raise ValueError("invalid digest")
            if secrets.compare_digest(digest, item["token_sha256"]):
                matches.append(item)
        if len(matches) != 1:
            raise CustomException(msg="采集端凭据无效", status_code=401)
        worker = matches[0]
        if worker.get("enabled") is not True:
            raise CustomException(msg="采集端已停用", status_code=401)
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", worker["id"]) or type(worker["user_id"]) is not int or worker["user_id"] < 1:
            raise ValueError("invalid identity")
        if worker.get("expires_at"):
            deadline = datetime.fromisoformat(worker["expires_at"].replace("Z", "+00:00"))
            if deadline.tzinfo is None:
                raise ValueError("expiry requires timezone")
            if deadline <= datetime.now(UTC):
                raise CustomException(msg="采集端凭据已过期", status_code=401)
        return worker
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        raise CustomException(msg="采集端授权配置不可用", status_code=503) from None


async def machine_auth(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
    db: Annotated[AsyncSession, Depends(db_getter)],
) -> AuthSchema:
    if credentials is None:
        raise CustomException(msg="采集端未认证", status_code=401)
    worker = registered_worker(credentials.credentials)
    auth = await collector_identity(db, worker["user_id"])
    request.state.ctx = SimpleNamespace(user_username="collector:" + worker["id"])
    request.state.collector_id = worker["id"]
    rotation_id = worker.get("rotation_id")
    if isinstance(rotation_id, str) and re.fullmatch(r"[a-f0-9]{32}", rotation_id):
        request.state.collector_rotation_id = rotation_id
    return auth


async def collector_identity(db, user_id: int) -> AuthSchema:
    user = await db.scalar(select(UserModel).where(UserModel.id == user_id, UserModel.is_deleted.is_(False)))
    if user is None or user.status != 0:
        raise CustomException(msg="采集端绑定账号不可用", status_code=403)
    if not user.is_superuser:
        permission = await db.scalar(select(MenuModel.id).join(RoleMenusModel, RoleMenusModel.menu_id == MenuModel.id)
            .join(RoleModel, RoleModel.id == RoleMenusModel.role_id)
            .join(UserRolesModel, UserRolesModel.role_id == RoleModel.id).where(
                UserRolesModel.user_id == user.id, RoleModel.status == 0, RoleModel.is_deleted.is_(False),
                MenuModel.status == 0, MenuModel.is_deleted.is_(False), MenuModel.permission == PERMISSION,
            ).limit(1))
        if permission is None:
            raise CustomException(msg="采集端绑定账号无选品权限", status_code=403)
    core_user = CoreUserSchema.model_validate(user).model_copy(update={"is_superuser": False})
    return AuthSchema(user=core_user, permissions=[PERMISSION])
