"""Risk rule engine evaluating schema diffs and target constraints.

Severity Levels:
- ``CRITICAL``: Destructive changes causing data loss (dropped tables, dropped columns).
- ``WARNING``: Narrowing column data types, foreign keys lacking a supporting index,
  and tightening nullability on existing columns.
- ``INFO``: Additive, non-breaking schema evolutions (new tables, new columns, new indexes,
  widening column types).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from src.diff_engine.comparator import ColumnChange, SchemaDiff, TableDiff
from src.models import Column, ForeignKey, Schema, Table


class RiskSeverity(str, Enum):
    """Risk severity tiers ordered from highest to lowest."""

    CRITICAL = "CRITICAL"
    WARNING = "WARNING"
    INFO = "INFO"


_SEVERITY_ORDER: dict[RiskSeverity, int] = {
    RiskSeverity.CRITICAL: 0,
    RiskSeverity.WARNING: 1,
    RiskSeverity.INFO: 2,
}


@dataclass(frozen=True, slots=True)
class RiskFinding:
    """A single risk or informational observation produced by the analyzer."""

    severity: RiskSeverity
    rule_id: str
    table_name: str
    object_name: str | None
    message: str
    recommendation: str
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "severity": self.severity.value,
            "rule_id": self.rule_id,
            "table_name": self.table_name,
            "object_name": self.object_name,
            "message": self.message,
            "recommendation": self.recommendation,
            "details": self.details,
        }


@dataclass(slots=True)
class RiskReport:
    """Aggregated risk analysis report for a schema comparison."""

    findings: list[RiskFinding] = field(default_factory=list)

    def counts_by_severity(self) -> dict[str, int]:
        counts = {sev.value: 0 for sev in RiskSeverity}
        for finding in self.findings:
            counts[finding.severity.value] += 1
        return counts

    @property
    def max_severity(self) -> RiskSeverity | None:
        if not self.findings:
            return None
        return min((f.severity for f in self.findings), key=lambda s: _SEVERITY_ORDER[s])

    @property
    def has_critical(self) -> bool:
        return any(f.severity == RiskSeverity.CRITICAL for f in self.findings)

    @property
    def has_warnings(self) -> bool:
        return any(f.severity == RiskSeverity.WARNING for f in self.findings)

    def sorted_findings(self) -> list[RiskFinding]:
        return sorted(
            self.findings,
            key=lambda f: (
                _SEVERITY_ORDER[f.severity],
                f.table_name.lower(),
                (f.object_name or "").lower(),
                f.rule_id,
            ),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "counts": self.counts_by_severity(),
            "max_severity": self.max_severity.value if self.max_severity else None,
            "findings": [f.to_dict() for f in self.sorted_findings()],
        }


# Ordered type ranks for narrowing detection
_INT_RANK: dict[str, int] = {
    "TINYINT": 1,
    "SMALLINT": 2,
    "MEDIUMINT": 3,
    "INT": 4,
    "BIGINT": 5,
}

_FLOAT_RANK: dict[str, int] = {
    "FLOAT": 1,
    "DOUBLE": 2,
}

# Approximate max byte capacities for MySQL text/binary families
_TEXT_MAX_BYTES: dict[str, int] = {
    "TINYTEXT": 255,
    "TEXT": 65_535,
    "MEDIUMTEXT": 16_777_215,
    "LONGTEXT": 4_294_967_295,
}

_BLOB_MAX_BYTES: dict[str, int] = {
    "TINYBLOB": 255,
    "BLOB": 65_535,
    "MEDIUMBLOB": 16_777_215,
    "LONGBLOB": 4_294_967_295,
}

_TEMPORAL_RANK: dict[str, int] = {
    "YEAR": 1,
    "DATE": 2,
    "TIME": 2,
    "DATETIME": 3,
    "TIMESTAMP": 3,
}


def is_narrowing_type_change(baseline: Column, target: Column) -> tuple[bool, str | None]:
    """Determine whether changing ``baseline`` -> ``target`` narrows capacity or precision.

    Returns ``(is_narrowing, reason)``.
    """
    b_type = baseline.base_type.upper()
    t_type = target.base_type.upper()

    # 1. Integer family
    if b_type in _INT_RANK and t_type in _INT_RANK:
        b_rank = _INT_RANK[b_type]
        t_rank = _INT_RANK[t_type]
        if t_rank < b_rank:
            return True, f"Integer width narrowed from {baseline.data_type} to {target.data_type}."
        if b_rank == t_rank and baseline.unsigned != target.unsigned:
            if not baseline.unsigned and target.unsigned:
                return (
                    True,
                    f"Signedness changed from {baseline.data_type} to {target.data_type} "
                    "(negative values will fail or wrap).",
                )
            return (
                True,
                f"Signedness changed from {baseline.data_type} to {target.data_type} "
                "(upper unsigned values may overflow).",
            )
        return False, None

    # 2. Fixed/variable string family (CHAR, VARCHAR, TINYTEXT..LONGTEXT)
    if b_type in {"CHAR", "VARCHAR"} and t_type in {"CHAR", "VARCHAR"}:
        if baseline.length is not None and target.length is not None:
            if target.length < baseline.length:
                return (
                    True,
                    f"String max length reduced from {baseline.length} to {target.length} characters.",
                )
        return False, None

    if b_type in _TEXT_MAX_BYTES and t_type in _TEXT_MAX_BYTES:
        if _TEXT_MAX_BYTES[t_type] < _TEXT_MAX_BYTES[b_type]:
            return True, f"Text storage capacity reduced from {b_type} to {t_type}."
        return False, None

    if b_type in _TEXT_MAX_BYTES and t_type in {"CHAR", "VARCHAR"}:
        t_len = target.length or 0
        if t_len < _TEXT_MAX_BYTES[b_type]:
            return (
                True,
                f"Text column {baseline.data_type} narrowed to bounded {target.data_type}.",
            )
        return False, None

    # 3. Binary / BLOB family
    if b_type in {"BINARY", "VARBINARY"} and t_type in {"BINARY", "VARBINARY"}:
        if baseline.length is not None and target.length is not None:
            if target.length < baseline.length:
                return (
                    True,
                    f"Binary max length reduced from {baseline.length} to {target.length} bytes.",
                )
        return False, None

    if b_type in _BLOB_MAX_BYTES and t_type in _BLOB_MAX_BYTES:
        if _BLOB_MAX_BYTES[t_type] < _BLOB_MAX_BYTES[b_type]:
            return True, f"Blob storage capacity reduced from {b_type} to {t_type}."
        return False, None

    if b_type in _BLOB_MAX_BYTES and t_type in {"BINARY", "VARBINARY"}:
        t_len = target.length or 0
        if t_len < _BLOB_MAX_BYTES[b_type]:
            return (
                True,
                f"Blob column {baseline.data_type} narrowed to bounded {target.data_type}.",
            )
        return False, None

    # 4. DECIMAL / NUMERIC precision & scale
    if b_type == "DECIMAL" and t_type == "DECIMAL":
        b_prec = baseline.precision or 10
        b_scale = baseline.scale or 0
        t_prec = target.precision or 10
        t_scale = target.scale or 0
        b_int_digits = b_prec - b_scale
        t_int_digits = t_prec - t_scale
        if t_prec < b_prec or t_scale < b_scale or t_int_digits < b_int_digits:
            return (
                True,
                f"Decimal precision/scale narrowed from {baseline.data_type} to {target.data_type}.",
            )
        return False, None

    if b_type == "DECIMAL" and t_type in _INT_RANK:
        return True, f"Decimal {baseline.data_type} converted to integer {target.data_type} (loses fractional precision)."

    # 5. Floating point family
    if b_type in _FLOAT_RANK and t_type in _FLOAT_RANK:
        if _FLOAT_RANK[t_type] < _FLOAT_RANK[b_type]:
            return True, f"Floating-point precision narrowed from {b_type} to {t_type}."
        return False, None

    if b_type in _FLOAT_RANK and t_type in _INT_RANK:
        return True, f"Floating-point {b_type} converted to integer {t_type} (loses fractional precision)."

    # 6. Temporal types
    if b_type in _TEMPORAL_RANK and t_type in _TEMPORAL_RANK:
        if _TEMPORAL_RANK[t_type] < _TEMPORAL_RANK[b_type]:
            return True, f"Temporal granularity narrowed from {baseline.data_type} to {target.data_type}."
        if b_type == t_type:
            b_fsp = baseline.length or 0
            t_fsp = target.length or 0
            if t_fsp < b_fsp:
                return (
                    True,
                    f"Fractional seconds precision reduced from {baseline.data_type} to {target.data_type}.",
                )
        return False, None

    # 7. ENUM / SET value removal
    if b_type == "ENUM" and t_type == "ENUM":
        removed = [v for v in baseline.enum_values if v not in target.enum_values]
        if removed:
            return True, f"ENUM values removed ({', '.join(removed)}); existing rows may become invalid."
        return False, None

    if b_type == "SET" and t_type == "SET":
        removed = [v for v in baseline.enum_values if v not in target.enum_values]
        if removed:
            return True, f"SET members removed ({', '.join(removed)}); existing rows may lose flags."
        return False, None

    # 8. JSON narrowed to bounded VARCHAR/CHAR
    if b_type == "JSON" and t_type in {"CHAR", "VARCHAR"}:
        return True, f"JSON column narrowed to bounded {target.data_type}."

    return False, None


class RiskAnalyzer:
    """Evaluates a ``SchemaDiff`` (and optional target ``Schema``) against migration risk rules."""

    def analyze(self, diff: SchemaDiff, target_schema: Schema | None = None) -> RiskReport:
        report = RiskReport()

        # 1. Dropped tables -> CRITICAL
        for table in diff.dropped_tables:
            report.findings.append(
                RiskFinding(
                    severity=RiskSeverity.CRITICAL,
                    rule_id="DROPPED_TABLE",
                    table_name=table.name,
                    object_name=None,
                    message=f"Table '{table.name}' is dropped, causing permanent data loss of {len(table.columns)} column(s).",
                    recommendation=(
                        f"Archive or rename '{table.name}' before dropping, and verify no application queries reference it."
                    ),
                    details={"column_count": len(table.columns)},
                )
            )

        # 2. Added tables -> INFO (plus check unindexed FKs if target_schema isn't scanned separately)
        for table in diff.added_tables:
            report.findings.append(
                RiskFinding(
                    severity=RiskSeverity.INFO,
                    rule_id="ADDED_TABLE",
                    table_name=table.name,
                    object_name=None,
                    message=f"New table '{table.name}' added with {len(table.columns)} column(s).",
                    recommendation="Non-breaking additive change; ensure migration grants/permissions match.",
                    details={"column_count": len(table.columns)},
                )
            )
            if target_schema is None:
                self._check_table_foreign_keys(table, report)

        # 3. Modified tables
        for td in diff.table_diffs:
            self._analyze_table_diff(td, report)
            if target_schema is None:
                # Without full target_schema, check added FKs at minimum
                for fk in td.added_foreign_keys:
                    # Handled cleanly below when target_schema is provided
                    pass

        # 4. Check all tables in target_schema for foreign keys without a supporting index -> WARNING
        if target_schema is not None:
            for table in target_schema.tables.values():
                self._check_table_foreign_keys(table, report)

        return report

    def _analyze_table_diff(self, td: TableDiff, report: RiskReport) -> None:
        table_name = td.table_name

        # Dropped columns -> CRITICAL
        for col in td.dropped_columns:
            report.findings.append(
                RiskFinding(
                    severity=RiskSeverity.CRITICAL,
                    rule_id="DROPPED_COLUMN",
                    table_name=table_name,
                    object_name=col.name,
                    message=f"Column '{table_name}.{col.name}' ({col.data_type}) is dropped, causing permanent data loss.",
                    recommendation=(
                        f"Verify '{col.name}' is no longer read/written by deployed code and back up data before dropping."
                    ),
                    details={"data_type": col.data_type},
                )
            )

        # Added columns -> INFO
        for col in td.added_columns:
            note = (
                "Non-null column without DEFAULT; verify existing rows if table is populated."
                if (not col.nullable and col.default is None and not col.auto_increment)
                else "Additive non-breaking column change."
            )
            report.findings.append(
                RiskFinding(
                    severity=RiskSeverity.INFO,
                    rule_id="ADDED_COLUMN",
                    table_name=table_name,
                    object_name=col.name,
                    message=f"Column '{table_name}.{col.name}' ({col.data_type}) added.",
                    recommendation=note,
                    details={"data_type": col.data_type, "nullable": col.nullable, "default": col.default},
                )
            )

        # Modified columns -> WARNING on narrowing, INFO on non-narrowing/widening
        for change in td.modified_columns:
            self._analyze_column_change(table_name, change, report)

        # Added indexes -> INFO
        for idx in td.added_indexes:
            cols_str = ", ".join(idx.columns)
            kind = "Unique index" if idx.unique else "Index"
            report.findings.append(
                RiskFinding(
                    severity=RiskSeverity.INFO,
                    rule_id="ADDED_INDEX",
                    table_name=table_name,
                    object_name=idx.name,
                    message=f"{kind} '{idx.name}' added on '{table_name} ({cols_str})'.",
                    recommendation="Additive index change; monitor online DDL lock/build time on large tables.",
                    details={"columns": list(idx.columns), "unique": idx.unique},
                )
            )

        # Dropped indexes -> INFO
        for idx in td.dropped_indexes:
            cols_str = ", ".join(idx.columns)
            report.findings.append(
                RiskFinding(
                    severity=RiskSeverity.INFO,
                    rule_id="DROPPED_INDEX",
                    table_name=table_name,
                    object_name=idx.name,
                    message=f"Index '{idx.name}' on '{table_name} ({cols_str})' was dropped.",
                    recommendation="Confirm no critical queries or foreign keys rely on this index.",
                    details={"columns": list(idx.columns), "unique": idx.unique},
                )
            )

        # Added foreign keys -> INFO (missing index is flagged separately as WARNING)
        for fk in td.added_foreign_keys:
            cols_str = ", ".join(fk.columns)
            ref_cols_str = ", ".join(fk.referenced_columns)
            report.findings.append(
                RiskFinding(
                    severity=RiskSeverity.INFO,
                    rule_id="ADDED_FOREIGN_KEY",
                    table_name=table_name,
                    object_name=fk.display_name(),
                    message=(
                        f"Foreign key '{fk.display_name()}' added: "
                        f"({cols_str}) -> {fk.referenced_table}({ref_cols_str})."
                    ),
                    recommendation="Ensure existing rows satisfy referential integrity before applying.",
                    details=fk.to_dict(),
                )
            )

    def _analyze_column_change(
        self,
        table_name: str,
        change: ColumnChange,
        report: RiskReport,
    ) -> None:
        base = change.baseline
        targ = change.target

        if change.type_changed:
            narrowing, reason = is_narrowing_type_change(base, targ)
            if narrowing:
                report.findings.append(
                    RiskFinding(
                        severity=RiskSeverity.WARNING,
                        rule_id="NARROWING_COLUMN_TYPE",
                        table_name=table_name,
                        object_name=change.column_name,
                        message=(
                            f"Column '{table_name}.{change.column_name}' narrowed from "
                            f"{base.data_type} to {targ.data_type}. {reason or ''}".strip()
                        ),
                        recommendation=(
                            f"Audit existing '{table_name}.{change.column_name}' values for truncation or overflow before migrating."
                        ),
                        details={
                            "baseline_type": base.data_type,
                            "target_type": targ.data_type,
                        },
                    )
                )
            else:
                report.findings.append(
                    RiskFinding(
                        severity=RiskSeverity.INFO,
                        rule_id="WIDENING_COLUMN_TYPE",
                        table_name=table_name,
                        object_name=change.column_name,
                        message=(
                            f"Column '{table_name}.{change.column_name}' changed from "
                            f"{base.data_type} to {targ.data_type} (non-narrowing)."
                        ),
                        recommendation="Non-truncating type change; verify table-copy lock duration on large tables.",
                        details={
                            "baseline_type": base.data_type,
                            "target_type": targ.data_type,
                        },
                    )
                )

        if change.nullability_changed:
            if base.nullable and not targ.nullable:
                report.findings.append(
                    RiskFinding(
                        severity=RiskSeverity.WARNING,
                        rule_id="TIGHTENED_NULLABILITY",
                        table_name=table_name,
                        object_name=change.column_name,
                        message=f"Column '{table_name}.{change.column_name}' changed from NULL to NOT NULL.",
                        recommendation="Backfill any NULL values before applying the NOT NULL constraint.",
                        details={"baseline_nullable": True, "target_nullable": False},
                    )
                )
            else:
                report.findings.append(
                    RiskFinding(
                        severity=RiskSeverity.INFO,
                        rule_id="RELAXED_NULLABILITY",
                        table_name=table_name,
                        object_name=change.column_name,
                        message=f"Column '{table_name}.{change.column_name}' changed from NOT NULL to NULL.",
                        recommendation="Non-breaking constraint relaxation.",
                        details={"baseline_nullable": False, "target_nullable": True},
                    )
                )

    def _check_table_foreign_keys(self, table: Table, report: RiskReport) -> None:
        seen_fk_cols: set[tuple[str, ...]] = set()
        for fk in table.foreign_keys:
            normalized_cols = tuple(c.lower() for c in fk.columns)
            if normalized_cols in seen_fk_cols:
                continue
            seen_fk_cols.add(normalized_cols)

            if not table.has_index_for_columns(fk.columns):
                cols_str = ", ".join(fk.columns)
                report.findings.append(
                    RiskFinding(
                        severity=RiskSeverity.WARNING,
                        rule_id="UNINDEXED_FOREIGN_KEY",
                        table_name=table.name,
                        object_name=fk.display_name(),
                        message=(
                            f"Foreign key '{fk.display_name()}' on '{table.name} ({cols_str})' "
                            f"referencing '{fk.referenced_table}' has no supporting index."
                        ),
                        recommendation=(
                            f"Add INDEX idx_{table.name}_{'_'.join(fk.columns)} ({cols_str}) "
                            "to avoid full-table scans on parent deletes/updates and lock contention."
                        ),
                        details=fk.to_dict(),
                    )
                )


def analyze_schema_risks(diff: SchemaDiff, target_schema: Schema | None = None) -> RiskReport:
    """Convenience function to analyze risks for a ``SchemaDiff``."""
    return RiskAnalyzer().analyze(diff, target_schema=target_schema)
