"""Unit tests for the migration risk analyzer."""

from __future__ import annotations

from src.diff_engine.comparator import compare_schemas
from src.models import Column
from src.parser.ddl_parser import parse_ddl
from src.risk_rules.analyzer import (
    RiskSeverity,
    analyze_schema_risks,
    is_narrowing_type_change,
)


def test_critical_dropped_table_and_dropped_column() -> None:
    v1_sql = """
    CREATE TABLE users (
      id BIGINT PRIMARY KEY,
      legacy_col VARCHAR(64) NULL
    );
    CREATE TABLE old_logs (
      id BIGINT PRIMARY KEY
    );
    """
    v2_sql = """
    CREATE TABLE users (
      id BIGINT PRIMARY KEY
    );
    """

    diff = compare_schemas(parse_ddl(v1_sql), parse_ddl(v2_sql))
    report = analyze_schema_risks(diff)

    critical_rules = {
        (f.rule_id, f.table_name, f.object_name)
        for f in report.findings
        if f.severity == RiskSeverity.CRITICAL
    }
    assert ("DROPPED_TABLE", "old_logs", None) in critical_rules
    assert ("DROPPED_COLUMN", "users", "legacy_col") in critical_rules
    assert report.has_critical is True
    assert report.max_severity == RiskSeverity.CRITICAL


def test_warning_narrowing_column_types_and_unindexed_fk() -> None:
    v1_sql = """
    CREATE TABLE accounts (
      id BIGINT PRIMARY KEY,
      display_name VARCHAR(255) NOT NULL,
      balance DECIMAL(14, 4) NOT NULL,
      points BIGINT NOT NULL,
      tier ENUM('free', 'pro', 'enterprise') NOT NULL,
      user_id BIGINT NOT NULL,
      INDEX idx_accounts_user (user_id),
      CONSTRAINT fk_accounts_user FOREIGN KEY (user_id) REFERENCES users (id)
    );
    """
    v2_sql = """
    CREATE TABLE accounts (
      id BIGINT PRIMARY KEY,
      display_name VARCHAR(50) NOT NULL,
      balance DECIMAL(10, 2) NOT NULL,
      points INT NOT NULL,
      tier ENUM('free', 'pro') NOT NULL,
      user_id BIGINT NOT NULL,
      CONSTRAINT fk_accounts_user FOREIGN KEY (user_id) REFERENCES users (id)
    );
    """

    target_schema = parse_ddl(v2_sql)
    diff = compare_schemas(parse_ddl(v1_sql), target_schema)
    report = analyze_schema_risks(diff, target_schema=target_schema)

    warnings = [f for f in report.findings if f.severity == RiskSeverity.WARNING]
    narrowed_cols = {
        f.object_name for f in warnings if f.rule_id == "NARROWING_COLUMN_TYPE"
    }
    assert narrowed_cols == {"display_name", "balance", "points", "tier"}

    unindexed_fks = [f for f in warnings if f.rule_id == "UNINDEXED_FOREIGN_KEY"]
    assert len(unindexed_fks) == 1
    assert unindexed_fks[0].table_name == "accounts"
    assert unindexed_fks[0].object_name == "fk_accounts_user"


def test_info_additive_and_widening_changes_only() -> None:
    v1_sql = """
    CREATE TABLE users (
      id INT PRIMARY KEY,
      name VARCHAR(50) NOT NULL
    );
    """
    v2_sql = """
    CREATE TABLE users (
      id BIGINT PRIMARY KEY,
      name VARCHAR(255) NOT NULL,
      nickname VARCHAR(64) NULL,
      INDEX idx_users_nickname (nickname)
    );

    CREATE TABLE user_profiles (
      user_id BIGINT PRIMARY KEY,
      bio TEXT NULL,
      CONSTRAINT fk_profiles_user FOREIGN KEY (user_id) REFERENCES users (id)
    );
    """

    target_schema = parse_ddl(v2_sql)
    diff = compare_schemas(parse_ddl(v1_sql), target_schema)
    report = analyze_schema_risks(diff, target_schema=target_schema)

    assert report.has_critical is False
    assert report.has_warnings is False
    assert report.max_severity == RiskSeverity.INFO

    info_rules = {f.rule_id for f in report.findings}
    assert "ADDED_TABLE" in info_rules
    assert "ADDED_COLUMN" in info_rules
    assert "ADDED_INDEX" in info_rules
    assert "WIDENING_COLUMN_TYPE" in info_rules


def test_is_narrowing_type_change_edge_cases() -> None:
    assert is_narrowing_type_change(
        Column(name="c", data_type="VARCHAR(255)", base_type="VARCHAR", length=255),
        Column(name="c", data_type="VARCHAR(50)", base_type="VARCHAR", length=50),
    )[0] is True

    assert is_narrowing_type_change(
        Column(name="c", data_type="VARCHAR(50)", base_type="VARCHAR", length=50),
        Column(name="c", data_type="VARCHAR(255)", base_type="VARCHAR", length=255),
    )[0] is False

    assert is_narrowing_type_change(
        Column(name="c", data_type="INT", base_type="INT", unsigned=False),
        Column(name="c", data_type="INT UNSIGNED", base_type="INT", unsigned=True),
    )[0] is True

    assert is_narrowing_type_change(
        Column(name="c", data_type="TEXT", base_type="TEXT"),
        Column(name="c", data_type="VARCHAR(100)", base_type="VARCHAR", length=100),
    )[0] is True
