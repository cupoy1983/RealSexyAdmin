import importlib.util
from datetime import UTC, datetime
from pathlib import Path

from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import MetaData, Table, create_engine, inspect, select

from app.core.base_model import MappedBase


def test_migration_matches_models_and_downgrade_preserves_other_tables():
    path = Path(__file__).parents[2] / "app/alembic/versions/2026_11_21_1200_c15e1ec71001.py"
    spec = importlib.util.spec_from_file_location("selection_migration", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        # 先建立其他业务表，检验该迁移只新增选品自己的表。
        MappedBase.metadata.create_all(connection, tables=[
            table for table in MappedBase.metadata.sorted_tables if not table.name.startswith("selection_")
        ])
        baseline = set(inspect(connection).get_table_names())
        context = MigrationContext.configure(connection, opts={
            "target_metadata": MappedBase.metadata,
            "include_object": lambda obj, name, kind, reflected, compare_to: (
                name.startswith("selection_") if kind == "table" else True
            ),
        })
        migration.op = Operations(context)
        migration.upgrade()
        assert set(inspect(connection).get_table_names()) - baseline == {
            "selection_research_task", "selection_research_run",
        }
        legacy_table = Table("selection_research_task", MetaData(), autoload_with=connection)
        connection.execute(legacy_table.insert().values(id=1, uuid="fixture-legacy", direction="Legacy text", platform="amazon",
                           country="US", request={"keyword": "legacy"}, status="completed", owner_id=1,
                           is_deleted=False, created_time=datetime.now(UTC), updated_time=datetime.now(UTC)))
        category_path = path.with_name("2026_11_21_1400_c15e1ec71002.py")
        category_spec = importlib.util.spec_from_file_location("selection_category_migration", category_path)
        category_migration = importlib.util.module_from_spec(category_spec)
        category_spec.loader.exec_module(category_migration)
        category_migration.op = Operations(context)
        category_migration.upgrade()
        plan_spec = importlib.util.spec_from_file_location("selection_plan_migration", path.with_name("2026_11_24_1600_c15e1ec71003.py"))
        plan_migration = importlib.util.module_from_spec(plan_spec)
        plan_spec.loader.exec_module(plan_migration)
        plan_migration.op = Operations(context)
        runs = Table("selection_research_run", MetaData(), autoload_with=connection)
        for number, instant in enumerate(("2026-01-01T15:59:59+00:00", "2026-01-01T15:59:59+00:00", "2026-01-01T16:00:01+00:00"), 1):
            connection.execute(runs.insert().values(id=number, task_id=1, uuid=f"fixture-run-{number}",
                               status="completed", lease_hash="fixture", lease_until=datetime.now(UTC),
                               is_deleted=False, created_time=datetime.now(UTC), updated_time=datetime.now(UTC),
                               result={"request": {"keyword": "sample", "postal_code": "10001"}, "products": [{"asin": "A000000001", "observed_at": instant, "price": "12.30", "rank_raw": "#12 in Sample"}]}))
        plan_migration.upgrade()
        keyword_spec = importlib.util.spec_from_file_location("selection_keyword_migration", path.with_name("2026_11_24_1800_c15e1ec71004.py"))
        keyword_migration = importlib.util.module_from_spec(keyword_spec)
        keyword_spec.loader.exec_module(keyword_migration)
        keyword_migration.op = Operations(context)
        categories = Table("selection_category", MetaData(), autoload_with=connection)
        connection.execute(categories.insert().values(id=900, uuid="fixture-keyword-category", code="fixture_keyword",
                           name="Fixture leaf", sibling_key="fixture-keyword-category", sort_order=0, status=0,
                           source="manual", search_keyword="sample keyword", is_deleted=False,
                           created_time=datetime.now(UTC), updated_time=datetime.now(UTC)))
        keyword_migration.upgrade()
        categories = Table("selection_category", MetaData(), autoload_with=connection)
        assert connection.execute(select(categories.c.search_keywords)).scalar_one() == ["sample keyword"]
        daily = Table("selection_daily_product", MetaData(), autoload_with=connection)
        counts = connection.execute(select(daily.c.business_day, daily.c.observations).order_by(daily.c.business_day)).all()
        assert [(str(day), count) for day, count in counts] == [("2026-01-01", 2), ("2026-01-02", 1)]
        tracking_spec = importlib.util.spec_from_file_location("selection_tracking_migration", path.with_name("2026_11_27_1200_c15e1ec71005.py"))
        tracking_migration = importlib.util.module_from_spec(tracking_spec)
        tracking_spec.loader.exec_module(tracking_migration)
        tracking_migration.op = Operations(context)
        tracking_migration.upgrade()
        observations = Table("selection_product_observation", MetaData(), autoload_with=connection)
        indexed = connection.execute(select(observations).order_by(observations.c.run_id)).mappings().all()
        assert len(indexed) == 3 and indexed[0]["payload"]["rank_raw"] == "#12 in Sample"
        assert indexed[0]["postal_code"] == "10001"
        maintenance_spec = importlib.util.spec_from_file_location("selection_maintenance_migration", path.with_name("2026_12_02_0100_c15e1ec71006.py"))
        maintenance_migration = importlib.util.module_from_spec(maintenance_spec)
        maintenance_spec.loader.exec_module(maintenance_migration)
        maintenance_migration.op = Operations(context)
        maintenance_migration.upgrade()
        dispatch_spec = importlib.util.spec_from_file_location("selection_dispatch_migration", path.with_name("2026_12_13_selection_dispatch.py"))
        dispatch_migration = importlib.util.module_from_spec(dispatch_spec)
        dispatch_spec.loader.exec_module(dispatch_migration)
        dispatch_migration.op = Operations(context)
        dispatch_migration.upgrade()
        assert compare_metadata(context, MappedBase.metadata) == []
        dispatch_migration.downgrade()
        maintenance_migration.downgrade()
        current_table = Table("selection_research_task", MetaData(), autoload_with=connection)
        legacy = connection.execute(select(current_table)).mappings().one()
        assert legacy["direction"] == "Legacy text" and legacy["category_id"] is None
        assert legacy["origin"] == "manual"
        import pytest

        connection.execute(categories.update().values(search_keywords=["sample keyword", "another keyword"]))
        with pytest.raises(ValueError, match="多关键词"):
            keyword_migration.downgrade()
        connection.execute(categories.update().values(search_keywords=["sample keyword"]))
        tracking_migration.downgrade()
        keyword_migration.downgrade()
        plan_migration.downgrade()
        category_migration.downgrade()
        assert connection.execute(select(legacy_table.c.direction)).scalar_one() == "Legacy text"
        migration.downgrade()
        assert set(inspect(connection).get_table_names()) == baseline
    engine.dispose()
