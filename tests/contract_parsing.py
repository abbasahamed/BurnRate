"""Small parsers for the files in contracts/, shared by the contract tests."""

from __future__ import annotations

import re
from dataclasses import dataclass

from factories import contract_text


@dataclass(frozen=True)
class Column:
    name: str
    sql_type: str


def schema_tables() -> dict[str, list[Column]]:
    """Map table name -> columns, parsed from contracts/schema.sql."""
    sql = contract_text("schema.sql")
    tables: dict[str, list[Column]] = {}
    for match in re.finditer(
        r"CREATE TABLE IF NOT EXISTS (\w+) \((.*?)\n\);", sql, flags=re.DOTALL
    ):
        name, body = match.group(1), match.group(2)
        columns = []
        for line in body.splitlines():
            col = re.match(r"^ {4}([a-z_]+) +([A-Z][A-Z0-9_]*(?:\(\d+(?:,\d+)?\))?(?:\[\])?)", line)
            if col:
                columns.append(Column(col.group(1), col.group(2)))
        tables[name] = columns
    return tables


def schema_views() -> list[str]:
    return re.findall(r"CREATE OR REPLACE VIEW (\w+) AS", contract_text("schema.sql"))


def schema_in_checks() -> dict[str, set[str]]:
    """Map constraint name -> allowed values for every ``CHECK (col IN (...))`` constraint."""
    sql = contract_text("schema.sql")
    checks: dict[str, set[str]] = {}
    pattern = r"CONSTRAINT (\w+)\s+CHECK \(\w+ IN \(([^)]*)\)\)"
    for match in re.finditer(pattern, sql, flags=re.DOTALL):
        checks[match.group(1)] = set(re.findall(r"'([^']*)'", match.group(2)))
    return checks


def schema_regex_literals() -> list[str]:
    """Every regex literal used with ``~`` in the schema."""
    return re.findall(r"~ '([^']+)'", contract_text("schema.sql"))


def markdown_table(file_name: str, marker: str) -> list[list[str]]:
    """Rows (cells stripped) of the table between ``<!-- contract-table:<marker> -->`` tags."""
    text = contract_text(file_name)
    block = re.search(
        rf"<!-- contract-table:{marker} -->\n(.*?)\n<!-- /contract-table:{marker} -->",
        text,
        flags=re.DOTALL,
    )
    assert block, f"contract table {marker!r} not found in {file_name}"
    lines = [line for line in block.group(1).splitlines() if line.startswith("|")]
    rows = [[cell.strip() for cell in line.strip("|").split("|")] for line in lines]
    return rows[2:]  # skip header and separator


def markdown_value(file_name: str, marker: str) -> str:
    """The fenced value between ``<!-- contract-value:<marker> -->`` tags."""
    text = contract_text(file_name)
    block = re.search(
        rf"<!-- contract-value:{marker} -->\n```\n(.*?)\n```\n<!-- /contract-value:{marker} -->",
        text,
        flags=re.DOTALL,
    )
    assert block, f"contract value {marker!r} not found in {file_name}"
    return block.group(1).strip()


def backticked(cell: str) -> list[str]:
    """All `code` spans in a markdown cell."""
    return re.findall(r"`([^`]+)`", cell)
