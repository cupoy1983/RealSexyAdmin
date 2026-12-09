"""2026-11-21 AW 轮（成本子模块：间接成本明细录入 + 分期 + 分摊）的回滚式验证。

编号前缀 AW，与既往 live 脚本 Z/AA/X/W/M/N/P/Q/V/ST/OD/BL/AB/AC/AD/AE/AF/AG/AH/AI/AJ/AK/AL/AN/AO/AP
不撞号（AR/AS 是 docs 里的审计轮前缀，不是 live 脚本）。

一个事务跑完，结束显式 rollback；最后另开一个 session 证明真档案一格没被动过（基线开头自取、结尾对拍，
不写死存量快照）。销售额 provider 注入「从真订单按现行公式现算的各店月销售额」（只读）：
    actual_revenue = Σ非刷单主订单 buyer_paid_amount − Σrefund_amount（设计文档 §5.4，仅排除核对成功的刷单），
    月份按订单批次号 order-{YYYY-MM} 圈定。本轮生产代码仍走 mock seam，这里只是把真值灌进同一个接口验分摊数学。

组：
AW14 金额闸：负/0 拒（schema gt=0）、3.001 拒带原值、3.110 与大额放行（service _validate_amount）。
AW12 分摊：拿真 9 月各店销售额，Σ份额=总额、逐字等于纯函数 apportion_by_revenue、余数归收入最大店；
     固定类落单行全额；分期 100÷3 → 33.33/33.33/33.34 跨 09/10/11 三月、各月 Σ=该期金额。
AW13 幂等：create 即触发重摊；同月连跑两次 allocate 业务四元组集合逐字相等。
AW3  归属闸：代发负责人不可选、分摊必选 tag、固定必选店、分摊不能指定店。
AW9  系统归集 tag（真 MySQL 引擎上）：自动加绑/解绑摘除/混绑拒/改类型级联摘；改名/停用/改类型/删全拒、保留名拒。
AW6  回滚后 menu/字典/tag/store/关联/成本明细/分摊 八张表行数与开头基线逐字相等。
"""

import asyncio
import sys
from decimal import Decimal
from pathlib import Path

# backend/ 相对本文件定位，换 clone、换机器都一样能 import 到 app
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from pydantic import ValidationError  # noqa: E402
from sqlalchemy import select, text  # noqa: E402

from app.core.base_model import MappedBase  # noqa: E402
from app.core.base_schema import AuthSchema, CoreUserSchema  # noqa: E402
from app.core.database import async_db_session  # noqa: E402
from app.modules.system.dict.model import DictDataModel, DictTypeModel  # noqa: E402
from app.plugin.module_ecommerce.common.numbers import round_cent  # noqa: E402
from app.plugin.module_ecommerce.cost.allocation import apportion_by_revenue  # noqa: E402
from app.plugin.module_ecommerce.cost.model import (  # noqa: E402
    DICT_TYPE_APPORTION,
    DICT_TYPE_FIXED,
    CostAllocationModel,
    CostDetailModel,
)
from app.plugin.module_ecommerce.cost.schema import CostDetailCreateSchema  # noqa: E402
from app.plugin.module_ecommerce.cost.service import CostDetailService  # noqa: E402
from app.plugin.module_ecommerce.store.model import (  # noqa: E402
    BUSINESS_TYPE_DROPSHIP,
    BUSINESS_TYPE_SELF,
    StoreTagModel,
)
from app.plugin.module_ecommerce.store.schema import (  # noqa: E402
    StoreCreateSchema,
    StoreUpdateSchema,
    TagCreateSchema,
    TagUpdateSchema,
)
from app.plugin.module_ecommerce.store.service import StoreService, TagService, ensure_self_tag  # noqa: E402
from app.utils.import_util import ImportUtil  # noqa: E402

ImportUtil.find_models(MappedBase)

MONTH = "2026-09"
APPORTION_VALUES = [
    "warehouse_rent", "office_rent", "shared_salary", "project_salary",
    "utilities", "mold_fee", "system_service", "other",
]
FIXED_VALUES = ["promotion_fee", "platform_commission", "platform_annual_fee"]

TABLES = [
    "sys_menu", "sys_dict_type", "sys_dict_data", "ecommerce_tag",
    "ecommerce_store", "ecommerce_store_tag", "ecommerce_cost_detail", "ecommerce_cost_allocation",
]

RESULTS: list[tuple[str, str, str]] = []
BASE: dict[str, int] = {}


def ok(cid: str, detail: str = "") -> None:
    RESULTS.append(("PASS", cid, detail))


def bad(cid: str, detail: str) -> None:
    RESULTS.append(("FAIL", cid, detail))


def eq(cid: str, actual, expected) -> None:  # noqa: ANN001
    (ok if actual == expected else bad)(cid, f"期望 {expected!r}，实际 {actual!r}")


def truthy(cid: str, cond: bool, detail: str) -> None:
    (ok if cond else bad)(cid, detail)


async def svc_raises(cid: str, coro, *, contains: str) -> None:  # noqa: ANN001
    try:
        value = await coro
    except Exception as exc:  # noqa: BLE001
        msg = str(exc)
        (ok if contains in msg else bad)(
            cid, f"{type(exc).__name__}：{msg[:130]}" if contains in msg
            else f"报错里没有「{contains}」：{msg[:180]}")
    else:
        bad(cid, f"没有报错，返回了 {str(value)[:160]}")


async def table_counts(session) -> dict[str, int]:  # noqa: ANN001
    out: dict[str, int] = {}
    for t in TABLES:
        out[t] = (await session.execute(text(f"SELECT COUNT(*) FROM {t}"))).scalar()
    return out


async def ensure_cost_dict(db) -> None:  # noqa: ANN001
    """事务内 get-or-create 两个字典类型 + 12 项（11 启用 + 钉钉审批停用）。

    界面已录过就复用真行，没录就插测试行——无论哪种都随事务回滚，库里不留东西。
    """
    type_ids: dict[str, int] = {}
    for code, name in ((DICT_TYPE_APPORTION, "分摊类成本"), (DICT_TYPE_FIXED, "店铺固定成本")):
        obj = (await db.execute(select(DictTypeModel).where(DictTypeModel.dict_type == code))).scalars().first()
        if not obj:
            obj = DictTypeModel(dict_name=name, dict_type=code, status=0)
            db.add(obj)
            await db.flush()
        type_ids[code] = obj.id
    rows = [(v, DICT_TYPE_APPORTION, 0) for v in APPORTION_VALUES]
    rows += [(v, DICT_TYPE_FIXED, 0) for v in FIXED_VALUES]
    rows += [("dingtalk_approval", DICT_TYPE_APPORTION, 1)]
    for i, (value, dtype, status) in enumerate(rows):
        exist = (await db.execute(
            select(DictDataModel).where(DictDataModel.dict_type == dtype, DictDataModel.dict_value == value)
        )).scalars().first()
        if not exist:
            db.add(DictDataModel(
                dict_type=dtype, dict_type_id=type_ids[dtype], dict_value=value,
                dict_label=value, dict_sort=i, status=status,
            ))
    await db.flush()


def make_real_provider():
    """从真订单按现行公式（§5.4）现算各店月销售额，只读。利润轮对接真值时换的就是这一个函数。"""
    async def provider(db, month: str) -> dict[int, Decimal]:  # noqa: ANN001
        rows = (await db.execute(text(
            "SELECT store_id, SUM(buyer_paid_amount - refund_amount) "
            "FROM ecommerce_order "
            "WHERE import_batch_id = :b AND shua_status != 'matched' AND is_deleted = 0 "
            "GROUP BY store_id"
        ), {"b": f"order-{month}"})).all()
        return {sid: Decimal(str(rev)) for sid, rev in rows}
    return provider


async def alloc_map(db, detail_id: int) -> dict[int, Decimal]:  # noqa: ANN001
    rows = (await db.execute(
        select(CostAllocationModel).where(CostAllocationModel.cost_detail_id == detail_id)
    )).scalars().all()
    return {r.store_id: r.allocated_amount for r in rows}


async def month_quad(db, month: str) -> set[tuple]:  # noqa: ANN001
    rows = (await db.execute(
        select(CostAllocationModel).where(CostAllocationModel.cost_month == month)
    )).scalars().all()
    return {(r.cost_month, r.cost_detail_id, r.store_id, r.allocated_amount) for r in rows}


async def main() -> None:  # noqa: C901, PLR0912, PLR0915
    auth = AuthSchema(user=CoreUserSchema(id=1, username="admin", is_superuser=True), permissions=["*:*:*"])
    provider = make_real_provider()
    session = async_db_session()
    picked: list[int] = []
    sept_rev: dict[int, Decimal] = {}
    try:
        BASE.update(await table_counts(session))
        sept_rev = await provider(session, MONTH)
        # 取销售额为正的前 3 家真店做分摊组（正值保证份额干净；余数去向由精确对拍锁死）
        picked = sorted((sid for sid, r in sept_rev.items() if r > 0),
                        key=lambda sid: (-sept_rev[sid], sid))[:3]
        truthy("AW12-0 真 9 月至少 2 家店有正销售额（否则分摊余数去向无从验起）",
               len(picked) >= 2, f"正销售额店 {len(picked)} 家，批次 order-{MONTH}")

        await ensure_cost_dict(session)
        cost_svc = CostDetailService(auth, session, revenue_provider=provider)
        store_svc = StoreService(auth, session)
        tag_svc = TagService(auth, session)

        # 分摊组：建一个自营个人 tag，把 picked 真店绑进去（直写关联，setup 用，随事务回滚）
        group_tag = await tag_svc.create(TagCreateSchema(tag_name="AW探针分摊组", business_type=BUSINESS_TYPE_SELF))
        for sid in picked:
            session.add(StoreTagModel(store_id=sid, tag_id=group_tag.id))
        await session.flush()

        # ── AW14 金额闸 ──────────────────────────────────────────────────
        for cid, val in (("AW14-1 schema 拒 0", Decimal("0")), ("AW14-2 schema 拒负数", Decimal("-5"))):
            try:
                CostDetailCreateSchema(amount=val, cost_month=MONTH, cost_type="warehouse_rent", tag_id=group_tag.id)
                bad(cid, f"{val} 竟通过了 schema")
            except ValidationError:
                ok(cid, f"{val} 被 gt=0 拦下")
        await svc_raises("AW14-3 service 拒 3.001 且报错带原值",
                         cost_svc.create(CostDetailCreateSchema(
                             amount=Decimal("3.001"), cost_month=MONTH, cost_type="warehouse_rent", tag_id=group_tag.id)),
                         contains="3.001")
        cost_svc._validate_amount(Decimal("3.110"))
        ok("AW14-4 3.110 放行（尾零不算超 2 位）")
        cost_svc._validate_amount(Decimal("99999999.99"))
        ok("AW14-5 大额放行（不设上限）")

        # ── AW12 分摊：真 9 月销售额 ─────────────────────────────────────
        apportion = await cost_svc.create(CostDetailCreateSchema(
            amount=Decimal("100.00"), periods=1, cost_month=MONTH,
            cost_type="warehouse_rent", tag_id=group_tag.id))
        await session.flush()
        actual = await alloc_map(session, apportion.id)
        group_rev = {sid: sept_rev[sid] for sid in picked}
        expected = apportion_by_revenue(Decimal("100.00"), group_rev)
        eq("AW12-1 各店份额逐字等于纯函数按真销售额算出的结果", actual, expected)
        eq("AW12-2 Σ份额 = 总额 100.00", sum(actual.values(), Decimal("0.00")), Decimal("100.00"))
        eq("AW12-3 份额行数 = 组内店数", len(actual), len(picked))
        denom = sum(group_rev.values(), Decimal("0.00"))
        naive = {sid: round_cent(Decimal("100.00") * rev / denom) for sid, rev in group_rev.items()}
        remainder = Decimal("100.00") - sum(naive.values(), Decimal("0.00"))
        target = max(group_rev, key=lambda sid: (group_rev[sid], -sid))
        eq("AW12-4 余数归收入最大店（并列取小 id）", actual[target], naive[target] + remainder)

        # ── AW12 固定类落单行全额 ────────────────────────────────────────
        fixed = await cost_svc.create(CostDetailCreateSchema(
            amount=Decimal("88.88"), periods=1, cost_month=MONTH,
            cost_type="promotion_fee", store_id=picked[0]))
        await session.flush()
        fixed_alloc = await alloc_map(session, fixed.id)
        eq("AW12-5 固定类只落一条 allocation", len(fixed_alloc), 1)
        eq("AW12-6 固定类落在归属店", set(fixed_alloc), {picked[0]})
        eq("AW12-7 固定类金额 = 本期全额 88.88", fixed_alloc.get(picked[0]), Decimal("88.88"))

        # ── AW13 幂等：create 即触发 + 连跑两次相等 ──────────────────────
        quad0 = await month_quad(session, MONTH)
        truthy("AW13-1 create 当场就触发了重摊（不是空表）", len(quad0) > 0, f"分摊行 {len(quad0)} 条")
        await cost_svc.allocate(MONTH)
        quad1 = await month_quad(session, MONTH)
        eq("AW13-2 重摊一次业务四元组集合不变", quad1, quad0)
        await cost_svc.allocate(MONTH)
        quad2 = await month_quad(session, MONTH)
        eq("AW13-3 再重摊一次仍逐字相等（幂等）", quad2, quad1)

        # ── AW12 分期：100÷3 跨三月 ──────────────────────────────────────
        inst = await cost_svc.create(CostDetailCreateSchema(
            amount=Decimal("100.00"), periods=3, cost_month=MONTH,
            cost_type="office_rent", tag_id=group_tag.id))
        await session.flush()
        group_rows = (await session.execute(
            select(CostDetailModel).where(CostDetailModel.installment_group == inst.installment_group)
            .order_by(CostDetailModel.period_index.asc())
        )).scalars().all()
        eq("AW12-8 分期生成 3 条明细", len(group_rows), 3)
        eq("AW12-9 三期归属月 09/10/11", [r.cost_month for r in group_rows], ["2026-09", "2026-10", "2026-11"])
        eq("AW12-10 三期金额 33.33/33.33/33.34（余数归末期）",
           [r.amount for r in group_rows], [Decimal("33.33"), Decimal("33.33"), Decimal("33.34")])
        eq("AW12-11 Σ各期 = 总额", sum((r.amount for r in group_rows), Decimal("0.00")), Decimal("100.00"))
        for r in group_rows:
            m_sum = sum((await alloc_map(session, r.id)).values(), Decimal("0.00"))
            eq(f"AW12-12.{r.period_index} {r.cost_month} 月 Σ分摊 = 该期金额", m_sum, r.amount)

        # ── AW3 归属闸 ───────────────────────────────────────────────────
        drop_tag = await tag_svc.create(TagCreateSchema(tag_name="AW探针代发", business_type=BUSINESS_TYPE_DROPSHIP))
        await svc_raises("AW3-1 代发负责人不可选（分摊只归自营）",
                         cost_svc.create(CostDetailCreateSchema(
                             amount=Decimal("10"), cost_month=MONTH, cost_type="warehouse_rent", tag_id=drop_tag.id)),
                         contains="代发负责人不可选")
        await svc_raises("AW3-2 固定类必选一家店",
                         cost_svc.create(CostDetailCreateSchema(
                             amount=Decimal("10"), cost_month=MONTH, cost_type="promotion_fee")),
                         contains="必须指定一家店铺")
        await svc_raises("AW3-3 分摊类必选负责人",
                         cost_svc.create(CostDetailCreateSchema(
                             amount=Decimal("10"), cost_month=MONTH, cost_type="warehouse_rent")),
                         contains="必须指定负责人")
        await svc_raises("AW3-4 分摊类不能指定店铺",
                         cost_svc.create(CostDetailCreateSchema(
                             amount=Decimal("10"), cost_month=MONTH, cost_type="warehouse_rent",
                             tag_id=group_tag.id, store_id=picked[0])),
                         contains="不能指定店铺")

        # ── AW9 系统归集 tag：真 MySQL 上的级联与保护 ────────────────────
        sys_tag = await ensure_self_tag(auth, session)
        truthy("AW9-0 系统归集 tag 存在且判据是 is_system", sys_tag.is_system and sys_tag.tag_name == "自营",
               f"id={sys_tag.id} name={sys_tag.tag_name}")
        self_tag = await tag_svc.create(TagCreateSchema(tag_name="AW探针自营负责人", business_type=BUSINESS_TYPE_SELF))
        probe_store = await store_svc.create(StoreCreateSchema(
            kuaimai_shop_id="AWPROBE", store_name="AW探针店", platform="P", tag_ids=[self_tag.id]))
        ids_after_bind = {t.id for t in (await store_svc.detail(probe_store.id)).tags}
        truthy("AW9-1 绑自营个人负责人 → 自动加绑系统归集 tag", sys_tag.id in ids_after_bind,
               f"绑定后 tag ids = {sorted(ids_after_bind)}")
        await store_svc.update(probe_store.id, StoreUpdateSchema(tag_ids=[]))
        ids_after_unbind = {t.id for t in (await store_svc.detail(probe_store.id)).tags}
        truthy("AW9-2 解绑全部个人负责人 → 级联摘除系统归集 tag", sys_tag.id not in ids_after_unbind,
               f"解绑后 tag ids = {sorted(ids_after_unbind)}")
        await svc_raises("AW9-3 自营 + 代发个人负责人混绑拒",
                         store_svc.update(probe_store.id, StoreUpdateSchema(tag_ids=[self_tag.id, drop_tag.id])),
                         contains="不能同时绑定")
        await svc_raises("AW9-4 系统 tag 改名拒",
                         tag_svc.update(sys_tag.id, TagUpdateSchema(tag_name="AW改名")), contains="受保护")
        await svc_raises("AW9-5 系统 tag 停用拒",
                         tag_svc.update(sys_tag.id, TagUpdateSchema(status=1)), contains="受保护")
        await svc_raises("AW9-6 系统 tag 改类型拒",
                         tag_svc.update(sys_tag.id, TagUpdateSchema(business_type=BUSINESS_TYPE_DROPSHIP)),
                         contains="受保护")
        await svc_raises("AW9-7 系统 tag 删除拒", tag_svc.delete([sys_tag.id]), contains="不可删除")
        await svc_raises("AW9-8 「自营」保留名不许手工新建",
                         tag_svc.create(TagCreateSchema(tag_name="自营", business_type=BUSINESS_TYPE_SELF)),
                         contains="保留名")
        # 改类型级联：先绑回自营个人负责人（系统 tag 自动回来），再把该负责人改成代发 → 系统 tag 应被摘
        await store_svc.update(probe_store.id, StoreUpdateSchema(tag_ids=[self_tag.id]))
        await tag_svc.update(self_tag.id, TagUpdateSchema(business_type=BUSINESS_TYPE_DROPSHIP))
        ids_after_type = {t.id for t in (await store_svc.detail(probe_store.id)).tags}
        truthy("AW9-9 负责人自营→代发 → 其下店铺级联摘除系统归集 tag", sys_tag.id not in ids_after_type,
               f"改类型后 tag ids = {sorted(ids_after_type)}")

        await session.rollback()
    finally:
        await session.close()

    # 另开 session：八张表行数回到开头基线，证明探针数据一条没留下
    async with async_db_session() as check:
        post = await table_counts(check)
        probe_left = (await check.execute(text(
            "SELECT (SELECT COUNT(*) FROM ecommerce_store WHERE kuaimai_shop_id = 'AWPROBE'),"
            "       (SELECT COUNT(*) FROM ecommerce_tag WHERE tag_name LIKE 'AW探针%')"
        ))).one()
    for t in TABLES:
        eq(f"AW6 {t} 行数回滚到基线", post[t], BASE[t])
    eq("AW6 探针店铺回滚干净", probe_left[0], 0)
    eq("AW6 探针 tag 回滚干净", probe_left[1], 0)

    passed = sum(1 for r in RESULTS if r[0] == "PASS")
    for status, cid, detail in RESULTS:
        print(f"{status:4} {cid:58} {detail}")
    print(f"\n== AW 轮（成本子模块）：{passed}/{len(RESULTS)} 通过 ==")
    if passed != len(RESULTS):
        sys.exit(1)


try:
    asyncio.run(main())
except Exception:  # noqa: BLE001 — 崩了也要把已收集的结果打出来
    print("\n-- 脚本中途崩溃，以下是崩溃前收集到的结果 --")
    for status, cid, detail in RESULTS:
        print(f"{status:4} {cid:58} {detail}")
    raise
