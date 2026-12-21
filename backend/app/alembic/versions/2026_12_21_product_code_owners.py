"""Share code ownership between the product library and Kuaimai archives."""

from alembic import op
import sqlalchemy as sa


revision = "epccodeowner02"
down_revision = "epcchoices01"
branch_labels = depends_on = None

TABLE = "epc_product_code_owner"
PK = "pk_epc_product_code_owner"
CK = "ck_epc_product_code_owner_type"
NAMING = {"pk": "pk_%(table_name)s", "fk": "fk_%(table_name)s_%(column_0_name)s"}


def _kuaimai_rows(conn):
    rows = conn.execute(sa.text("""
        SELECT outer_id AS code, sys_item_id AS product_id, NULL AS sku_id
          FROM epc_item WHERE sys_item_id > 0 AND outer_id <> ''
        UNION ALL
        SELECT s.sku_outer_id, i.sys_item_id, s.sys_sku_id
          FROM epc_item_sku s JOIN epc_item i ON s.item_id = i.id
         WHERE i.sys_item_id > 0 AND s.sys_sku_id > 0 AND s.sku_outer_id <> ''
    """)).mappings()
    owners = {}
    for row in rows:
        key = row["code"].casefold()
        identity = (row["product_id"], row["sku_id"])
        previous = owners.setdefault(key, (row["code"], identity))
        if previous[1] != identity:
            raise RuntimeError("快麦档案存在重复编码归属，请核对后再迁移")
    return [dict(owner_type="kuaimai", code=code, product_id=identity[0], sku_id=identity[1])
            for code, identity in owners.values()]


def upgrade():
    conn = op.get_bind()
    seeds = _kuaimai_rows(conn)
    inspector = sa.inspect(conn)
    foreign_keys = inspector.get_foreign_keys(TABLE)
    if conn.dialect.name in ("mysql", "mariadb"):
        # Apply the schema change as one statement on MariaDB/MySQL.
        quote = conn.dialect.identifier_preparer.quote
        clauses = [f"DROP FOREIGN KEY {quote(fk['name'])}" for fk in foreign_keys]
        clauses += [
            "ADD COLUMN owner_type VARCHAR(16) NOT NULL DEFAULT 'library'",
            "MODIFY COLUMN product_id BIGINT NOT NULL",
            "DROP PRIMARY KEY",
            "ADD PRIMARY KEY (owner_type, code)",
            f"ADD CONSTRAINT {CK} CHECK (owner_type IN ('library','kuaimai'))",
        ]
        op.execute(f"ALTER TABLE {TABLE} " + ", ".join(clauses))
    else:
        with op.batch_alter_table(TABLE, recreate="always", naming_convention=NAMING) as batch:
            for fk in foreign_keys:
                name = fk["name"] or f"fk_{TABLE}_{fk['constrained_columns'][0]}"
                batch.drop_constraint(name, type_="foreignkey")
            batch.add_column(sa.Column("owner_type", sa.String(16), nullable=False, server_default="library"))
            batch.alter_column("product_id", existing_type=sa.Integer(), type_=sa.BigInteger(), nullable=False)
            batch.drop_constraint(inspector.get_pk_constraint(TABLE)["name"] or PK, type_="primary")
            batch.create_primary_key(PK, ["owner_type", "code"])
            batch.create_check_constraint(CK, "owner_type IN ('library','kuaimai')")
    if seeds:
        conn.execute(sa.text(f"""
            INSERT INTO {TABLE} (owner_type, code, product_id, sku_id)
            VALUES (:owner_type, :code, :product_id, :sku_id)
        """), seeds)


def downgrade():
    conn = op.get_bind()
    if conn.execute(sa.text(f"SELECT 1 FROM {TABLE} WHERE owner_type = 'kuaimai' LIMIT 1")).first():
        raise RuntimeError("降级会丢失快麦编码历史，请先单独导出并确认处理")
    with op.batch_alter_table(TABLE, naming_convention=NAMING) as batch:
        batch.drop_constraint(CK, type_="check")
        batch.drop_constraint(sa.inspect(conn).get_pk_constraint(TABLE)["name"] or PK, type_="primary")
        batch.drop_column("owner_type")
        batch.alter_column("product_id", existing_type=sa.BigInteger(), type_=sa.Integer(), nullable=False)
        batch.create_primary_key(PK, ["code"])
        batch.create_foreign_key(f"fk_{TABLE}_product_id", "epc_captured_product", ["product_id"], ["id"])
        batch.create_foreign_key(f"fk_{TABLE}_sku_id", "epc_captured_product_sku", ["sku_id"], ["id"])
