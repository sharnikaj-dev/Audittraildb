"""Canonical schema data models shared across DDL parsing, diffing, and risk analysis.

Phase 2 extensibility:
Live MySQL INFORMATION_SCHEMA inspectors should implement ``SchemaProvider`` and emit
these exact ``Schema`` / ``Table`` / ``Column`` / ``Index`` / ``ForeignKey`` models so
the diff engine and risk analyzer remain completely source-agnostic.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Protocol, runtime_checkable


@dataclass(frozen=True, slots=True)
class Column:
    """Represents a single column inside a SQL table."""

    name: str
    data_type: str
    base_type: str
    length: int | None = None
    precision: int | None = None
    scale: int | None = None
    enum_values: tuple[str, ...] = ()
    unsigned: bool = False
    nullable: bool = True
    default: str | None = None
    auto_increment: bool = False
    is_primary_key: bool = False
    is_unique: bool = False
    comment: str | None = None

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["enum_values"] = list(self.enum_values)
        return data


@dataclass(frozen=True, slots=True)
class ForeignKey:
    """Represents a FOREIGN KEY constraint on a table."""

    name: str | None
    columns: tuple[str, ...]
    referenced_table: str
    referenced_columns: tuple[str, ...]
    on_delete: str | None = None
    on_update: str | None = None

    @property
    def signature(self) -> tuple[tuple[str, ...], str, tuple[str, ...]]:
        """Canonical structural identity independent of auto-generated constraint names."""
        return (
            tuple(c.lower() for c in self.columns),
            self.referenced_table.lower(),
            tuple(c.lower() for c in self.referenced_columns),
        )

    def display_name(self) -> str:
        if self.name:
            return self.name
        cols = ", ".join(self.columns)
        return f"fk({cols})->{self.referenced_table}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "columns": list(self.columns),
            "referenced_table": self.referenced_table,
            "referenced_columns": list(self.referenced_columns),
            "on_delete": self.on_delete,
            "on_update": self.on_update,
        }


@dataclass(frozen=True, slots=True)
class Index:
    """Represents a secondary or unique index on a table."""

    name: str
    columns: tuple[str, ...]
    unique: bool = False
    index_type: str = "BTREE"

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "columns": list(self.columns),
            "unique": self.unique,
            "index_type": self.index_type,
        }


@dataclass(slots=True)
class Table:
    """Represents a SQL table definition."""

    name: str
    columns: dict[str, Column] = field(default_factory=dict)
    primary_key: tuple[str, ...] = ()
    foreign_keys: list[ForeignKey] = field(default_factory=list)
    indexes: dict[str, Index] = field(default_factory=dict)
    engine: str | None = None
    charset: str | None = None
    collation: str | None = None
    comment: str | None = None

    def get_column(self, name: str) -> Column | None:
        key = name.lower()
        for col_name, col in self.columns.items():
            if col_name.lower() == key:
                return col
        return None

    def has_index_for_columns(self, columns: tuple[str, ...]) -> bool:
        """Return True if ``columns`` is a leftmost prefix of the PK or a B-tree/Hash index."""
        if not columns:
            return False
        target = tuple(c.lower() for c in columns)
        width = len(target)

        if len(self.primary_key) >= width:
            if tuple(c.lower() for c in self.primary_key[:width]) == target:
                return True

        for idx in self.indexes.values():
            if idx.index_type.upper() in {"FULLTEXT", "SPATIAL"}:
                continue
            if len(idx.columns) >= width:
                if tuple(c.lower() for c in idx.columns[:width]) == target:
                    return True

        return False

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "columns": {k: v.to_dict() for k, v in self.columns.items()},
            "primary_key": list(self.primary_key),
            "foreign_keys": [fk.to_dict() for fk in self.foreign_keys],
            "indexes": {k: v.to_dict() for k, v in self.indexes.items()},
            "engine": self.engine,
            "charset": self.charset,
            "collation": self.collation,
            "comment": self.comment,
        }


@dataclass(slots=True)
class Schema:
    """Represents a complete database schema snapshot."""

    name: str = "default"
    source: str | None = None
    tables: dict[str, Table] = field(default_factory=dict)

    def get_table(self, name: str) -> Table | None:
        key = name.lower()
        for tbl_name, tbl in self.tables.items():
            if tbl_name.lower() == key:
                return tbl
        return None

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "source": self.source,
            "tables": {k: v.to_dict() for k, v in self.tables.items()},
        }


@runtime_checkable
class SchemaProvider(Protocol):
    """Protocol for Phase 1 DDL parsers and Phase 2 live INFORMATION_SCHEMA inspectors."""

    def load_schema(self) -> Schema:
        """Load and return a canonical Schema representation."""
        ...
