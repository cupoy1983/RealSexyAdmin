"""把「商品中心 / 商品档案」菜单同步进系统（幂等）。

结构：
    商品中心（目录，/product）
    └── 商品档案（页面，左商品分类树 + 右商品表）
        └── 按钮：查询 / 同步 / 编辑 / 删除 / 新增 / 1688 采集

    按钮权限点一次建齐；2026-11-24 编码规则给齐后新增按钮已放开，
    末级类目编码前缀配置复用「编辑」权限，不另建按钮权限；
    2026-11-25 采集弹框（登录／状态／检查）新增「1688 采集」按钮权限点，
    权限串 module_product:capture:session（ADR-0046 决策 14f）。
    2026-11-27 商品A33 删除无调用方的 `/archive/detail/{id}` 接口，
    同步移除「详情」按钮权限点（历史记录需另行软删，本脚本只增不删）。

行为：按 (name, parent_id) 判重，已存在则更新字段；权限授给 ADMIN/SUPER_ADMIN，
可用 --role 追加。不删除任何既有菜单。

用法（在 backend 目录下执行）：
    python app/plugin/module_product/scripts/sync_product_menu.py
    python app/plugin/module_product/scripts/sync_product_menu.py --role SUPER_ADMIN
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[4]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from sqlalchemy import false, select, text  # noqa: E402

from app.core.base_model import MappedBase  # noqa: E402
from app.core.database import async_db_session  # noqa: E402
from app.core.logger import logger  # noqa: E402
from app.modules.system.menu.model import MenuModel  # noqa: E402
from app.utils.import_util import ImportUtil  # noqa: E402

ImportUtil.find_models(MappedBase)

DEFAULT_MANAGE_ROLE_CODES = ["SUPER_ADMIN", "ADMIN"]

# (名称, 路由名, 路径, 组件, 图标, 顺序, [(按钮名, 权限串)])
PAGES = [
    (
        "类目映射", "ProductCategoryMapping", "category-mapping", "module_product/category_mapping/index",
        "ri:links-line", 3,
        [("查询", "module_product:category_mapping:query"), ("编辑", "module_product:category_mapping:update")],
    ),
    (
        "商品档案",
        "ProductArchive",
        "archive",
        "module_product/archive/index",
        "ri:archive-line",
        1,
        [
            ("查询", "module_product:archive:query"),
            ("同步", "module_product:archive:sync"),
            ("编辑", "module_product:archive:update"),
            ("删除", "module_product:archive:delete"),
            ("新增", "module_product:archive:create"),
            ("1688 采集", "module_product:capture:session"),
            ("1688 映射", "module_product:mapping:query"),
            ("店小秘登录", "module_product:dianxiaomi:shop_manage"),
            ("店小秘采集池", "module_product:dianxiaomi:claim"),
        ],
    ),
    (
        "产品库", "ProductLibrary", "library", "module_product/library/index", "ri:folder-3-line", 2,
        [
            ("查询", "module_product:library:query"),
            ("编辑", "module_product:library:update"),
            ("删除", "module_product:library:delete"),
            ("转入快麦", "module_product:library:transfer"),
        ],
    ),
]


async def find_or_create(session, *, name: str, route_path: str | None, parent_id: int | None, defaults: dict):
    """按名称和父菜单查找，店小秘登录按原权限标识保留既有授权。"""
    identity = MenuModel.name == name
    if defaults.get("permission") == "module_product:dianxiaomi:shop_manage":
        identity = MenuModel.permission == defaults["permission"]
    stmt = select(MenuModel).where(
        identity,
        MenuModel.is_deleted == false(),
        MenuModel.parent_id.is_(parent_id) if parent_id is None else MenuModel.parent_id == parent_id,
    )
    exists = (await session.execute(stmt)).scalars().first()
    if exists:
        exists.name = name
        for key, value in defaults.items():
            setattr(exists, key, value)
        await session.flush()
        return exists, False

    menu = MenuModel(name=name, route_path=route_path, parent_id=parent_id, **defaults)
    session.add(menu)
    await session.flush()
    return menu, True


async def grant_roles(session, role_codes: list[str], menu_ids: list[int]) -> None:
    """把菜单授权给指定角色（sys_role_menus 关联表）"""
    for code in dict.fromkeys(role_codes):
        role_id = (
            await session.execute(text("SELECT id FROM sys_role WHERE code = :code AND is_deleted = 0"), {"code": code})
        ).scalar()
        if not role_id:
            logger.warning(f"角色不存在，跳过授权: {code}")
            continue
        inserted = 0
        for menu_id in menu_ids:
            exists = (
                await session.execute(
                    text("SELECT 1 FROM sys_role_menus WHERE role_id = :rid AND menu_id = :mid"),
                    {"rid": role_id, "mid": menu_id},
                )
            ).scalar()
            if exists:
                continue
            await session.execute(
                text("INSERT INTO sys_role_menus (role_id, menu_id) VALUES (:rid, :mid)"),
                {"rid": role_id, "mid": menu_id},
            )
            inserted += 1
        logger.info(f"角色 {code} 新增菜单授权 {inserted} 条")


async def sync_menu_tree(session, role_codes: list[str]) -> dict:
    stats = {"created": 0, "skipped": 0}
    root, created = await find_or_create(
        session,
        name="商品中心",
        route_path="/product",
        parent_id=None,
        defaults={
            "type": 1,
            "icon": "ri:box-3-line",
            "order": 8,
            "route_name": "Product",
            "redirect": "/product/archive",
            "title": "商品中心",
            "always_show": True,
            "description": "商品档案与快麦 ERP 商品同步",
            "scope": "web",
        },
    )
    stats["created" if created else "skipped"] += 1
    menu_ids = [root.id]

    for page_name, route_name, path, component, icon, order, buttons in PAGES:
        page, created = await find_or_create(
            session,
            name=page_name,
            route_path=path,
            parent_id=root.id,
            defaults={
                "type": 2,
                "icon": icon,
                "order": order,
                "permission": buttons[0][1] if buttons else None,
                "route_name": route_name,
                "component_path": component,
                "title": page_name,
                "description": page_name,
                "always_show": False,
                "scope": "web",
            },
        )
        stats["created" if created else "skipped"] += 1
        menu_ids.append(page.id)

        for btn_order, (btn_label, btn_permission) in enumerate(buttons, start=1):
            btn, btn_created = await find_or_create(
                session,
                name=btn_label,
                route_path=None,
                parent_id=page.id,
                defaults={
                    "type": 3,
                    "order": btn_order,
                    "permission": btn_permission,
                    "title": btn_label,
                    "description": btn_label,
                    "scope": "web",
                },
            )
            stats["created" if btn_created else "skipped"] += 1
            menu_ids.append(btn.id)

    await grant_roles(session, [*DEFAULT_MANAGE_ROLE_CODES, *role_codes], menu_ids)
    return stats


async def main(role_codes: list[str]) -> int:
    async with async_db_session() as session:
        try:
            stats = await sync_menu_tree(session, role_codes)
            await session.commit()
            logger.info(f"✅ 商品中心菜单同步完成: 新建 {stats['created']} 个节点，跳过 {stats['skipped']} 个已存在节点")
        except Exception as e:
            await session.rollback()
            logger.error(f"❌ 商品中心菜单同步失败，已回滚: {e!s}")
            raise
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="同步商品中心菜单")
    parser.add_argument("--role", action="append", default=[], help="按角色编码追加授权，可重复传入")
    args = parser.parse_args()
    sys.exit(asyncio.run(main(args.role)))
