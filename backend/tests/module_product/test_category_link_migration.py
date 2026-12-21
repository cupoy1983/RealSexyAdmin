"""分类迁移只精简祖先，保留直接挂父级的商品和独立归属。"""

import json
import runpy
from pathlib import Path

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations


def test_category_link_migration_roundtrip():
    migration = runpy.run_path(str(
        Path(__file__).parents[2] / "app/alembic/versions/2026_12_21_product_category_links.py"
    ))
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn, Operations.context(MigrationContext.configure(conn)):
        sql = conn.exec_driver_sql
        sql("CREATE TABLE epc_seller_cat (cid INTEGER PRIMARY KEY, parent_cid INTEGER, name TEXT, is_deleted INTEGER)")
        sql("INSERT INTO epc_seller_cat VALUES (1,0,'甲',0),(2,1,'子',0),(3,0,'乙',0),(4,3,'子',0)")
        sql("CREATE TABLE epc_item (id INTEGER PRIMARY KEY, seller_cats_snapshot JSON)")
        rows = [{"fullName": json.dumps(path)} for path in (["甲"], ["甲", "子"], ["乙", "子"])]
        sql("INSERT INTO epc_item VALUES (1,?),(2,NULL)", (json.dumps(rows),))
        sql("""CREATE TABLE epc_item_seller_cat (
            id INTEGER PRIMARY KEY, item_id INTEGER NOT NULL, seller_cat_cid INTEGER NOT NULL,
            full_name_path VARCHAR(512) NOT NULL, ordinal INTEGER NOT NULL, is_leaf BOOLEAN NOT NULL,
            CONSTRAINT uk_epc_item_seller_cat_item_path UNIQUE (item_id,full_name_path))""")
        sql("""INSERT INTO epc_item_seller_cat VALUES
            (1,1,1,'["甲"]',0,1),(2,1,2,'["甲","子"]',1,1),(3,1,2,'["甲", "子"]',2,1),(4,2,1,'["甲"]',0,1)""")

        def verify():
            assert list(sql("SELECT * FROM epc_item_seller_cat").keys()) == ["id", "item_id", "seller_cat_cid"]
            assert set(sql("SELECT item_id,seller_cat_cid FROM epc_item_seller_cat")) == {(1, 2), (1, 4), (2, 1)}
            assert sql("SELECT id FROM epc_item_seller_cat WHERE seller_cat_cid=2").scalar_one() == 2
            keys = sa.inspect(conn).get_unique_constraints("epc_item_seller_cat")
            assert [k["column_names"] for k in keys] == [["item_id", "seller_cat_cid"]]

        migration["upgrade"]()
        verify()
        migration["downgrade"]()
        assert json.loads(sql("SELECT full_name_path FROM epc_item_seller_cat WHERE id=2").scalar_one()) == ["甲", "子"]
        migration["upgrade"]()
        verify()
