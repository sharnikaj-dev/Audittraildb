"""CLI entrypoint for AuditTrailDB (Phase 1: MySQL DDL Diff & Risk Analyzer)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Sequence

from src.diff_engine.comparator import SchemaComparator, SchemaDiff
from src.parser.ddl_parser import DDLParseError, DDLParser
from src.risk_rules.analyzer import RiskAnalyzer, RiskReport, RiskSeverity


def build_payload(
    diff: SchemaDiff,
    report: RiskReport,
    baseline_table_count: int,
    target_table_count: int,
) -> dict[str, Any]:
    """Build the unified JSON-serializable output payload."""
    return {
        "tool": "AuditTrailDB",
        "version": "0.1.0",
        "schemas": {
            "baseline": {
                "name": diff.baseline_name,
                "source": diff.baseline_source,
                "table_count": baseline_table_count,
            },
            "target": {
                "name": diff.target_name,
                "source": diff.target_source,
                "table_count": target_table_count,
            },
        },
        "diff": diff.to_dict(),
        "risk_report": report.to_dict(),
    }


def format_terminal_report(
    diff: SchemaDiff,
    report: RiskReport,
    baseline_table_count: int,
    target_table_count: int,
) -> str:
    """Render a clean, structured terminal report."""
    lines: list[str] = []
    sep = "=" * 72
    sub_sep = "-" * 72

    lines.append(sep)
    lines.append("AuditTrailDB :: Schema Diff & Migration Risk Report")
    lines.append(sep)
    lines.append(f"Baseline : {diff.baseline_source or diff.baseline_name} ({baseline_table_count} tables)")
    lines.append(f"Target   : {diff.target_source or diff.target_name} ({target_table_count} tables)")

    counts = diff.summary_counts()
    sev_counts = report.counts_by_severity()

    lines.append("")
    lines.append("DIFF SUMMARY")
    lines.append(sub_sep)
    if not diff.has_changes:
        lines.append("No schema differences detected.")
    else:
        lines.append(
            f"Tables  : +{counts['added_tables']} added | "
            f"-{counts['dropped_tables']} dropped | "
            f"~{counts['modified_tables']} modified"
        )
        lines.append(
            f"Columns : +{counts['added_columns']} added | "
            f"-{counts['dropped_columns']} dropped | "
            f"~{counts['modified_columns']} modified"
        )
        lines.append(
            f"Indexes : +{counts['added_indexes']} added | "
            f"-{counts['dropped_indexes']} dropped | "
            f"~{counts['modified_indexes']} modified"
        )
        lines.append(
            f"FKs     : +{counts['added_foreign_keys']} added | "
            f"-{counts['dropped_foreign_keys']} dropped"
        )

    if diff.added_tables:
        lines.append("")
        lines.append("  [+] Added Tables:")
        for tbl in diff.added_tables:
            lines.append(f"      - {tbl.name} ({len(tbl.columns)} columns)")

    if diff.dropped_tables:
        lines.append("")
        lines.append("  [-] Dropped Tables:")
        for tbl in diff.dropped_tables:
            lines.append(f"      - {tbl.name} ({len(tbl.columns)} columns)")

    if diff.table_diffs:
        lines.append("")
        lines.append("  [~] Modified Tables:")
        for td in diff.table_diffs:
            lines.append(f"      * {td.table_name}")
            for col in td.added_columns:
                null_str = "NULL" if col.nullable else "NOT NULL"
                lines.append(f"          + column {col.name} {col.data_type} {null_str}")
            for col in td.dropped_columns:
                lines.append(f"          - column {col.name} {col.data_type}")
            for ch in td.modified_columns:
                parts: list[str] = []
                if ch.type_changed:
                    parts.append(f"type: {ch.baseline.data_type} -> {ch.target.data_type}")
                if ch.nullability_changed:
                    b_n = "NULL" if ch.baseline.nullable else "NOT NULL"
                    t_n = "NULL" if ch.target.nullable else "NOT NULL"
                    parts.append(f"nullability: {b_n} -> {t_n}")
                if ch.default_changed:
                    parts.append(f"default: {ch.baseline.default!r} -> {ch.target.default!r}")
                lines.append(f"          ~ column {ch.column_name} ({'; '.join(parts)})")
            for idx in td.added_indexes:
                kind = "UNIQUE INDEX" if idx.unique else "INDEX"
                lines.append(f"          + {kind} {idx.name} ({', '.join(idx.columns)})")
            for idx in td.dropped_indexes:
                kind = "UNIQUE INDEX" if idx.unique else "INDEX"
                lines.append(f"          - {kind} {idx.name} ({', '.join(idx.columns)})")
            for idx_ch in td.modified_indexes:
                lines.append(
                    f"          ~ INDEX {idx_ch.index_name}: "
                    f"({', '.join(idx_ch.baseline.columns)}) -> ({', '.join(idx_ch.target.columns)})"
                )
            for fk in td.added_foreign_keys:
                lines.append(
                    f"          + FK {fk.display_name()} ({', '.join(fk.columns)}) "
                    f"-> {fk.referenced_table}({', '.join(fk.referenced_columns)})"
                )
            for fk in td.dropped_foreign_keys:
                lines.append(
                    f"          - FK {fk.display_name()} ({', '.join(fk.columns)}) "
                    f"-> {fk.referenced_table}({', '.join(fk.referenced_columns)})"
                )

    lines.append("")
    lines.append(
        f"RISK ANALYSIS ({sev_counts['CRITICAL']} CRITICAL | "
        f"{sev_counts['WARNING']} WARNING | {sev_counts['INFO']} INFO)"
    )
    lines.append(sub_sep)

    sorted_findings = report.sorted_findings()
    if not sorted_findings:
        lines.append("No risk findings reported.")
    else:
        for finding in sorted_findings:
            target_ref = (
                f"{finding.table_name}.{finding.object_name}"
                if finding.object_name
                else finding.table_name
            )
            lines.append(f"[{finding.severity.value}] {finding.rule_id} :: {target_ref}")
            lines.append(f"    Detail : {finding.message}")
            lines.append(f"    Action : {finding.recommendation}")

    lines.append(sep)
    return "\n".join(lines)


def _determine_exit_code(report: RiskReport, fail_on: str) -> int:
    if fail_on == "critical" and report.has_critical:
        return 2
    if fail_on == "warning" and (report.has_critical or report.has_warnings):
        return 1
    return 0


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="audittraildb",
        description="AuditTrailDB: Compare two MySQL DDL (.sql) files and report schema drift & migration risks.",
    )
    parser.add_argument("baseline", type=Path, help="Path to baseline .sql schema file")
    parser.add_argument("target", type=Path, help="Path to target .sql schema file")
    parser.add_argument(
        "--format",
        choices=("both", "text", "json"),
        default="both",
        help="Output format (default: both structured terminal report and JSON output).",
    )
    parser.add_argument(
        "--json-out",
        type=Path,
        default=None,
        help="Optional file path to write the JSON report.",
    )
    parser.add_argument(
        "--fail-on",
        choices=("none", "warning", "critical"),
        default="none",
        help="Exit non-zero if findings meet/exceed the given severity (default: none).",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    ddl_parser = DDLParser()

    try:
        baseline_schema = ddl_parser.parse_file(args.baseline)
        target_schema = ddl_parser.parse_file(args.target)
    except (FileNotFoundError, DDLParseError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    comparator = SchemaComparator()
    diff = comparator.compare(baseline_schema, target_schema)

    analyzer = RiskAnalyzer()
    report = analyzer.analyze(diff, target_schema=target_schema)

    payload = build_payload(
        diff=diff,
        report=report,
        baseline_table_count=len(baseline_schema.tables),
        target_table_count=len(target_schema.tables),
    )
    json_text = json.dumps(payload, indent=2)

    if args.json_out is not None:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(json_text + "\n", encoding="utf-8")

    if args.format == "text":
        print(
            format_terminal_report(
                diff,
                report,
                len(baseline_schema.tables),
                len(target_schema.tables),
            )
        )
    elif args.format == "json":
        print(json_text)
    else:
        print(
            format_terminal_report(
                diff,
                report,
                len(baseline_schema.tables),
                len(target_schema.tables),
            )
        )
        print("\nJSON OUTPUT")
        print("-" * 72)
        print(json_text)

    return _determine_exit_code(report, args.fail_on)


if __name__ == "__main__":
    sys.exit(main())
