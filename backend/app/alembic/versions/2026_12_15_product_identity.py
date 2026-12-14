"""产品库规格、不可重复分配的编码归属和改码状态。"""

import re
from decimal import Decimal, InvalidOperation

import sqlalchemy as sa
from alembic import op

revision = "epcidentity01"
down_revision = "selbatchrest01"
branch_labels = None
depends_on = None

PRODUCT = "epc_captured_product"
SKU = "epc_captured_product_sku"
OWNER = "epc_product_code_owner"


def capture_image(value):
    if not isinstance(value, str):
        return None
    value = value.strip()
    if value.startswith("//"):
        value = f"https:{value}"
    return value if value.startswith(("https://", "http://")) else None


def capture_spec_image(sku, spec):
    parts = [part.strip() for part in re.split("[>;]", spec.replace("&gt;", ">"))]
    properties = sku.get("properties") or []
    if len(parts) != len(properties):
        return None
    images = {
        image
        for part, prop in zip(parts, properties, strict=True)
        for value in prop.get("values") or []
        if any(str(value[key]).strip() == part for key in ("name", "label", "vid") if value.get(key) is not None)
        if (image := capture_image(value.get("imageUrl")))
    }
    return next(iter(images)) if len(images) == 1 else None


def source_key(value):
    value = str(value or "").strip()
    return value if value and value != "0" else None


def decimal_value(value):
    try:
        number = Decimal(str(value))
        return number if number.is_finite() and number >= 0 else None
    except InvalidOperation:
        return None


def weight(record):
    if "library_weight" in record:
        return decimal_value(record["library_weight"])
    value = decimal_value(record.get("weight_raw"))
    unit = str(record.get("weight_unit") or "kg").lower().strip()
    if value and unit in {"kg", "g"}:
        return value / (1000 if unit == "g" else 1)
    return None


def sku_values(sku, row, index):
    name = row.get("spec_key") or "默认"
    return dict(
        sku_code=row["sku_code"],
        source_sku_id=source_key(row.get("source_sku_id")),
        source_spec_id=source_key(row.get("source_spec_id") or row.get("specId")),
        source_spec_name=name,
        sku_name=(row.get("library_name") or name)[:256],
        image_url=capture_spec_image(sku, name) or row.get("image"),
        weight_kg=weight(row),
        original_price=decimal_value(row.get("price")),
        sort_order=index,
        is_active=row.get("is_active", True),
    )


def _prepare(conn):
    # 在 MySQL 隐式提交 DDL 之前确认旧码、规格及来源标识没有歧义。
    tables = set(sa.inspect(conn).get_table_names())

    def records(name, *cols):
        if name not in tables:
            return []
        # MariaDB 将 JSON 反射为 LONGTEXT。显式声明读取类型，避免把字符串当成字典。
        json_cols = {"snapshot", "payload", "sku_links"}
        table = sa.table(name, *(sa.column(c, sa.JSON() if c in json_cols else None) for c in cols))
        return conn.execute(sa.select(table)).mappings().all()

    cats = {r.id: r for r in records("selection_category", "id", "parent_id", "name", "code", "is_deleted") if not r.is_deleted}
    leaves = {r.code: r for r in cats.values()}
    specs = {}
    for r in records("epc_1688_mapping", "product_id", "payload"):
        sid, spec = source_key(r.payload.get("skuId")), source_key(r.payload.get("specId"))
        if sid and spec:
            specs.setdefault((r.product_id, sid), set()).add(spec)
    sources = {}
    for r in records("epc_1688_source", "product_id", "outer_id", "sku_links"):
        sources.setdefault(r.product_id, []).append(r)
    reserved, prepared = {}, []

    def reserve(code, owner):
        if not code or reserved.setdefault(code.casefold(), owner) != owner:
            raise RuntimeError(f"产品库历史编码冲突，检查商品主键 {owner[0]}")

    for p in records(PRODUCT, "id", "source_id", "category_code", "code", "snapshot"):
        path, visited = [], set()
        cat = leaves.get(p.category_code)
        while cat and cat.id not in visited:
            visited.add(cat.id)
            path.insert(0, dict(id=cat.id, name=cat.name, code=cat.code))
            if cat.parent_id is None:
                break
            cat = cats.get(cat.parent_id)
        if not cat or cat.parent_id is not None:
            path = []
        aliases = {p.code}
        linked = sources.get(p.source_id, [])
        aliases.update(r.outer_id for r in linked)
        for code in aliases:
            reserve(code, (p.id, None))
        sku = p.snapshot.get("sku") or {}
        rows, used_sid, used_spec = [], set(), set()
        for i, raw in enumerate(sku.get("variants") or [], 1):
            data = sku_values(sku, raw, i)
            sid = data["source_sku_id"]
            options = specs.get((p.source_id, sid), set())
            if len(options) == 1 and not data["source_spec_id"]:
                data["source_spec_id"] = next(iter(options))
            spec = data["source_spec_id"]
            if (sid and sid in used_sid) or (spec and spec in used_spec):
                raise RuntimeError(f"来源规格重复，检查商品主键 {p.id}")
            used_sid.add(sid)
            used_spec.add(spec)
            codes = {data["sku_code"]}
            for r in linked:
                for link in r.sku_links or []:
                    if sid and source_key(link.get("source_sku_id")) == sid and link.get("sku_outer_id"):
                        codes.add(link["sku_outer_id"])
            for code in codes:
                reserve(code, (p.id, i))
            rows.append((data, codes))
        prepared.append((p.id, path, aliases, rows, "pending" if linked else "not_linked"))
    return prepared


def upgrade():
    conn = op.get_bind()
    prepared = _prepare(conn)
    op.add_column(PRODUCT, sa.Column("category_path", sa.JSON()))
    op.add_column(PRODUCT, sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("1")))
    op.add_column(PRODUCT, sa.Column("code_sync_status", sa.String(16), nullable=False, server_default="not_linked"))
    op.add_column(PRODUCT, sa.Column("code_sync_error", sa.String(256)))
    pk = sa.BigInteger().with_variant(sa.Integer(), "sqlite")
    sku = op.create_table(
        SKU,
        sa.Column("id", pk, primary_key=True),
        sa.Column("product_id", sa.Integer(), sa.ForeignKey(PRODUCT + ".id"), nullable=False),
        sa.Column("sku_code", sa.String(100), nullable=False, unique=True),
        sa.Column("source_sku_id", sa.String(64)),
        sa.Column("source_spec_id", sa.String(128)),
        sa.Column("source_spec_name", sa.String(1000), nullable=False),
        sa.Column("sku_name", sa.String(256), nullable=False),
        sa.Column("image_url", sa.Text()),
        sa.Column("weight_kg", sa.Numeric(12, 4)),
        sa.Column("original_price", sa.Numeric(18, 4)),
        sa.Column("sort_order", sa.Integer(), nullable=False),
        sa.Column("created_time", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_time", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("1")),
        sa.UniqueConstraint("product_id", "source_sku_id", name="uk_pool_source_sku"),
        sa.UniqueConstraint("product_id", "source_spec_id", name="uk_pool_source_spec"),
    )
    owners = op.create_table(
        OWNER,
        sa.Column("code", sa.String(100), primary_key=True),
        sa.Column("product_id", sa.Integer(), sa.ForeignKey(PRODUCT + ".id"), nullable=False),
        sa.Column("sku_id", pk, sa.ForeignKey(SKU + ".id")),
    )
    for table, col in [(SKU, "product_id"), (OWNER, "product_id"), (OWNER, "sku_id")]:
        op.create_index(f"ix_{table}_{col}", table, [col])
    product = sa.table(PRODUCT, sa.column("id"), sa.column("category_path", sa.JSON), sa.column("code_sync_status"))
    for pid, path, aliases, rows, status in prepared:
        conn.execute(product.update().where(product.c.id == pid).values(category_path=path, code_sync_status=status))
        for code in aliases:
            conn.execute(owners.insert().values(product_id=pid, code=code))
        for data, codes in rows:
            key = conn.execute(sku.insert().values(product_id=pid, **data)).inserted_primary_key[0]
            for code in codes:
                conn.execute(owners.insert().values(product_id=pid, sku_id=key, code=code))


def downgrade():
    op.drop_table(OWNER)
    op.drop_table(SKU)
    for col in ("code_sync_error", "code_sync_status", "is_active", "category_path"):
        op.drop_column(PRODUCT, col)
