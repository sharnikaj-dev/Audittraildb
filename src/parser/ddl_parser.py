"""MySQL DDL parser for Phase 1 of AuditTrailDB.

Parses ``CREATE TABLE`` and ``CREATE INDEX`` statements from MySQL ``.sql`` files
into canonical ``Schema`` dataclasses using a paren- and quote-aware scanner.
"""

from __future__ import annotations

import re
from dataclasses import replace
from pathlib import Path

from src.models import Column, ForeignKey, Index, Schema, SchemaProvider, Table


class DDLParseError(ValueError):
    """Raised when a DDL statement cannot be parsed."""


_TYPE_ALIASES: dict[str, str] = {
    "INTEGER": "INT",
    "INT4": "INT",
    "INT8": "BIGINT",
    "INT2": "SMALLINT",
    "INT1": "TINYINT",
    "NUMERIC": "DECIMAL",
    "DEC": "DECIMAL",
    "FIXED": "DECIMAL",
    "REAL": "DOUBLE",
    "DOUBLE PRECISION": "DOUBLE",
    "CHARACTER VARYING": "VARCHAR",
    "CHARACTER": "CHAR",
    "BOOL": "BOOLEAN",
}

_TWO_WORD_TYPES = {
    ("DOUBLE", "PRECISION"),
    ("CHARACTER", "VARYING"),
    ("LONG", "VARBINARY"),
    ("LONG", "VARCHAR"),
}

_FK_ACTIONS = r"(?:RESTRICT|CASCADE|SET\s+NULL|NO\s+ACTION|SET\s+DEFAULT)"

_CREATE_TABLE_PREFIX_RE = re.compile(
    r"^\s*CREATE\s+(?:TEMPORARY\s+)?TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?",
    re.IGNORECASE,
)

_CREATE_INDEX_RE = re.compile(
    r"^\s*CREATE\s+(?:(UNIQUE|FULLTEXT|SPATIAL)\s+)?INDEX\s+"
    r"(`(?:``|[^`])+`|\"(?:\"\"|[^\"])+\"|[A-Za-z0-9_$]+)\s+"
    r"(?:USING\s+(BTREE|HASH)\s+)?"
    r"ON\s+([^\s(]+)\s*\(",
    re.IGNORECASE,
)


def _strip_sql_comments(sql: str) -> str:
    """Remove ``--``, ``#``, and ``/* ... */`` comments while preserving literals."""
    out: list[str] = []
    i = 0
    n = len(sql)
    in_single = False
    in_double = False
    in_backtick = False

    while i < n:
        ch = sql[i]

        if in_single:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(sql[i + 1])
                i += 2
                continue
            if ch == "'":
                if i + 1 < n and sql[i + 1] == "'":
                    out.append(sql[i + 1])
                    i += 2
                    continue
                in_single = False
            i += 1
            continue

        if in_double:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(sql[i + 1])
                i += 2
                continue
            if ch == '"':
                if i + 1 < n and sql[i + 1] == '"':
                    out.append(sql[i + 1])
                    i += 2
                    continue
                in_double = False
            i += 1
            continue

        if in_backtick:
            out.append(ch)
            if ch == "`":
                if i + 1 < n and sql[i + 1] == "`":
                    out.append(sql[i + 1])
                    i += 2
                    continue
                in_backtick = False
            i += 1
            continue

        if ch == "'":
            in_single = True
            out.append(ch)
            i += 1
        elif ch == '"':
            in_double = True
            out.append(ch)
            i += 1
        elif ch == "`":
            in_backtick = True
            out.append(ch)
            i += 1
        elif ch == "-" and i + 1 < n and sql[i + 1] == "-":
            # MySQL `-- ` or `--\t` or `--\n` comment
            if i + 2 == n or sql[i + 2] in (" ", "\t", "\r", "\n"):
                while i < n and sql[i] != "\n":
                    i += 1
                out.append("\n")
                i += 1
            else:
                out.append(ch)
                i += 1
        elif ch == "#":
            while i < n and sql[i] != "\n":
                i += 1
            out.append("\n")
            i += 1
        elif ch == "/" and i + 1 < n and sql[i + 1] == "*":
            i += 2
            while i + 1 < n and not (sql[i] == "*" and sql[i + 1] == "/"):
                i += 1
            i += 2
            out.append(" ")
        else:
            out.append(ch)
            i += 1

    return "".join(out)


def _split_statements(sql: str) -> list[str]:
    """Split SQL text on semicolons outside quoted strings and identifiers."""
    statements: list[str] = []
    buf: list[str] = []
    i = 0
    n = len(sql)
    in_single = False
    in_double = False
    in_backtick = False

    while i < n:
        ch = sql[i]
        if in_single:
            buf.append(ch)
            if ch == "\\" and i + 1 < n:
                buf.append(sql[i + 1])
                i += 2
                continue
            if ch == "'":
                if i + 1 < n and sql[i + 1] == "'":
                    buf.append(sql[i + 1])
                    i += 2
                    continue
                in_single = False
            i += 1
            continue

        if in_double:
            buf.append(ch)
            if ch == "\\" and i + 1 < n:
                buf.append(sql[i + 1])
                i += 2
                continue
            if ch == '"':
                if i + 1 < n and sql[i + 1] == '"':
                    buf.append(sql[i + 1])
                    i += 2
                    continue
                in_double = False
            i += 1
            continue

        if in_backtick:
            buf.append(ch)
            if ch == "`":
                if i + 1 < n and sql[i + 1] == "`":
                    buf.append(sql[i + 1])
                    i += 2
                    continue
                in_backtick = False
            i += 1
            continue

        if ch == "'":
            in_single = True
            buf.append(ch)
        elif ch == '"':
            in_double = True
            buf.append(ch)
        elif ch == "`":
            in_backtick = True
            buf.append(ch)
        elif ch == ";":
            stmt = "".join(buf).strip()
            if stmt:
                statements.append(stmt)
            buf.clear()
        else:
            buf.append(ch)
        i += 1

    tail = "".join(buf).strip()
    if tail:
        statements.append(tail)
    return statements


def _find_matching_paren(text: str, open_idx: int) -> int:
    """Find the closing ``)`` matching ``text[open_idx] == '('``."""
    depth = 0
    i = open_idx
    n = len(text)
    in_single = False
    in_double = False
    in_backtick = False

    while i < n:
        ch = text[i]
        if in_single:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == "'":
                if i + 1 < n and text[i + 1] == "'":
                    i += 2
                    continue
                in_single = False
            i += 1
            continue
        if in_double:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == '"':
                if i + 1 < n and text[i + 1] == '"':
                    i += 2
                    continue
                in_double = False
            i += 1
            continue
        if in_backtick:
            if ch == "`":
                if i + 1 < n and text[i + 1] == "`":
                    i += 2
                    continue
                in_backtick = False
            i += 1
            continue

        if ch == "'":
            in_single = True
        elif ch == '"':
            in_double = True
        elif ch == "`":
            in_backtick = True
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return i
        i += 1

    raise DDLParseError("Unbalanced parentheses in DDL statement.")


def _split_top_level_commas(text: str) -> list[str]:
    """Split ``text`` on commas at parenthesis depth 0 outside quotes."""
    parts: list[str] = []
    buf: list[str] = []
    depth = 0
    i = 0
    n = len(text)
    in_single = False
    in_double = False
    in_backtick = False

    while i < n:
        ch = text[i]
        if in_single:
            buf.append(ch)
            if ch == "\\" and i + 1 < n:
                buf.append(text[i + 1])
                i += 2
                continue
            if ch == "'":
                if i + 1 < n and text[i + 1] == "'":
                    buf.append(text[i + 1])
                    i += 2
                    continue
                in_single = False
            i += 1
            continue
        if in_double:
            buf.append(ch)
            if ch == "\\" and i + 1 < n:
                buf.append(text[i + 1])
                i += 2
                continue
            if ch == '"':
                if i + 1 < n and text[i + 1] == '"':
                    buf.append(text[i + 1])
                    i += 2
                    continue
                in_double = False
            i += 1
            continue
        if in_backtick:
            buf.append(ch)
            if ch == "`":
                if i + 1 < n and text[i + 1] == "`":
                    buf.append(text[i + 1])
                    i += 2
                    continue
                in_backtick = False
            i += 1
            continue

        if ch == "'":
            in_single = True
            buf.append(ch)
        elif ch == '"':
            in_double = True
            buf.append(ch)
        elif ch == "`":
            in_backtick = True
            buf.append(ch)
        elif ch == "(":
            depth += 1
            buf.append(ch)
        elif ch == ")":
            depth -= 1
            buf.append(ch)
        elif ch == "," and depth == 0:
            item = "".join(buf).strip()
            if item:
                parts.append(item)
            buf.clear()
        else:
            buf.append(ch)
        i += 1

    tail = "".join(buf).strip()
    if tail:
        parts.append(tail)
    return parts


def _unquote_identifier(raw: str) -> str:
    """Strip surrounding backticks/double-quotes and unescape doubled quotes."""
    s = raw.strip()
    if len(s) >= 2 and s[0] == "`" and s[-1] == "`":
        return s[1:-1].replace("``", "`")
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        return s[1:-1].replace('""', '"')
    return s


def _normalize_object_name(raw: str) -> str:
    """Extract the table name from an optionally schema-qualified identifier."""
    parts: list[str] = []
    buf: list[str] = []
    in_backtick = False
    in_double = False
    i = 0
    while i < len(raw):
        ch = raw[i]
        if in_backtick:
            buf.append(ch)
            if ch == "`":
                if i + 1 < len(raw) and raw[i + 1] == "`":
                    buf.append(raw[i + 1])
                    i += 2
                    continue
                in_backtick = False
        elif in_double:
            buf.append(ch)
            if ch == '"':
                if i + 1 < len(raw) and raw[i + 1] == '"':
                    buf.append(raw[i + 1])
                    i += 2
                    continue
                in_double = False
        else:
            if ch == "`":
                in_backtick = True
                buf.append(ch)
            elif ch == '"':
                in_double = True
                buf.append(ch)
            elif ch == ".":
                parts.append(_unquote_identifier("".join(buf)))
                buf.clear()
            else:
                buf.append(ch)
        i += 1
    if buf:
        parts.append(_unquote_identifier("".join(buf)))
    return parts[-1] if parts else ""


def _read_identifier(text: str, pos: int) -> tuple[str, int]:
    """Read a single SQL identifier starting at ``pos``, returning (name, new_pos)."""
    n = len(text)
    while pos < n and text[pos].isspace():
        pos += 1
    if pos >= n:
        raise DDLParseError("Expected identifier, found end of input.")

    ch = text[pos]
    if ch in ("`", '"'):
        quote = ch
        pos += 1
        chars: list[str] = []
        while pos < n:
            c = text[pos]
            if c == quote:
                if pos + 1 < n and text[pos + 1] == quote:
                    chars.append(quote)
                    pos += 2
                    continue
                return "".join(chars), pos + 1
            chars.append(c)
            pos += 1
        raise DDLParseError("Unterminated quoted identifier.")

    start = pos
    while pos < n and (text[pos].isalnum() or text[pos] in ("_", "$")):
        pos += 1
    if pos == start:
        raise DDLParseError(f"Unexpected character {text[pos]!r} while reading identifier.")
    return text[start:pos], pos


def _read_string_literal(text: str, pos: int) -> tuple[str, int]:
    """Read a SQL string literal starting at ``pos``."""
    n = len(text)
    while pos < n and text[pos].isspace():
        pos += 1
    if pos >= n or text[pos] not in ("'", '"'):
        raise DDLParseError("Expected string literal.")
    quote = text[pos]
    pos += 1
    chars: list[str] = []
    while pos < n:
        ch = text[pos]
        if ch == "\\" and pos + 1 < n:
            chars.append(text[pos + 1])
            pos += 2
            continue
        if ch == quote:
            if pos + 1 < n and text[pos + 1] == quote:
                chars.append(quote)
                pos += 2
                continue
            return "".join(chars), pos + 1
        chars.append(ch)
        pos += 1
    raise DDLParseError("Unterminated string literal.")


def _parse_column_list(paren_body: str) -> tuple[str, ...]:
    """Parse ``col1, col2(191) DESC`` inside an index/key definition."""
    cols: list[str] = []
    for raw_part in _split_top_level_commas(paren_body):
        part = raw_part.strip()
        if not part:
            continue
        if part[0] in ("`", '"'):
            col_name, _ = _read_identifier(part, 0)
        else:
            # Strip prefix length `(191)` and sort direction `ASC`/`DESC`
            match = re.match(r"^([A-Za-z0-9_$]+)", part)
            if not match:
                continue
            col_name = match.group(1)
        cols.append(col_name)
    return tuple(cols)


def _tokenize_rest(text: str) -> list[str]:
    """Tokenize column attribute tail preserving quoted strings and parenthesized groups."""
    tokens: list[str] = []
    i = 0
    n = len(text)

    while i < n:
        if text[i].isspace():
            i += 1
            continue
        ch = text[i]
        if ch in ("'", '"'):
            quote = ch
            start = i
            i += 1
            while i < n:
                if text[i] == "\\" and i + 1 < n:
                    i += 2
                    continue
                if text[i] == quote:
                    if i + 1 < n and text[i + 1] == quote:
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            tokens.append(text[start:i])
        elif ch == "(":
            end = _find_matching_paren(text, i)
            tokens.append(text[i : end + 1])
            i = end + 1
        else:
            start = i
            while i < n and not text[i].isspace() and text[i] not in ("(", "'", '"'):
                i += 1
            tokens.append(text[start:i])
    return tokens


def _parse_enum_values(paren_body: str) -> tuple[str, ...]:
    values: list[str] = []
    for item in _split_top_level_commas(paren_body):
        item = item.strip()
        if item and item[0] in ("'", '"'):
            val, _ = _read_string_literal(item, 0)
            values.append(val)
        elif item:
            values.append(item)
    return tuple(values)


class DDLParser(SchemaProvider):
    """Parser converting MySQL DDL scripts into canonical ``Schema`` models."""

    def __init__(self, sql_or_path: str | Path | None = None, schema_name: str = "default") -> None:
        self._sql_or_path = sql_or_path
        self._schema_name = schema_name

    def load_schema(self) -> Schema:
        """Implement ``SchemaProvider.load_schema`` for Phase 1 / Phase 2 parity."""
        if self._sql_or_path is None:
            raise ValueError("No SQL text or file path provided to DDLParser.")
        if isinstance(self._sql_or_path, Path):
            return self.parse_file(self._sql_or_path, schema_name=self._schema_name)
        candidate = Path(self._sql_or_path)
        if "\n" not in self._sql_or_path and candidate.exists() and candidate.is_file():
            return self.parse_file(candidate, schema_name=self._schema_name)
        return self.parse(self._sql_or_path, schema_name=self._schema_name)

    def parse_file(self, file_path: str | Path, schema_name: str | None = None) -> Schema:
        """Read a ``.sql`` file and parse its DDL statements."""
        path = Path(file_path)
        if not path.exists():
            raise FileNotFoundError(f"SQL file not found: {path}")
        sql_text = path.read_text(encoding="utf-8")
        return self.parse(
            sql_text,
            schema_name=schema_name or path.stem,
            source=str(path),
        )

    def parse(
        self,
        sql: str,
        schema_name: str = "default",
        source: str | None = None,
    ) -> Schema:
        """Parse a SQL DDL string into a ``Schema``."""
        cleaned = _strip_sql_comments(sql)
        statements = _split_statements(cleaned)
        schema = Schema(name=schema_name, source=source)

        for stmt in statements:
            if _CREATE_TABLE_PREFIX_RE.match(stmt):
                table = self._parse_create_table(stmt)
                schema.tables[table.name] = table
            elif _CREATE_INDEX_RE.match(stmt):
                self._apply_create_index(stmt, schema)

        return schema

    def _parse_create_table(self, stmt: str) -> Table:
        prefix_match = _CREATE_TABLE_PREFIX_RE.match(stmt)
        if not prefix_match:
            raise DDLParseError(f"Not a CREATE TABLE statement: {stmt[:60]}")

        pos = prefix_match.end()
        open_paren = -1
        in_backtick = False
        in_double = False
        i = pos
        while i < len(stmt):
            ch = stmt[i]
            if in_backtick:
                if ch == "`":
                    in_backtick = False
            elif in_double:
                if ch == '"':
                    in_double = False
            else:
                if ch == "`":
                    in_backtick = True
                elif ch == '"':
                    in_double = True
                elif ch == "(":
                    open_paren = i
                    break
            i += 1

        if open_paren == -1:
            raise DDLParseError(f"Missing column/constraint list in CREATE TABLE: {stmt[:80]}")

        raw_table_name = stmt[pos:open_paren].strip()
        table_name = _normalize_object_name(raw_table_name)
        if not table_name:
            raise DDLParseError(f"Could not determine table name in: {stmt[:80]}")

        close_paren = _find_matching_paren(stmt, open_paren)
        body = stmt[open_paren + 1 : close_paren]
        options_tail = stmt[close_paren + 1 :].strip()

        table = Table(name=table_name)
        self._parse_table_options(options_tail, table)

        auto_idx_counter = 0
        for item in _split_top_level_commas(body):
            item_stripped = item.strip()
            if not item_stripped:
                continue
            auto_idx_counter = self._parse_table_item(item_stripped, table, auto_idx_counter)

        # Normalize PK columns (implicitly NOT NULL in MySQL) and inline UNIQUE indexes.
        pk_lower = {c.lower() for c in table.primary_key}
        for col_name, col in list(table.columns.items()):
            is_pk = col.is_primary_key or col_name.lower() in pk_lower
            nullable = False if is_pk else col.nullable
            if is_pk != col.is_primary_key or nullable != col.nullable:
                table.columns[col_name] = replace(col, is_primary_key=is_pk, nullable=nullable)

            if col.is_unique:
                already_has_unique = any(
                    idx.unique
                    and len(idx.columns) == 1
                    and idx.columns[0].lower() == col_name.lower()
                    for idx in table.indexes.values()
                )
                if not already_has_unique:
                    idx_name = f"uq_{col_name}"
                    if idx_name in table.indexes:
                        idx_name = f"uq_{table.name}_{col_name}"
                    table.indexes[idx_name] = Index(
                        name=idx_name,
                        columns=(col_name,),
                        unique=True,
                        index_type="BTREE",
                    )

        return table

    def _parse_table_options(self, tail: str, table: Table) -> None:
        if not tail:
            return
        engine_match = re.search(r"\bENGINE\s*=\s*([A-Za-z0-9_]+)", tail, re.IGNORECASE)
        if engine_match:
            table.engine = engine_match.group(1)

        charset_match = re.search(
            r"\b(?:DEFAULT\s+)?(?:CHARACTER\s+SET|CHARSET)\s*=?\s*([A-Za-z0-9_]+)",
            tail,
            re.IGNORECASE,
        )
        if charset_match:
            table.charset = charset_match.group(1)

        collate_match = re.search(
            r"\b(?:DEFAULT\s+)?COLLATE\s*=?\s*([A-Za-z0-9_]+)",
            tail,
            re.IGNORECASE,
        )
        if collate_match:
            table.collation = collate_match.group(1)

        comment_match = re.search(r"\bCOMMENT\s*=\s*(['\"])", tail, re.IGNORECASE)
        if comment_match:
            comment_text, _ = _read_string_literal(tail, comment_match.start(1))
            table.comment = comment_text

    def _parse_table_item(self, item: str, table: Table, auto_idx_counter: int) -> int:
        working = item
        constraint_name: str | None = None

        constraint_match = re.match(r"^CONSTRAINT\s+", working, re.IGNORECASE)
        if constraint_match:
            after = working[constraint_match.end() :].lstrip()
            # Optional constraint symbol before PRIMARY KEY / UNIQUE / FOREIGN KEY / CHECK
            if not re.match(
                r"^(PRIMARY\s+KEY|UNIQUE|FOREIGN\s+KEY|CHECK)\b",
                after,
                re.IGNORECASE,
            ):
                constraint_name, next_pos = _read_identifier(after, 0)
                working = after[next_pos:].lstrip()
            else:
                working = after

        # 1. PRIMARY KEY (...)
        pk_match = re.match(r"^PRIMARY\s+KEY\b", working, re.IGNORECASE)
        if pk_match:
            open_idx = working.find("(", pk_match.end())
            if open_idx == -1:
                raise DDLParseError(f"Malformed PRIMARY KEY clause: {item}")
            close_idx = _find_matching_paren(working, open_idx)
            cols = _parse_column_list(working[open_idx + 1 : close_idx])
            table.primary_key = cols
            return auto_idx_counter

        # 2. FOREIGN KEY (...) REFERENCES ...
        fk_match = re.match(r"^FOREIGN\s+KEY\b", working, re.IGNORECASE)
        if fk_match:
            rest = working[fk_match.end() :].lstrip()
            fk_index_name: str | None = None
            if rest and rest[0] != "(":
                fk_index_name, next_pos = _read_identifier(rest, 0)
                rest = rest[next_pos:].lstrip()

            if not rest.startswith("("):
                raise DDLParseError(f"Malformed FOREIGN KEY column list: {item}")
            close_cols = _find_matching_paren(rest, 0)
            fk_cols = _parse_column_list(rest[1:close_cols])
            after_cols = rest[close_cols + 1 :].lstrip()

            ref_match = re.match(r"^REFERENCES\s+", after_cols, re.IGNORECASE)
            if not ref_match:
                raise DDLParseError(f"Missing REFERENCES in FOREIGN KEY: {item}")
            ref_rest = after_cols[ref_match.end() :]
            open_ref = ref_rest.find("(")
            if open_ref == -1:
                raise DDLParseError(f"Missing referenced columns in FOREIGN KEY: {item}")

            ref_table = _normalize_object_name(ref_rest[:open_ref].strip())
            close_ref = _find_matching_paren(ref_rest, open_ref)
            ref_cols = _parse_column_list(ref_rest[open_ref + 1 : close_ref])
            fk_tail = ref_rest[close_ref + 1 :]

            on_delete_match = re.search(rf"\bON\s+DELETE\s+({_FK_ACTIONS})", fk_tail, re.IGNORECASE)
            on_update_match = re.search(rf"\bON\s+UPDATE\s+({_FK_ACTIONS})", fk_tail, re.IGNORECASE)

            table.foreign_keys.append(
                ForeignKey(
                    name=constraint_name or fk_index_name,
                    columns=fk_cols,
                    referenced_table=ref_table,
                    referenced_columns=ref_cols,
                    on_delete=" ".join(on_delete_match.group(1).upper().split())
                    if on_delete_match
                    else None,
                    on_update=" ".join(on_update_match.group(1).upper().split())
                    if on_update_match
                    else None,
                )
            )
            return auto_idx_counter

        # 3. UNIQUE [INDEX|KEY] [name] (...)
        uq_match = re.match(r"^UNIQUE(?:\s+(?:INDEX|KEY))?\b", working, re.IGNORECASE)
        if uq_match:
            return self._parse_index_clause(
                working[uq_match.end() :],
                table=table,
                unique=True,
                index_type="BTREE",
                fallback_name=constraint_name,
                auto_idx_counter=auto_idx_counter,
            )

        # 4. [FULLTEXT|SPATIAL] (INDEX|KEY) [name] (...)
        idx_match = re.match(
            r"^(?:(FULLTEXT|SPATIAL)\s+)?(?:INDEX|KEY)\b",
            working,
            re.IGNORECASE,
        )
        if idx_match:
            idx_type = idx_match.group(1).upper() if idx_match.group(1) else "BTREE"
            return self._parse_index_clause(
                working[idx_match.end() :],
                table=table,
                unique=False,
                index_type=idx_type,
                fallback_name=constraint_name,
                auto_idx_counter=auto_idx_counter,
            )

        # 5. CHECK (...) constraint - ignore cleanly
        if re.match(r"^CHECK\s*\(", working, re.IGNORECASE):
            return auto_idx_counter

        # 6. Column definition
        col = self._parse_column_definition(item, table)
        table.columns[col.name] = col
        if col.is_primary_key and not table.primary_key:
            table.primary_key = (col.name,)
        return auto_idx_counter

    def _parse_index_clause(
        self,
        rest: str,
        table: Table,
        unique: bool,
        index_type: str,
        fallback_name: str | None,
        auto_idx_counter: int,
    ) -> int:
        tail = rest.lstrip()
        idx_name: str | None = fallback_name

        # Optional USING BTREE|HASH before index name or column list
        using_before = re.match(r"^USING\s+(BTREE|HASH)\b", tail, re.IGNORECASE)
        if using_before:
            index_type = using_before.group(1).upper()
            tail = tail[using_before.end() :].lstrip()

        if tail and tail[0] != "(":
            idx_name, next_pos = _read_identifier(tail, 0)
            tail = tail[next_pos:].lstrip()
            using_mid = re.match(r"^USING\s+(BTREE|HASH)\b", tail, re.IGNORECASE)
            if using_mid:
                index_type = using_mid.group(1).upper()
                tail = tail[using_mid.end() :].lstrip()

        if not tail.startswith("("):
            raise DDLParseError(f"Expected column list in index definition: {rest}")

        close_idx = _find_matching_paren(tail, 0)
        cols = _parse_column_list(tail[1:close_idx])
        after_cols = tail[close_idx + 1 :]

        using_after = re.search(r"\bUSING\s+(BTREE|HASH)\b", after_cols, re.IGNORECASE)
        if using_after:
            index_type = using_after.group(1).upper()

        if not idx_name:
            auto_idx_counter += 1
            prefix = "uq" if unique else "idx"
            base_col = cols[0] if cols else str(auto_idx_counter)
            idx_name = f"{prefix}_{base_col}"
            if idx_name in table.indexes:
                idx_name = f"{idx_name}_{auto_idx_counter}"

        table.indexes[idx_name] = Index(
            name=idx_name,
            columns=cols,
            unique=unique,
            index_type=index_type,
        )
        return auto_idx_counter

    def _apply_create_index(self, stmt: str, schema: Schema) -> None:
        match = _CREATE_INDEX_RE.match(stmt)
        if not match:
            return
        modifier = match.group(1).upper() if match.group(1) else None
        idx_name = _unquote_identifier(match.group(2))
        using_pre = match.group(3).upper() if match.group(3) else None
        table_name = _normalize_object_name(match.group(4))

        open_paren = stmt.find("(", match.end() - 1)
        close_paren = _find_matching_paren(stmt, open_paren)
        cols = _parse_column_list(stmt[open_paren + 1 : close_paren])
        tail = stmt[close_paren + 1 :]
        using_post = re.search(r"\bUSING\s+(BTREE|HASH)\b", tail, re.IGNORECASE)

        unique = modifier == "UNIQUE"
        if modifier in {"FULLTEXT", "SPATIAL"}:
            index_type = modifier
        elif using_post:
            index_type = using_post.group(1).upper()
        elif using_pre:
            index_type = using_pre
        else:
            index_type = "BTREE"

        table = schema.get_table(table_name)
        if table is None:
            return
        table.indexes[idx_name] = Index(
            name=idx_name,
            columns=cols,
            unique=unique,
            index_type=index_type,
        )

    def _parse_column_definition(self, item: str, table: Table) -> Column:
        col_name, pos = _read_identifier(item, 0)
        rest = item[pos:].lstrip()
        if not rest:
            raise DDLParseError(f"Column {col_name!r} is missing a data type.")

        # Read base type word(s)
        word1_match = re.match(r"^([A-Za-z]+)", rest)
        if not word1_match:
            raise DDLParseError(f"Invalid data type for column {col_name!r}: {rest}")
        word1 = word1_match.group(1).upper()
        type_pos = word1_match.end()

        after_w1 = rest[type_pos:].lstrip()
        word2_match = re.match(r"^([A-Za-z]+)", after_w1)
        if word2_match and (word1, word2_match.group(1).upper()) in _TWO_WORD_TYPES:
            raw_base = f"{word1} {word2_match.group(1).upper()}"
            type_pos = len(rest) - len(after_w1) + word2_match.end()
        else:
            raw_base = word1

        base_type = _TYPE_ALIASES.get(raw_base, raw_base)
        length: int | None = None
        precision: int | None = None
        scale: int | None = None
        enum_values: tuple[str, ...] = ()
        type_args_str = ""

        after_type = rest[type_pos:].lstrip()
        if after_type.startswith("("):
            close_idx = _find_matching_paren(after_type, 0)
            paren_inner = after_type[1:close_idx].strip()
            rest_after_type = after_type[close_idx + 1 :].lstrip()

            if base_type in {"ENUM", "SET"}:
                enum_values = _parse_enum_values(paren_inner)
                formatted_vals = ", ".join(f"'{v}'" for v in enum_values)
                type_args_str = f"({formatted_vals})"
            else:
                num_parts = [p.strip() for p in paren_inner.split(",") if p.strip()]
                if base_type in {"DECIMAL", "FLOAT", "DOUBLE"} and len(num_parts) == 2:
                    precision = int(num_parts[0])
                    scale = int(num_parts[1])
                    type_args_str = f"({precision}, {scale})"
                elif len(num_parts) == 1 and num_parts[0].isdigit():
                    val = int(num_parts[0])
                    if base_type in {"DECIMAL"}:
                        precision = val
                        scale = 0
                    else:
                        length = val
                    type_args_str = f"({val})"
                else:
                    type_args_str = f"({paren_inner})"
        else:
            rest_after_type = after_type
            if base_type == "BOOLEAN":
                base_type = "TINYINT"
                length = 1
                type_args_str = "(1)"

        # Scan column modifiers
        tokens = _tokenize_rest(rest_after_type)
        unsigned = False
        nullable = True
        default: str | None = None
        auto_increment = False
        is_primary_key = False
        is_unique = False
        comment: str | None = None

        idx = 0
        while idx < len(tokens):
            tok = tokens[idx]
            up = tok.upper()

            if up == "UNSIGNED":
                unsigned = True
                idx += 1
            elif up in {"SIGNED", "ZEROFILL"}:
                idx += 1
            elif up == "NOT" and idx + 1 < len(tokens) and tokens[idx + 1].upper() == "NULL":
                nullable = False
                idx += 2
            elif up == "NULL":
                nullable = True
                idx += 1
            elif up == "AUTO_INCREMENT":
                auto_increment = True
                idx += 1
            elif up == "PRIMARY" and idx + 1 < len(tokens) and tokens[idx + 1].upper() == "KEY":
                is_primary_key = True
                nullable = False
                idx += 2
            elif up == "KEY":
                is_primary_key = True
                nullable = False
                idx += 1
            elif up == "UNIQUE":
                is_unique = True
                if idx + 1 < len(tokens) and tokens[idx + 1].upper() == "KEY":
                    idx += 2
                else:
                    idx += 1
            elif up == "DEFAULT" and idx + 1 < len(tokens):
                default_tok = tokens[idx + 1]
                if (
                    idx + 2 < len(tokens)
                    and default_tok.upper() == "CURRENT_TIMESTAMP"
                    and tokens[idx + 2].startswith("(")
                ):
                    default = f"{default_tok}{tokens[idx + 2]}"
                    idx += 3
                else:
                    default = default_tok
                    idx += 2
            elif up == "ON" and idx + 2 < len(tokens) and tokens[idx + 1].upper() == "UPDATE":
                idx += 3
                if idx < len(tokens) and tokens[idx].startswith("("):
                    idx += 1
            elif up == "CHARACTER" and idx + 2 < len(tokens) and tokens[idx + 1].upper() == "SET":
                idx += 3
            elif up in {"CHARSET", "COLLATE"} and idx + 1 < len(tokens):
                idx += 2
            elif up == "COMMENT" and idx + 1 < len(tokens):
                raw_comment = tokens[idx + 1]
                if raw_comment and raw_comment[0] in ("'", '"'):
                    comment, _ = _read_string_literal(raw_comment, 0)
                else:
                    comment = raw_comment
                idx += 2
            elif up == "REFERENCES" and idx + 1 < len(tokens):
                # Inline column-level REFERENCES ref_table(ref_col)
                ref_table = _normalize_object_name(tokens[idx + 1])
                ref_cols: tuple[str, ...] = ()
                idx += 2
                if idx < len(tokens) and tokens[idx].startswith("("):
                    ref_cols = _parse_column_list(tokens[idx][1:-1])
                    idx += 1
                table.foreign_keys.append(
                    ForeignKey(
                        name=None,
                        columns=(col_name,),
                        referenced_table=ref_table,
                        referenced_columns=ref_cols,
                    )
                )
            else:
                idx += 1

        display_type = f"{base_type}{type_args_str}"
        if unsigned:
            display_type = f"{display_type} UNSIGNED"

        return Column(
            name=col_name,
            data_type=display_type,
            base_type=base_type,
            length=length,
            precision=precision,
            scale=scale,
            enum_values=enum_values,
            unsigned=unsigned,
            nullable=nullable,
            default=default,
            auto_increment=auto_increment,
            is_primary_key=is_primary_key,
            is_unique=is_unique,
            comment=comment,
        )


def parse_ddl(sql: str, schema_name: str = "default", source: str | None = None) -> Schema:
    """Convenience function to parse a SQL DDL string into a ``Schema``."""
    return DDLParser().parse(sql, schema_name=schema_name, source=source)


def parse_ddl_file(file_path: str | Path, schema_name: str | None = None) -> Schema:
    """Convenience function to parse a ``.sql`` file into a ``Schema``."""
    return DDLParser().parse_file(file_path, schema_name=schema_name)
