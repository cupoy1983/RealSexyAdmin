"""幂等安装订单中心菜单；仅给现有管理员角色授权，不创建账号或角色。"""
import argparse
import asyncio
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[4]))


async def install(db):
    from sqlalchemy import select

    from app.modules.system.menu.model import MenuModel
    from app.modules.system.role.model import RoleMenusModel, RoleModel

    async def ensure(name, path, permission, parent, **kwargs):
        query = select(MenuModel).where(MenuModel.route_path == path) if path else select(MenuModel).where(MenuModel.permission == permission, MenuModel.type == 3)
        row = await db.scalar(query)
        if row is not None:
            if row.is_deleted:
                raise RuntimeError("订单中心同名菜单已删除，请先明确恢复")
            return row
        row = MenuModel(name=name, title=name, route_path=path, permission=permission, parent_id=parent,
                        scope="web", **kwargs)
        db.add(row)
        await db.flush()
        return row

    root = await ensure("订单中心", "/order-center", None, None, type=1, route_name="OrderCenter", icon="ri:shopping-bag-line", redirect="/order-center/orders", order=9)
    page = await ensure("来源订单", "orders", "module_order:query", root.id, type=2, route_name="OrderSource", component_path="module_order/index", order=1)
    menu_ids = [root.id, page.id]
    for index, (label, permission) in enumerate([("查看", "module_order:query"), ("运行配置", "module_order:config"), ("同步订单", "module_order:sync")]):
        menu = await ensure(label, None, permission, page.id, type=3, order=index)
        menu_ids.append(menu.id)
    for role in (await db.scalars(select(RoleModel).where(RoleModel.code.in_(["SUPER_ADMIN", "ADMIN"]), RoleModel.is_deleted.is_(False)))).all():
        for menu_id in menu_ids:
            if await db.get(RoleMenusModel, (role.id, menu_id)) is None:
                db.add(RoleMenusModel(role_id=role.id, menu_id=menu_id))
    await db.flush()
    return {"menus": len(menu_ids)}


async def install_processing(db):
    """把订单处理入口加到现有电商目录，沿用订单查看权限。"""
    from sqlalchemy import select

    from app.modules.system.menu.model import MenuModel
    from app.modules.system.role.model import RoleMenusModel, RoleModel

    parent = await db.scalar(select(MenuModel).where(
        MenuModel.route_path == "/ecommerce", MenuModel.parent_id.is_(None),
    ))
    if parent is None:
        parent = MenuModel(
            name="电商中心", title="电商中心", type=1, order=50, scope="web",
            route_name="Ecommerce", route_path="/ecommerce", redirect="/ecommerce/order-processing",
            icon="ri:store-2-line",
        )
        db.add(parent)
        await db.flush()
    elif parent.type != 1 or parent.is_deleted:
        raise RuntimeError("电商目录路径已被占用或已删除")
    page = await db.scalar(select(MenuModel).where(
        MenuModel.parent_id == parent.id, MenuModel.route_path == "order-processing",
    ))
    if page is None:
        page = MenuModel(
            name="订单详情", title="订单详情", type=2, order=21, parent_id=parent.id,
            route_name="EcommerceOrderProcessing", route_path="order-processing",
            component_path="module_ecommerce/order_processing/index", icon="ri:file-list-3-line",
            permission="module_order:query", scope="web",
        )
        db.add(page)
        await db.flush()
    elif page.is_deleted or page.route_name != "EcommerceOrderProcessing":
        raise RuntimeError("订单详情菜单路径已被占用或已删除")
    else:
        page.name = page.title = "订单详情"
    mobile = await db.scalar(select(MenuModel).where(MenuModel.permission == "module_order:mobile"))
    if mobile is None:
        mobile = MenuModel(name="查看收件手机号", title="查看收件手机号", type=3, order=1,
                           parent_id=page.id, permission="module_order:mobile", scope="web")
        db.add(mobile)
        await db.flush()
    elif mobile.is_deleted or mobile.parent_id != page.id or mobile.type != 3:
        raise RuntimeError("手机号权限已删除或与当前菜单冲突")
    purchase = await db.scalar(select(MenuModel).where(
        MenuModel.parent_id == parent.id, MenuModel.route_path == "dropship-purchases",
    ))
    if purchase is None:
        purchase = MenuModel(
            name="采购管理", title="采购管理", type=2, order=22, parent_id=parent.id,
            route_name="EcommerceDropshipPurchases", route_path="dropship-purchases",
            component_path="module_ecommerce/order_processing/purchases", icon="ri:shopping-cart-line",
            permission="module_order:query", scope="web",
        )
        db.add(purchase)
        await db.flush()
    elif purchase.is_deleted or purchase.route_name != "EcommerceDropshipPurchases":
        raise RuntimeError("采购管理菜单路径已被占用或已删除")

    config_page = await db.scalar(select(MenuModel).where(
        MenuModel.parent_id == parent.id, MenuModel.route_path == "dropship-settings",
    ))
    if config_page is None:
        config_page = MenuModel(
            name="发货设置", title="发货设置", type=2, order=23, parent_id=parent.id,
            route_name="EcommerceDropshipSettings", route_path="dropship-settings",
            component_path="module_ecommerce/order_processing/settings", icon="ri:settings-3-line",
            permission="module_order:config", scope="web",
        )
        db.add(config_page)
        await db.flush()
    elif config_page.is_deleted or config_page.route_name != "EcommerceDropshipSettings":
        raise RuntimeError("发货设置菜单路径已被占用或已删除")
    elif config_page.title in ("代发设置", "订单设置"):
        config_page.title = "发货设置"
        if config_page.name in ("代发设置", "订单设置"):
            config_page.name = "发货设置"

    existing = select(RoleMenusModel.role_id).join(MenuModel, MenuModel.id == RoleMenusModel.menu_id).where(
        MenuModel.permission == "module_order:query", MenuModel.is_deleted.is_(False),
    )
    roles = (await db.scalars(select(RoleModel).where(
        RoleModel.is_deleted.is_(False),
        RoleModel.code.in_(["SUPER_ADMIN", "ADMIN"]) | RoleModel.id.in_(existing),
    ))).all()
    config_roles = set(await db.scalars(select(RoleMenusModel.role_id).join(
        MenuModel, MenuModel.id == RoleMenusModel.menu_id,
    ).where(MenuModel.permission == "module_order:config", MenuModel.is_deleted.is_(False))))
    for role in roles:
        menu_ids = [parent.id, page.id, purchase.id]
        if role.code in ("SUPER_ADMIN", "ADMIN"):
            menu_ids.append(mobile.id)
        if role.id in config_roles or role.code in ("SUPER_ADMIN", "ADMIN"):
            menu_ids.append(config_page.id)
        for menu_id in menu_ids:
            if await db.get(RoleMenusModel, (role.id, menu_id)) is None:
                db.add(RoleMenusModel(role_id=role.id, menu_id=menu_id))
    await db.flush()
    return {"roles": len(roles)}


async def main():
    parser = argparse.ArgumentParser(description="安装订单相关菜单")
    parser.add_argument("--processing", action="store_true", help="在电商目录下安装订单详情入口")
    args = parser.parse_args()
    if os.environ.get("ENVIRONMENT") not in {"dev", "prod"}:
        raise RuntimeError("请先明确设置 ENVIRONMENT=dev 或 prod")
    from app.core.base_model import MappedBase
    from app.core.database import async_db_session, async_engine
    from app.utils.import_util import ImportUtil

    ImportUtil.find_models(MappedBase)
    try:
        async with async_db_session() as db, db.begin():
            print(await install_processing(db) if args.processing else await install(db))
    finally:
        await async_engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
