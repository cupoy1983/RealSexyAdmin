"""商品按独立路径的最深分类关联，原始路径留在商品快照。"""

import json
from collections import defaultdict

import sqlalchemy as sa
from alembic import op

revision = "epccatlinks01"
down_revision = "ficmobilelog01"
branch_labels = None
depends_on = None

TABLE = "epc_item_seller_cat"
OLD = "uk_epc_item_seller_cat_item_path"
NEW = "uk_epc_item_seller_cat_item_cid"


def _paths(db):
    rows = db.execute(sa.text("SELECT cid, parent_cid, name FROM epc_seller_cat WHERE is_deleted = 0"))
    nodes = {cid: (parent, name) for cid, parent, name in rows}
    paths = {}
    for cid in nodes:
        names = []
        current = cid
        seen = set()
        while current:
            if current in seen or current not in nodes:
                raise ValueError(f"分类树不完整或有循环，请先修复分类 {cid}")
            seen.add(current)
            current, name = nodes[current]
            names.append(name)
        paths[cid] = tuple(reversed(names))
    return paths


def upgrade():
    db = op.get_bind()
    paths = _paths(db)
    by_path = {path: cid for cid, path in paths.items()}
    if len(paths) != len(by_path):
        raise ValueError("分类路径不唯一，请核对分类树")
    links = defaultdict(dict)
    remove = []
    for pk, item, cid in db.execute(sa.text("SELECT id,item_id,seller_cat_cid FROM epc_item_seller_cat ORDER BY id")):
        if cid not in paths:
            raise ValueError(f"商品分类关联缺少分类 {cid}，请先核对")
        if cid in links[item]:
            remove.append(pk)
        else:
            links[item][cid] = pk

    # 旧同步只写选中根。只恢复快照能和本地完整路径精确对应的分类。
    additions = []
    for item, raw in db.execute(sa.text("SELECT id,seller_cats_snapshot FROM epc_item")):
        rows = json.loads(raw) if isinstance(raw, (str, bytes)) else raw
        existing = links[item]
        targets = {paths[cid] for cid in existing}
        for row in rows or []:
            value = row.get("fullName") if isinstance(row, dict) else None
            if isinstance(value, str):
                try:
                    value = json.loads(value)
                except ValueError:
                    value = [value]
            if isinstance(value, list):
                path = tuple(str(name).strip() for name in value)
                if path in by_path:
                    targets.add(path)
        parents = {path[:i] for path in targets for i in range(1, len(path))}
        keep = {by_path[path] for path in targets - parents}
        remove.extend(existing[cid] for cid in existing.keys() - keep)
        for cid in sorted(keep - existing.keys()):
            additions.append(dict(item=item, cid=cid, path=json.dumps(paths[cid], ensure_ascii=False)))

    if remove:
        db.execute(sa.text("DELETE FROM epc_item_seller_cat WHERE id IN :ids")
                   .bindparams(sa.bindparam("ids", expanding=True)), {"ids": remove})
    if additions:
        db.execute(sa.text("INSERT INTO epc_item_seller_cat "
                           "(item_id,seller_cat_cid,full_name_path,ordinal,is_leaf) VALUES (:item,:cid,:path,0,1)"),
                   additions)
    # MySQL 外键依赖以 item_id 为首列的索引，先建新键再移除旧键。
    with op.batch_alter_table(TABLE) as batch:
        batch.create_unique_constraint(NEW, ["item_id", "seller_cat_cid"])
        batch.drop_constraint(OLD, type_="unique")
        for column in ("full_name_path", "ordinal", "is_leaf"):
            batch.drop_column(column)


def downgrade():
    db = op.get_bind()
    paths = _paths(db)
    rows = []
    counts = defaultdict(int)
    for pk, item, cid in db.execute(sa.text("SELECT id,item_id,seller_cat_cid FROM epc_item_seller_cat ORDER BY id")):
        rows.append(dict(pk=pk, path=json.dumps(paths[cid], ensure_ascii=False), position=counts[item]))
        counts[item] += 1
    with op.batch_alter_table(TABLE) as batch:
        batch.add_column(sa.Column("full_name_path", sa.String(512)))
        batch.add_column(sa.Column("ordinal", sa.Integer()))
        batch.add_column(sa.Column("is_leaf", sa.Boolean()))
    if rows:
        db.execute(sa.text("UPDATE epc_item_seller_cat SET full_name_path=:path,ordinal=:position,is_leaf=1 WHERE id=:pk"),
                   rows)
    with op.batch_alter_table(TABLE) as batch:
        for key, kind in (("full_name_path", sa.String(512)), ("ordinal", sa.Integer()), ("is_leaf", sa.Boolean())):
            batch.alter_column(key, existing_type=kind, nullable=False)
        batch.create_unique_constraint(OLD, ["item_id", "full_name_path"])
        batch.drop_constraint(NEW, type_="unique")
