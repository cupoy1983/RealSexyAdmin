"""幂等登记选品菜单，默认只预览；--apply 才入库，--role 追加授权。"""

import argparse
import asyncio

from sqlalchemy import select

from app.core.base_model import MappedBase
from app.core.database import async_db_session, async_engine
from app.modules.system.menu.model import MenuModel
from app.modules.system.role.model import RoleMenusModel, RoleModel
from app.utils.import_util import ImportUtil

PERMISSION = "module_selection:research:access"


async def sync_menu(db, role_codes: list[str]) -> list[int]:
    roles = list((await db.scalars(select(RoleModel).where(
        RoleModel.code.in_(role_codes), RoleModel.is_deleted.is_(False),
    ))).all()) if role_codes else []
    if {role.code for role in roles} != set(role_codes):
        raise ValueError("指定角色不存在，未修改菜单与授权")
    nodes = [
        ("SelectionRoot", {"name": "选品助理", "title": "选品助理", "type": 1, "route_path": "/selection",
                           "component_path": "Layout", "redirect": "/selection/research", "icon": "ri:search-eye-line", "order": 35}),
        ("SelectionResearch", {"name": "类目研究", "title": "类目研究", "type": 2, "route_path": "research",
                               "component_path": "module_selection/research/index", "icon": "ri:search-line", "order": 1}),
        ("SelectionResearchAccess", {"name": "选品访问", "type": 3, "permission": PERMISSION, "order": 1}),
    ]
    parent = None
    ids = []
    for route_name, fields in nodes:
        row = await db.scalar(select(MenuModel).where(MenuModel.route_name == route_name))
        if row is None:
            row = MenuModel(route_name=route_name)
            db.add(row)
        for key, value in fields.items():
            setattr(row, key, value)
        row.parent_id, row.is_deleted, row.status = parent, False, 0
        await db.flush()
        ids.append(row.id)
        parent = row.id
    for role in roles:
        for menu_id in ids:
            exists = await db.scalar(select(RoleMenusModel).where(
                RoleMenusModel.role_id == role.id, RoleMenusModel.menu_id == menu_id,
            ))
            if exists is None:
                db.add(RoleMenusModel(role_id=role.id, menu_id=menu_id))
    await db.flush()
    return ids


async def run(args):
    ImportUtil.find_models(MappedBase)
    try:
        async with async_db_session() as db:
            ids = await sync_menu(db, args.role)
            if args.apply:
                await db.commit()
                print(f"选品菜单已同步：{ids}；账号需重新登录刷新菜单及权限")
            else:
                await db.rollback()
                print(f"预览完成：3 个菜单节点，权限 {PERMISSION}，未写入；使用 --apply 应用")
    finally:
        await async_engine.dispose()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--role", action="append", default=[])
    parser.add_argument("--apply", action="store_true")
    asyncio.run(run(parser.parse_args()))


if __name__ == "__main__":
    main()
