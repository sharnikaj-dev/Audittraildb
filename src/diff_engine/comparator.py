"""Schema diff engine comparing baseline and target canonical ``Schema`` objects."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from src.models import Column, ForeignKey, Index, Schema, Table


@dataclass(frozen=True, slots=True)
class ColumnChange:
    """Represents a modified column present in both baseline and target tables."""

    column_name: str
    baseline: Column
    target: Column
    type_changed: bool
    nullability_changed: bool
    default_changed: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "column_name": self.column_name,
            "type_changed": self.type_changed,
            "nullability_changed": self.nullability_changed,
            "default_changed": self.default_changed,
            "baseline": self.baseline.to_dict(),
            "target": self.target.to_dict(),
        }


@dataclass(frozen=True, slots=True)
class IndexChange:
    """Represents a modified index sharing the same name across baseline and target."""

    index_name: str
    baseline: Index
    target: Index

    def to_dict(self) -> dict[str, Any]:
        return {
            "index_name": self.index_name,
            "baseline": self.baseline.to_dict(),
            "target": self.target.to_dict(),
        }


@dataclass(slots=True)
class TableDiff:
    """Represents all structural changes within a single table."""

    table_name: str
    added_columns: list[Column] = field(default_factory=list)
    dropped_columns: list[Column] = field(default_factory=list)
    modified_columns: list[ColumnChange] = field(default_factory=list)
    added_indexes: list[Index] = field(default_factory=list)
    dropped_indexes: list[Index] = field(default_factory=list)
    modified_indexes: list[IndexChange] = field(default_factory=list)
    added_foreign_keys: list[ForeignKey] = field(default_factory=list)
    dropped_foreign_keys: list[ForeignKey] = field(default_factory=list)
    primary_key_change: tuple[tuple[str, ...], tuple[str, ...]] | None = None

    @property
    def has_changes(self) -> bool:
        return bool(
            self.added_columns
            or self.dropped_columns
            or self.modified_columns
            or self.added_indexes
            or self.dropped_indexes
            or self.modified_indexes
            or self.added_foreign_keys
            or self.dropped_foreign_keys
            or self.primary_key_change is not None
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "table_name": self.table_name,
            "added_columns": [c.to_dict() for c in self.added_columns],
            "dropped_columns": [c.to_dict() for c in self.dropped_columns],
            "modified_columns": [c.to_dict() for c in self.modified_columns],
            "added_indexes": [i.to_dict() for i in self.added_indexes],
            "dropped_indexes": [i.to_dict() for i in self.dropped_indexes],
            "modified_indexes": [i.to_dict() for i in self.modified_indexes],
            "added_foreign_keys": [fk.to_dict() for fk in self.added_foreign_keys],
            "dropped_foreign_keys": [fk.to_dict() for fk in self.dropped_foreign_keys],
            "primary_key_change": (
                {
                    "baseline": list(self.primary_key_change[0]),
                    "target": list(self.primary_key_change[1]),
                }
                if self.primary_key_change is not None
                else None
            ),
        }


@dataclass(slots=True)
class SchemaDiff:
    """Complete diff between a baseline ``Schema`` and a target ``Schema``."""

    baseline_name: str
    target_name: str
    baseline_source: str | None = None
    target_source: str | None = None
    added_tables: list[Table] = field(default_factory=list)
    dropped_tables: list[Table] = field(default_factory=list)
    table_diffs: list[TableDiff] = field(default_factory=list)

    @property
    def has_changes(self) -> bool:
        return bool(self.added_tables or self.dropped_tables or self.table_diffs)

    def summary_counts(self) -> dict[str, int]:
        return {
            "added_tables": len(self.added_tables),
            "dropped_tables": len(self.dropped_tables),
            "modified_tables": len(self.table_diffs),
            "added_columns": sum(len(td.added_columns) for td in self.table_diffs),
            "dropped_columns": sum(len(td.dropped_columns) for td in self.table_diffs),
            "modified_columns": sum(len(td.modified_columns) for td in self.table_diffs),
            "added_indexes": sum(len(td.added_indexes) for td in self.table_diffs),
            "dropped_indexes": sum(len(td.dropped_indexes) for td in self.table_diffs),
            "modified_indexes": sum(len(td.modified_indexes) for td in self.table_diffs),
            "added_foreign_keys": sum(len(td.added_foreign_keys) for td in self.table_diffs),
            "dropped_foreign_keys": sum(len(td.dropped_foreign_keys) for td in self.table_diffs),
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "baseline_name": self.baseline_name,
            "target_name": self.target_name,
            "baseline_source": self.baseline_source,
            "target_source": self.target_source,
            "has_changes": self.has_changes,
            "summary": self.summary_counts(),
            "added_tables": [t.to_dict() for t in self.added_tables],
            "dropped_tables": [t.to_dict() for t in self.dropped_tables],
            "table_diffs": [td.to_dict() for td in self.table_diffs],
        }


def _index_signature(idx: Index) -> tuple[tuple[str, ...], bool, str]:
    return (
        tuple(c.lower() for c in idx.columns),
        idx.unique,
        idx.index_type.upper(),
    )


class SchemaComparator:
    """Compares a baseline schema against a target schema."""

    def compare(self, baseline: Schema, target: Schema) -> SchemaDiff:
        diff = SchemaDiff(
            baseline_name=baseline.name,
            target_name=target.name,
            baseline_source=baseline.source,
            target_source=target.source,
        )

        base_tables = {name.lower(): tbl for name, tbl in baseline.tables.items()}
        targ_tables = {name.lower(): tbl for name, tbl in target.tables.items()}

        for key, tbl in targ_tables.items():
            if key not in base_tables:
                diff.added_tables.append(tbl)

        for key, tbl in base_tables.items():
            if key not in targ_tables:
                diff.dropped_tables.append(tbl)

        for key, base_tbl in base_tables.items():
            if key in targ_tables:
                table_diff = self._compare_tables(base_tbl, targ_tables[key])
                if table_diff.has_changes:
                    diff.table_diffs.append(table_diff)

        return diff

    def _compare_tables(self, baseline: Table, target: Table) -> TableDiff:
        td = TableDiff(table_name=target.name)

        base_cols = {name.lower(): col for name, col in baseline.columns.items()}
        targ_cols = {name.lower(): col for name, col in target.columns.items()}

        for key, col in targ_cols.items():
            if key not in base_cols:
                td.added_columns.append(col)

        for key, col in base_cols.items():
            if key not in targ_cols:
                td.dropped_columns.append(col)

        for key, base_col in base_cols.items():
            if key in targ_cols:
                targ_col = targ_cols[key]
                type_changed = base_col.data_type.upper() != targ_col.data_type.upper()
                nullability_changed = base_col.nullable != targ_col.nullable
                default_changed = base_col.default != targ_col.default
                if type_changed or nullability_changed or default_changed:
                    td.modified_columns.append(
                        ColumnChange(
                            column_name=targ_col.name,
                            baseline=base_col,
                            target=targ_col,
                            type_changed=type_changed,
                            nullability_changed=nullability_changed,
                            default_changed=default_changed,
                        )
                    )

        # Index diffing
        base_idxs = {name.lower(): idx for name, idx in baseline.indexes.items()}
        targ_idxs = {name.lower(): idx for name, idx in target.indexes.items()}

        for key, idx in targ_idxs.items():
            if key not in base_idxs:
                td.added_indexes.append(idx)

        for key, idx in base_idxs.items():
            if key not in targ_idxs:
                td.dropped_indexes.append(idx)

        for key, base_idx in base_idxs.items():
            if key in targ_idxs:
                targ_idx = targ_idxs[key]
                if _index_signature(base_idx) != _index_signature(targ_idx):
                    td.modified_indexes.append(
                        IndexChange(
                            index_name=targ_idx.name,
                            baseline=base_idx,
                            target=targ_idx,
                        )
                    )

        # Foreign key diffing (by structural signature)
        base_fks = {fk.signature: fk for fk in baseline.foreign_keys}
        targ_fks = {fk.signature: fk for fk in target.foreign_keys}

        for sig, fk in targ_fks.items():
            if sig not in base_fks:
                td.added_foreign_keys.append(fk)

        for sig, fk in base_fks.items():
            if sig not in targ_fks:
                td.dropped_foreign_keys.append(fk)

        # Primary key diffing
        base_pk = tuple(c.lower() for c in baseline.primary_key)
        targ_pk = tuple(c.lower() for c in target.primary_key)
        if base_pk != targ_pk:
            td.primary_key_change = (baseline.primary_key, target.primary_key)

        return td


def compare_schemas(baseline: Schema, target: Schema) -> SchemaDiff:
    """Convenience function to compare two ``Schema`` instances."""
    return SchemaComparator().compare(baseline, target)
