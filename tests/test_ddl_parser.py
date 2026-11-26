"""Unit tests for the MySQL DDL parser."""

from __future__ import annotations

from pathlib import Path

import pytest

from src.parser.ddl_parser import DDLParseError, DDLParser, parse_ddl, parse_ddl_file


def test_parse_columns_constraints_and_indexes() -> None:
    sql = """
    -- Leading comment
    # Hash comment
    /* Multi-line
       block comment */
    CREATE TABLE IF NOT EXISTS `app_db`.`orders` (
      `id` BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
      `user_id` BIGINT UNSIGNED NOT NULL,
      `code` VARCHAR(32) NOT NULL UNIQUE COMMENT 'Unique code, with comma',
      `amount` DECIMAL(12, 2) NOT NULL DEFAULT 0.00,
      `status` ENUM('new', 'paid', 'void') DEFAULT 'new',
      `is_active` BOOLEAN NOT NULL DEFAULT 1,
      PRIMARY KEY (`id`),
      INDEX `idx_orders_user_created` (`user_id`, `code`(10) DESC),
      CONSTRAINT `fk_orders_user` FOREIGN KEY (`user_id`)
        REFERENCES `users` (`id`) ON DELETE RESTRICT ON UPDATE CASCADE
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

    CREATE INDEX `idx_orders_status` ON `orders` (`status`);
    """

    schema = parse_ddl(sql, schema_name="test")
    assert "orders" in schema.tables
    orders = schema.tables["orders"]

    assert orders.engine == "InnoDB"
    assert orders.charset == "utf8mb4"
    assert orders.primary_key == ("id",)

    id_col = orders.columns["id"]
    assert id_col.base_type == "BIGINT"
    assert id_col.unsigned is True
    assert id_col.nullable is False
    assert id_col.auto_increment is True
    assert id_col.is_primary_key is True

    code_col = orders.columns["code"]
    assert code_col.base_type == "VARCHAR"
    assert code_col.length == 32
    assert code_col.is_unique is True
    assert code_col.comment == "Unique code, with comma"
    assert "uq_code" in orders.indexes
    assert orders.indexes["uq_code"].unique is True

    amount_col = orders.columns["amount"]
    assert amount_col.base_type == "DECIMAL"
    assert amount_col.precision == 12
    assert amount_col.scale == 2
    assert amount_col.default == "0.00"

    status_col = orders.columns["status"]
    assert status_col.base_type == "ENUM"
    assert status_col.enum_values == ("new", "paid", "void")
    assert status_col.nullable is True

    active_col = orders.columns["is_active"]
    assert active_col.base_type == "TINYINT"
    assert active_col.length == 1

    assert "idx_orders_user_created" in orders.indexes
    assert orders.indexes["idx_orders_user_created"].columns == ("user_id", "code")
    assert "idx_orders_status" in orders.indexes
    assert orders.indexes["idx_orders_status"].columns == ("status",)

    assert len(orders.foreign_keys) == 1
    fk = orders.foreign_keys[0]
    assert fk.name == "fk_orders_user"
    assert fk.columns == ("user_id",)
    assert fk.referenced_table == "users"
    assert fk.referenced_columns == ("id",)
    assert fk.on_delete == "RESTRICT"
    assert fk.on_update == "CASCADE"


def test_parse_inline_primary_key_and_has_index_prefix() -> None:
    sql = """
    CREATE TABLE sessions (
      session_id CHAR(36) PRIMARY KEY,
      tenant_id BIGINT NOT NULL,
      user_id BIGINT NOT NULL,
      INDEX idx_tenant_user (tenant_id, user_id),
      CONSTRAINT fk_tenant FOREIGN KEY (tenant_id) REFERENCES tenants (id),
      CONSTRAINT fk_user FOREIGN KEY (user_id) REFERENCES users (id)
    );
    """
    schema = parse_ddl(sql)
    tbl = schema.tables["sessions"]
    assert tbl.primary_key == ("session_id",)
    assert tbl.columns["session_id"].is_primary_key is True
    assert tbl.columns["session_id"].nullable is False

    # Leftmost prefix (tenant_id) is indexed by (tenant_id, user_id),
    # whereas (user_id) alone is NOT a leftmost prefix.
    assert tbl.has_index_for_columns(("session_id",)) is True
    assert tbl.has_index_for_columns(("tenant_id",)) is True
    assert tbl.has_index_for_columns(("user_id",)) is False


def test_parse_sample_files_and_schema_provider() -> None:
    v1_path = Path("samples/v1_schema.sql")
    schema = parse_ddl_file(v1_path)
    assert set(schema.tables.keys()) == {"users", "orders", "audit_logs", "legacy_sessions"}

    provider = DDLParser(v1_path, schema_name="v1")
    loaded = provider.load_schema()
    assert loaded.name == "v1"
    assert len(loaded.tables) == 4


def test_parse_invalid_ddl_raises() -> None:
    with pytest.raises(DDLParseError):
        parse_ddl("CREATE TABLE broken (id INT;")
