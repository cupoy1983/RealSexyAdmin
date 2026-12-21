"""商品档案：接口入参与出参模型（ADR-0046、设计文档第三/五/六节）。"""

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr

from app.core.base_schema import BaseQueryParam, BaseSchema, UserByQueryParam, UserBySchema


class SellerCatNodeSchema(BaseModel):
    """商品分类树节点（含子节点，支持左树点击展开）"""

    model_config = ConfigDict(from_attributes=True)

    cid: int = Field(description="快麦分类cid")
    parent_cid: int = Field(description="父级cid(0为一级)")
    name: str = Field(description="分类名称")
    level: int = Field(description="层级(1为一级)")
    full_name_path: str = Field(description="物化路径(以/分隔)")
    root_cid: int = Field(description="所属一级根cid")
    is_inferred: bool = Field(description="是否由 fullName 补链的推断节点")
    code_prefix: str = Field(default="", description="商家编码前缀(仅末级类目配置)")
    is_leaf: bool = Field(default=True, description="是否末级类目(无子节点)")
    children: list["SellerCatNodeSchema"] = Field(default_factory=list, description="子类目")


class SellerCatRootSchema(BaseModel):
    """一级根类目（同步下拉用）"""

    model_config = ConfigDict(from_attributes=True)

    cid: int = Field(description="根分类cid(未分类为-1)")
    name: str = Field(description="根类目名称")
    child_count: int = Field(default=0, description="本域已落库子节点数")


class ManualSyncSchema(BaseModel):
    """手动同步入参：一次只选一个根（B1/B3）"""

    # 不设 gt=0：快麦「未分类」根的 cid = -1，是 7 个一级根之一。
    root_cid: int = Field(description="选中的一级根cid(未分类为-1)")


class SyncResultSchema(BaseModel):
    """手动同步结果（同时是 epc_sync_batch 的响应视图）"""

    batch_id: str = Field(description="批次UUID")
    root_cid: int = Field(description="本次根cid")
    root_name: str = Field(description="本次根名称")
    status: str = Field(description="running/success/failed")
    item_count: int = Field(description="落库商品数")
    cat_count: int = Field(description="落库分类节点数")
    message: str | None = Field(default=None, description="结果说明/失败原因")


class ItemSkuOutSchema(BaseSchema):
    """SKU 明细出参（读字段口径）"""

    model_config = ConfigDict(from_attributes=True)

    sys_sku_id: int | None = Field(default=None, description="快麦规格ID")
    sku_outer_id: str = Field(description="规格商家编码(读skuOuterId)")
    properties_name: str = Field(description="规格属性")
    sku_pic_path: str | None = Field(default=None, description="规格图URL")
    price_output: float | None = Field(default=None, description="规格销售价(读priceOutput)")
    purchase_price: float | None = Field(default=None, description="规格成本价")
    weight: float | None = Field(default=None, description="规格重量(Kg)")
    active_status: int = Field(description="快麦规格启用状态")
    ordinal: int = Field(description="规格序号")
    delivery_mode: Literal["unset", "self", "dropship"] = "unset"


class ItemOutSchema(BaseSchema, UserBySchema):
    """商品主档出参：从属副本 + 写回状态"""

    model_config = ConfigDict(from_attributes=True)

    sys_item_id: int = Field(description="快麦系统主商品ID")
    outer_id: str = Field(description="主商家编码")
    title: str = Field(description="商品名称")
    archive_origin: Literal["kuaimai", "manual", "dropship"] | None = None
    pic_path: str | None = Field(default=None, description="主图URL")
    extend_pics: list | None = Field(default=None, description="辅图URL列表(快麦读接口不回显,当前恒空;商品A30 不取)")
    price_output: float | None = Field(default=None, description="销售价(读)")
    purchase_price: float | None = Field(default=None, description="成本价")
    weight: float | None = Field(default=None, description="商品重量(Kg)")
    period_cast: int | None = Field(default=None, description="保质期(天)")
    active_status: int = Field(description="快麦启用状态")
    cat_id: int | None = Field(default=None, description="快麦类目id(辅助快照)")
    seller_cats_snapshot: list | None = Field(default=None, description="sellerCats原始快照")
    root_cid: int | None = Field(default=None, description="同步时选中的根cid")
    sync_batch_id: str | None = Field(default=None, description="同步批次号")
    km_created: int | None = Field(default=None, description="快麦创建时间戳")
    km_modified: int | None = Field(default=None, description="快麦修改时间戳")
    pub_state: str = Field(description="写回状态")
    last_writeback_at: str | None = Field(default=None, description="最近写回时间")
    status: int = Field(description="状态(0正常 1停用/软删)")
    skus: list[ItemSkuOutSchema] = Field(default_factory=list, description="SKU明细")
    cat_paths: list[str] = Field(default_factory=list, description="挂接的分类fullName路径")


class ItemQueryParam(BaseQueryParam, UserByQueryParam):
    """商品列表查询参数"""

    title: str | None = Field(None, description="商品名称", json_schema_extra={"q": "like"})
    outer_id: str | None = Field(None, description="主商家编码", json_schema_extra={"q": "like"})
    root_cid: int | None = Field(None, description="根cid", json_schema_extra={"q": "eq"})
    seller_cat_cid: int | None = Field(None, description="点击类目联动:按关联表过滤该类目下商品(含子类目路径)")
    pub_state: str | None = Field(None, description="写回状态", json_schema_extra={"q": "eq"})
    status: int | None = Field(None, description="状态", json_schema_extra={"q": "eq"})


class SkuPatchSchema(BaseModel):
    """编辑时单个 SKU 的可写字段（按本地 id 定位；未列出的字段沿用本地副本）"""

    id: int = Field(description="本地SKU表ID")
    properties_name: str | None = Field(default=None, min_length=1, max_length=256, description="规格名(写propertiesName)")
    price_output: float | None = Field(default=None, ge=0, description="规格销售价")
    purchase_price: float | None = Field(default=None, ge=0, description="规格成本价")
    weight: float | None = Field(default=None, ge=0, description="规格重量(Kg)")
    sku_pic_path: str | None = Field(default=None, max_length=512, description="规格图URL")
    active_status: int | None = Field(default=None, ge=0, le=1, description="规格启用状态")


class ItemUpdateSchema(BaseModel):
    """编辑商品：只提交本域白名单字段，未给出的字段沿用本地副本"""

    title: str | None = Field(default=None, min_length=1, max_length=128, description="商品名称")
    price_output: float | None = Field(default=None, ge=0, description="销售价")
    purchase_price: float | None = Field(default=None, ge=0, description="成本价")
    weight: float | None = Field(default=None, ge=0, description="商品重量(Kg)")
    period_cast: int | None = Field(default=None, ge=0, description="保质期(天)")
    pic_path: str | None = Field(default=None, description="主图URL")
    extend_pics: list[str] | None = Field(default=None, max_length=10, description="辅图URL列表(<=10)")
    skus: list[SkuPatchSchema] | None = Field(default=None, description="SKU改动（按id定位）")
    new_skus: list["ArchiveSkuAddition"] = Field(default_factory=list, max_length=1000)
    sku_sync_id: UUID | None = None


class ArchiveSkuAddition(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    properties_name: str = Field(min_length=1, max_length=256)
    purchase_price: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    weight: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    sku_pic_path: str | None = Field(default=None, max_length=512)


class DeliveryRowSchema(BaseModel):
    model_config = ConfigDict(extra="forbid")
    sku_code: str = Field(min_length=1, max_length=64)
    delivery_mode: Literal["unset", "self", "dropship"]


class DeliverySaveSchema(BaseModel):
    model_config = ConfigDict(extra="forbid")
    rows: list[DeliveryRowSchema] = Field(min_length=1, max_length=2000)


class SellerCatPrefixSchema(BaseModel):
    """设置末级类目的商家编码前缀（商品A16）"""

    cid: int = Field(description="末级类目cid")
    code_prefix: str = Field(max_length=32, description="商家编码前缀(留空表示清空)")


class SkuCreateSchema(BaseModel):
    """新增商品的一条规格：规格名手工填，成本价/重量/规格图可选（商品A12／A18／A23／A27）"""

    properties_name: str = Field(min_length=1, max_length=256, description="规格名(写propertiesName)")
    source_sku_id: str = Field(default="", max_length=128)
    source_spec_name: str = Field(default="", max_length=256)
    purchase_price: float | None = Field(default=None, ge=0, description="规格成本价")
    weight: float | None = Field(default=None, ge=0, description="规格重量(Kg,写回weight)")
    sku_pic_path: str | None = Field(default=None, max_length=512, description="规格图URL(写picPath)")


class ItemCreateSchema(BaseModel):
    """新增商品并写回快麦。产品库编码由转档服务注入，外部报文不能指定。"""

    _library_codes: tuple[str, list[str]] | None = PrivateAttr(default=None)
    _dropship_transfer: bool = PrivateAttr(default=False)
    _inactive_sku_codes: set[str] = PrivateAttr(default_factory=set)
    seller_cat_cid: int = Field(description="新建时选中的末级类目cid")
    source_url: str | None = Field(default=None, max_length=1024)
    source_title: str | None = Field(default=None, max_length=1000, description="1688 原始商品标题")
    auto_mapping: bool = True
    title: str = Field(min_length=1, max_length=128, description="商品名称")
    purchase_price: float | None = Field(default=None, ge=0, description="成本价(可选)")
    weight: float | None = Field(default=None, ge=0, description="商品重量(Kg,可选)")
    period_cast: int | None = Field(default=None, ge=0, description="保质期(天,可选,写回periodCast)")
    pic_path: str | None = Field(default=None, max_length=512, description="主图URL(写picPath)")
    skus: list[SkuCreateSchema] = Field(min_length=1, max_length=100, description="规格列表(至少一条)")
