# AuditTrailDB (Phase 1)

SQL Schema Diff, Drift Checker, and Query/Migration Risk Analyzer targeting MySQL DDL (`.sql`) files in Python 3.14.

## Project Structure

```text
.
├── main.py                       # CLI entrypoint (terminal report + JSON output)
├── pyproject.toml                # Python >=3.14 & pytest configuration
├── requirements.txt              # Minimal dependencies (pytest)
├── samples/
│   ├── v1_schema.sql             # Baseline MySQL DDL sample
│   └── v2_schema.sql             # Target MySQL DDL sample
├── src/
│   ├── models.py                 # Canonical Schema/Table/Column/Index/FK models & SchemaProvider protocol
│   ├── parser/ddl_parser.py      # MySQL DDL CREATE TABLE / CREATE INDEX parser
│   ├── diff_engine/comparator.py # SchemaComparator -> SchemaDiff
│   └── risk_rules/analyzer.py    # RiskAnalyzer (CRITICAL, WARNING, INFO)
└── tests/
    ├── test_ddl_parser.py
    ├── test_comparator.py
    ├── test_analyzer.py
    └── test_cli.py
```

## Quick Start

Run the CLI against the included sample schemas:

```bash
python3 main.py samples/v1_schema.sql samples/v2_schema.sql
```

Output pure JSON or write JSON to a file:

```bash
python3 main.py samples/v1_schema.sql samples/v2_schema.sql --format json
python3 main.py samples/v1_schema.sql samples/v2_schema.sql --json-out report.json --fail-on critical
```

Run the test suite:

```bash
pytest
```

## Phase 2 Extensibility (`INFORMATION_SCHEMA`)

`src/models.py` defines the `SchemaProvider` protocol (`load_schema() -> Schema`). In Phase 2, a live MySQL inspector (`src/inspector/information_schema.py`) can query `INFORMATION_SCHEMA.TABLES`, `COLUMNS`, `STATISTICS`, and `KEY_COLUMN_USAGE` and emit the exact same `Schema` dataclasses without modifying `SchemaComparator` or `RiskAnalyzer`.
