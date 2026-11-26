"""Unit tests for the schema diff engine."""

from __future__ import annotations

from src.diff_engine.comparator import compare_schemas
from src.parser.ddl_parser import parse_ddl


def test_identical_schemas_produce_no_changes() -> None:
    sql = """
    CREATE TABLE items (
      id INT PRIMARY KEY,
      name VARCHAR(100) NOT NULL,
      INDEX idx_items_name (name)
    );
    """
    diff = compare_schemas(parse_ddl(sql, "v1"), parse_ddl(sql, "v2"))
    assert diff.has_changes is False
    assert diff.added_tables == []
    assert diff.dropped_tables == []
    assert diff.table_diffs == []


def test_detect_table_column_type_and_index_changes() -> None:
    v1_sql = """
    CREATE TABLE users (
      id BIGINT PRIMARY KEY,
      username VARCHAR(255) NOT NULL,
      bio VARCHAR(500) NULL,
      old_col INT NULL,
      INDEX idx_username (username),
      INDEX idx_bio (bio)
    );

    CREATE TABLE temp_cache (
      k VARCHAR(64) PRIMARY KEY
    );
    """
    v2_sql = """
    CREATE TABLE users (
      id BIGINT PRIMARY KEY,
      username VARCHAR(50) NOT NULL,
      bio VARCHAR(500) NULL,
      phone VARCHAR(32) NULL,
      INDEX idx_username (username),
      INDEX idx_phone (phone)
    );

    CREATE TABLE memberships (
      id BIGINT PRIMARY KEY,
      user_id BIGINT NOT NULL
    );
    """

    diff = compare_schemas(parse_ddl(v1_sql, "v1"), parse_ddl(v2_sql, "v2"))
    assert diff.has_changes is True
    assert [t.name for t in diff.added_tables] == ["memberships"]
    assert [t.name for t in diff.dropped_tables] == ["temp_cache"]

    assert len(diff.table_diffs) == 1
    td = diff.table_diffs[0]
    assert td.table_name == "users"
    assert [c.name for c in td.added_columns] == ["phone"]
    assert [c.name for c in td.dropped_columns] == ["old_col"]

    assert len(td.modified_columns) == 1
    mod = td.modified_columns[0]
    assert mod.column_name == "username"
    assert mod.type_changed is True
    assert mod.baseline.data_type == "VARCHAR(255)"
    assert mod.target.data_type == "VARCHAR(50)"

    assert [i.name for i in td.added_indexes] == ["idx_phone"]
    assert [i.name for i in td.dropped_indexes] == ["idx_bio"]


def test_detect_modified_index_and_foreign_key_changes() -> None:
    v1_sql = """
    CREATE TABLE orders (
      id BIGINT PRIMARY KEY,
      user_id BIGINT NOT NULL,
      tenant_id BIGINT NOT NULL,
      INDEX idx_lookup (user_id)
    );
    """
    v2_sql = """
    CREATE TABLE orders (
      id BIGINT PRIMARY KEY,
      user_id BIGINT NOT NULL,
      tenant_id BIGINT NOT NULL,
      INDEX idx_lookup (user_id, tenant_id),
      CONSTRAINT fk_orders_user FOREIGN KEY (user_id) REFERENCES users (id)
    );
    """

    diff = compare_schemas(parse_ddl(v1_sql), parse_ddl(v2_sql))
    td = diff.table_diffs[0]
    assert len(td.modified_indexes) == 1
    assert td.modified_indexes[0].index_name == "idx_lookup"
    assert td.modified_indexes[0].baseline.columns == ("user_id",)
    assert td.modified_indexes[0].target.columns == ("user_id", "tenant_id")
    assert len(td.added_foreign_keys) == 1
    assert td.added_foreign_keys[0].name == "fk_orders_user"
