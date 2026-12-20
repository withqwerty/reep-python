"""The versioned public register layouts published inside the v4 download envelope.

From release 2026-11-23.1 the ``reep-public-release/v4`` descriptor carries a
register whose ``schema.json`` names a ``reep-public-register/<n>`` version. The
descriptor's file inventory tells the layouts apart; ``schema.json`` then binds the
tables and columns before any data is read.

Register 5 is read exactly. From register 6 on the reader is forward tolerant: a
release may add tables, and add columns after the known ones, without breaking an
installed SDK. A removed, renamed or reordered known column, a known column retyped
in ``schema.json``, a missing known table, or another ``schema_version`` is still
refused.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from reep import _v4
from reep.errors import UnsupportedReleaseError

if TYPE_CHECKING:
    from collections.abc import Mapping

    import duckdb

__all__ = [
    "HISTORY_OUTCOMES",
    "LAYOUTS",
    "V5",
    "V6",
    "V7",
    "RegisterLayout",
    "check_history",
    "for_inventory",
    "get",
    "resolve_schema_document",
]

METADATA_COLUMNS: tuple[str, ...] = ("key", "value")
#: Files that every register layout ships besides its tables.
_DOCUMENTS = frozenset(
    {
        "reep-register.duckdb",
        "manifest.json",
        "latest.json",
        "upkeep_ledger.json",
        "site-summary.json",
        "schema.json",
        "LICENSE.txt",
    }
)
_TABLE_FILE = re.compile(r"([a-z][a-z0-9_]{0,62})\.(parquet|csv\.gz)\Z")
_UPGRADE_HINT = "Upgrade the reep package: pip install --upgrade reep"

#: The outcomes that ``id_history`` publishes (register 6 on).
HISTORY_OUTCOMES = frozenset({"merged", "split", "retired"})


@dataclass(frozen=True)
class RegisterLayout:
    """One ``reep-public-register/<n>`` layout.

    Attributes:
        schema: The ``schema_version`` that ``schema.json`` names.
        label: A short name for messages, for example ``"register 5"``.
        columns: The known columns of each table, in order.
        count_keys: The producer manifest's row-count key of each table.
        additions: SQL that adds the SDK's columns that the layout omits.
        tolerant: Accept added tables and added trailing columns.
    """

    schema: str
    label: str
    columns: Mapping[str, tuple[str, ...]]
    count_keys: Mapping[str, str]
    additions: Mapping[str, str] = field(default_factory=dict[str, str])
    tolerant: bool = False

    @property
    def tables(self) -> tuple[str, ...]:
        """Return the known tables, in the layout's order."""
        return tuple(self.columns)

    @property
    def files(self) -> frozenset[str]:
        """Return the known file inventory."""
        return (
            frozenset(
                [f"{t}.{ext}" for t in self.tables for ext in ("parquet", "csv.gz")]
            )
            | _DOCUMENTS
        )

    @property
    def shipped_tables(self) -> frozenset[str]:
        """Return the known tables of the shipped ``reep-register.duckdb`` file."""
        return frozenset(self.tables) | {"release_metadata"}

    @property
    def has_history(self) -> bool:
        """Whether the layout publishes ``id_history``."""
        return "id_history" in self.columns

    def accepts_inventory(self, files: frozenset[str]) -> bool:
        """Return whether a descriptor's file inventory is this layout's."""
        if files == self.files:
            return True
        if not self.tolerant or not files > self.files:
            return False
        added: dict[str, set[str]] = {}
        for name in files - self.files:
            match = _TABLE_FILE.match(name)
            if match is None or match.group(1) in self.columns:
                return False
            added.setdefault(match.group(1), set()).add(match.group(2))
        # An added table ships both formats, as every known table does.
        return all(formats == {"parquet", "csv.gz"} for formats in added.values())

    def accepts_shipped(self, tables: set[str]) -> bool:
        """Return whether a shipped DuckDB file's table inventory is this layout's."""
        if self.tolerant:
            return tables >= self.shipped_tables
        return tables == self.shipped_tables

    def schema_document(self, raw: bytes, ref: dict[str, Any]) -> None:
        """Bind ``schema.json`` to its descriptor entry and check the layout.

        Args:
            raw: The bytes of ``schema.json``.
            ref: Its descriptor entry (``key``, ``sha256``, ``bytes``).

        Raises:
            ChecksumMismatchError: If the bytes differ from the descriptor.
            UnsupportedReleaseError: If the schema names another layout or differs
                from the tables and columns this version of reep reads.
        """
        _v4.bound_bytes(raw, ref, "schema.json")
        value = _v4.loads(raw, "schema.json")
        document = _v4.exact(value, {"schema_version", "tables"}, "register schema")
        if document["schema_version"] != self.schema:
            raise UnsupportedReleaseError(
                f"The release register schema {document['schema_version']!r} is not "
                "supported by this version of reep.",
                hint=_UPGRADE_HINT,
            )
        expected = {**self.columns, "release_metadata": METADATA_COLUMNS}
        tables = document["tables"]
        if self.tolerant:
            _v4.need(isinstance(tables, dict), "register schema tables")
            _v4.need(set(expected) <= set(tables), "register schema tables")
        else:
            tables = _v4.exact(tables, set(expected), "register schema tables")
        for table, columns in tables.items():
            _v4.need(isinstance(table, str) and table != "", "register schema table")
            _v4.need(isinstance(columns, list), f"{table} schema columns")
            names: list[str] = []
            types: list[object] = []
            for column in columns:
                entry = _v4.exact(column, {"name", "type"}, f"{table} schema column")
                _v4.need(
                    isinstance(entry["name"], str) and entry["name"] != "",
                    f"{table} schema column",
                )
                names.append(entry["name"])
                types.append(entry["type"])
            _v4.need(len(set(names)) == len(names), f"{table} schema columns")
            known = expected.get(table)
            if known is None:
                continue  # an added table: read nothing from it
            width = len(known)
            fits = (
                names[:width] == list(known) if self.tolerant else names == list(known)
            )
            _v4.need(fits and len(names) >= width, f"{table} schema columns")
            _v4.need(all(t == "VARCHAR" for t in types[:width]), f"{table} column type")

    def validate_columns(self, table: str, columns: list[str]) -> None:
        """Reject a table whose known columns differ from the layout."""
        expected = (
            METADATA_COLUMNS if table == "release_metadata" else self.columns.get(table)
        )
        ok = expected is not None and (
            tuple(columns[: len(expected)]) == expected
            if self.tolerant
            else tuple(columns) == expected
        )
        if not ok:
            raise UnsupportedReleaseError(
                f"Unsupported {self.label} {table} column layout."
            )

    def projection(self, table: str, relation: str) -> str:
        """Expose the known columns and the SDK's columns that the layout omits."""
        known = ", ".join(f'"{c}"' for c in self.columns[table])
        # relation is a fixed SELECT/quoted catalogue name supplied by the store
        # owner; the column names are this module's constants.
        return f"SELECT {known}{self.additions.get(table, '')} FROM {relation}"  # noqa: S608


_V5_COLUMNS: dict[str, tuple[str, ...]] = {
    "entities": ("reep_id", "entity_type", "canonical_name", "gender", "country"),
    "bridges": ("reep_id", "provider", "namespace", "external_id", "entity_type"),
    "redirects": ("from_id", "to_id"),
    "overlay_links": ("reep_id", "qid", "entity_type"),
    "overlay_aliases": ("reep_id", "qid", "alias", "language"),
    "provider_aliases": ("reep_id", "alias", "alias_kind"),
}
_V5_COUNT_KEYS = {
    "entities": "entity_count",
    "bridges": "bridge_count",
    "redirects": "redirect_count",
    "overlay_links": "overlay_link_count",
    "overlay_aliases": "overlay_alias_count",
    "provider_aliases": "provider_alias_count",
}
# Columns the SDK reads that these layouts do not publish; they stay NULL.
_ADDITIONS = {
    "entities": ", canonical_name AS label, NULL::VARCHAR AS status, "
    "NULL::VARCHAR AS corroboration_grade, NULL::VARCHAR AS corroboration_count, "
    "NULL::VARCHAR AS source_tier_band",
    "bridges": ", NULL::VARCHAR AS rung, NULL::VARCHAR AS upstream_status",
    "redirects": ", NULL::VARCHAR AS reason",
    "overlay_aliases": ", alias AS name",
}

#: Register 5: release 2026-11-23.1 on. Six identity tables, read exactly.
V5 = RegisterLayout(
    schema="reep-public-register/5",
    label="register 5",
    columns=_V5_COLUMNS,
    count_keys=_V5_COUNT_KEYS,
    additions=_ADDITIONS,
)

#: Register 6: register 5 plus ``id_history``, read with forward tolerance.
V6 = RegisterLayout(
    schema="reep-public-register/6",
    label="register 6",
    columns={
        **_V5_COLUMNS,
        "id_history": ("reep_id", "outcome", "successor_id", "effective_date"),
    },
    count_keys={**_V5_COUNT_KEYS, "id_history": "id_history_count"},
    additions=_ADDITIONS,
    tolerant=True,
)

#: Register 7: register 6 plus ``corroboration_status`` on ``entities`` (2026-12-18.1).
V7 = RegisterLayout(
    schema="reep-public-register/7",
    label="register 7",
    columns={
        **_V5_COLUMNS,
        "entities": (*_V5_COLUMNS["entities"], "corroboration_status"),
        "id_history": ("reep_id", "outcome", "successor_id", "effective_date"),
    },
    count_keys={**_V5_COUNT_KEYS, "id_history": "id_history_count"},
    additions=_ADDITIONS,
    tolerant=True,
)

#: Every register layout, by ``schema_version``.
LAYOUTS: dict[str, RegisterLayout] = {V5.schema: V5, V6.schema: V6, V7.schema: V7}


def get(schema_version: str | None) -> RegisterLayout | None:
    """Return the register layout that a schema version names, if any."""
    return LAYOUTS.get(schema_version) if schema_version else None


def resolve_schema_document(
    raw: bytes,
    ref: dict[str, Any],
    inventory: frozenset[str] | None = None,
) -> RegisterLayout:
    """Bind ``schema.json`` to its descriptor entry and resolve its layout.

    Unlike :meth:`RegisterLayout.schema_document`, this dispatches on the
    ``schema_version`` inside ``schema.json`` so layouts that share a file
    inventory (such as register 6 and register 7) resolve cleanly.
    """
    _v4.bound_bytes(raw, ref, "schema.json")
    value = _v4.loads(raw, "schema.json")
    document = _v4.exact(value, {"schema_version", "tables"}, "register schema")
    schema_version = document["schema_version"]
    layout = LAYOUTS.get(schema_version) if isinstance(schema_version, str) else None
    if layout is None:
        raise UnsupportedReleaseError(
            f"The release register schema {schema_version!r} is not "
            "supported by this version of reep.",
            hint=_UPGRADE_HINT,
        )
    if inventory is not None and not layout.accepts_inventory(inventory):
        raise UnsupportedReleaseError(
            f"The release file inventory does not match {layout.label}.",
            hint=_UPGRADE_HINT,
        )
    layout.schema_document(raw, ref)
    return layout


def for_inventory(files: frozenset[str]) -> RegisterLayout | None:
    """Return the register layout of a descriptor's file inventory, if any."""
    for layout in LAYOUTS.values():
        if layout.accepts_inventory(files):
            return layout
    return None


def check_history(con: duckdb.DuckDBPyConnection) -> None:
    """Check the ``id_history`` rows that the SDK relies on.

    Args:
        con: An open connection with an ``id_history`` table or view.

    Raises:
        UnsupportedReleaseError: If a row has an unknown outcome, an empty ID, a
            successor that does not fit its outcome, a malformed date, or repeats
            another row's key.
    """
    outcomes = ", ".join(f"'{o}'" for o in sorted(HISTORY_OUTCOMES))
    checks = {
        "an unknown outcome": (
            # outcomes is built from this module's constant.
            f"SELECT count(*) FROM id_history WHERE outcome IS NULL "  # noqa: S608
            f"OR outcome NOT IN ({outcomes})"
        ),
        "an empty ID": (
            "SELECT count(*) FROM id_history WHERE reep_id IS NULL OR reep_id=''"
        ),
        "a successor that does not fit its outcome": (
            "SELECT count(*) FROM id_history WHERE (outcome='retired') <> "
            "(successor_id IS NULL OR successor_id='')"
        ),
        "a malformed date": (
            "SELECT count(*) FROM id_history WHERE effective_date IS NULL OR NOT "
            "regexp_full_match(effective_date, '[0-9]{4}-[0-9]{2}-[0-9]{2}') OR "
            "try_strptime(effective_date, '%Y-%m-%d') IS NULL"
        ),
        "a repeated key": (
            "SELECT count(*) FROM (SELECT reep_id, outcome, "
            "coalesce(successor_id, '') FROM id_history GROUP BY ALL "
            "HAVING count(*)<>1)"
        ),
    }
    import duckdb

    for label, sql in checks.items():
        try:
            row = con.execute(sql).fetchone()
        except duckdb.Error as exc:
            raise UnsupportedReleaseError(
                f"Invalid register id_history content: {label}.",
                hint="The file may be damaged. Delete it and download it again.",
            ) from exc
        if row is None or int(row[0]):
            raise UnsupportedReleaseError(
                f"Invalid register id_history content: {label}.",
                hint="The file may be damaged. Delete it and download it again.",
            )
