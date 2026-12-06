"""A register 6 bucket: the register 5 fixture plus ``id_history``.

No register 6 release exists yet. The bytes follow the T19 contract: register 5's
tables and a fourth-VARCHAR-column ``id_history`` table, a ``schema.json`` that
names ``reep-public-register/6``, and an ``id_history_count`` in the producer
manifest. Options add a table or a trailing column that this SDK does not know,
as a later register 6 release may.
"""

from __future__ import annotations

import json
from pathlib import Path

import duckdb

from reep import _layouts
from tests.support.v4_release import encode
from tests.support.v5_release import OLD, REAL_SCHEMA, V5Bucket

STAMP = "2026-12-07.1"
TEAM = "rt8df038ffeaed40"
OTHER_TEAM = "rt971db2320f2d4e"
RETIRED = "rt0000000000dead"

#: The history the fixture publishes: one merge, one split, one retirement.
HISTORY = [
    (OLD, "merged", TEAM, "2026-11-30"),
    (TEAM, "split", OTHER_TEAM, "2026-12-01"),
    (RETIRED, "retired", None, "2026-12-02"),
]

ADDED_TABLE = "provider_id_history"


class V6Bucket(V5Bucket):
    layout = _layouts.V6

    def __init__(
        self,
        root: Path,
        *,
        history: list[tuple[str, str, str | None, str]] | None = None,
        added_table: bool = False,
        added_column: bool = False,
    ) -> None:
        self.history = HISTORY if history is None else history
        self.added_table = added_table
        self.added_column = added_column
        super().__init__(root, redirect_to=TEAM)
        self.rebuild(STAMP)

    def table_names(self) -> list[str]:
        return [*self.layout.tables, *([ADDED_TABLE] if self.added_table else [])]

    def _narrow(self, redirect_to: str | None) -> None:
        super()._narrow(redirect_to)
        self._write_table(
            "id_history",
            "SELECT * FROM (VALUES "
            + ", ".join(
                "(" + ", ".join("NULL" if v is None else f"'{v}'" for v in row) + ")"
                for row in self.history
            )
            + ") t(reep_id, outcome, successor_id, effective_date)"
            if self.history
            else "SELECT NULL::VARCHAR AS reep_id, NULL::VARCHAR AS outcome, "
            "NULL::VARCHAR AS successor_id, NULL::VARCHAR AS effective_date "
            "WHERE false",
        )
        schema = json.loads(REAL_SCHEMA.read_bytes())
        schema["schema_version"] = self.layout.schema
        tables = schema["tables"]
        tables["id_history"] = [
            {"name": c, "type": "VARCHAR"} for c in self.layout.columns["id_history"]
        ]
        if self.added_column:
            source = self.root / "bridges.csv.gz"
            self._write_table(
                "bridges",
                f"SELECT *, 'later' AS upstream_note FROM read_csv('{source}', "
                "header = true, all_varchar = true)",
            )
            tables["bridges"].append({"name": "upstream_note", "type": "VARCHAR"})
        if self.added_table:
            self._write_table(
                ADDED_TABLE,
                f"SELECT '{TEAM}' AS reep_id, 'retired' AS outcome, 7 AS n",
            )
            tables[ADDED_TABLE] = [
                {"name": "reep_id", "type": "VARCHAR"},
                {"name": "outcome", "type": "VARCHAR"},
                {"name": "n", "type": "INTEGER"},
            ]
        (self.root / "schema.json").write_bytes(encode(schema))

    def _write_table(self, table: str, query: str) -> None:
        with duckdb.connect(":memory:") as con:
            con.execute(f"CREATE TABLE t AS {query}")
            con.execute(
                f"COPY t TO '{self.root / f'{table}.parquet'}' (FORMAT PARQUET)"
            )
            con.execute(
                f"COPY t TO '{self.root / f'{table}.csv.gz'}' "
                "(FORMAT CSV, HEADER, COMPRESSION GZIP)"
            )
