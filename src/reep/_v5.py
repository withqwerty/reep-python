"""The public register 5 layout, published inside the v4 download envelope.

Release 2026-11-23.1 keeps the ``reep-public-release/v4`` descriptor but ships a
narrower register: six identity tables, no ``matches``, ``edges`` or
``entity_search``, and a ``schema.json`` that names ``reep-public-register/5``. The
descriptor's file inventory tells the two layouts apart; ``schema.json`` then binds
the exact tables and columns before any data is read.
"""

from __future__ import annotations

from typing import Any

from reep import _v4
from reep.errors import UnsupportedReleaseError

SCHEMA = "reep-public-register/5"
TABLES = (
    "entities",
    "bridges",
    "redirects",
    "overlay_links",
    "overlay_aliases",
    "provider_aliases",
)
#: Exact columns of each table, from the release's own ``schema.json``.
COLUMNS: dict[str, list[str]] = {
    "entities": ["reep_id", "entity_type", "canonical_name", "gender", "country"],
    "bridges": ["reep_id", "provider", "namespace", "external_id", "entity_type"],
    "redirects": ["from_id", "to_id"],
    "overlay_links": ["reep_id", "qid", "entity_type"],
    "overlay_aliases": ["reep_id", "qid", "alias", "language"],
    "provider_aliases": ["reep_id", "alias", "alias_kind"],
}
METADATA_COLUMNS = ["key", "value"]
FILES = frozenset(
    [f"{t}.{ext}" for t in TABLES for ext in ("parquet", "csv.gz")]
    + [
        "reep-register.duckdb",
        "manifest.json",
        "latest.json",
        "upkeep_ledger.json",
        "site-summary.json",
        "schema.json",
        "LICENSE.txt",
    ]
)
COUNT_KEYS = {
    "entities": "entity_count",
    "bridges": "bridge_count",
    "redirects": "redirect_count",
    "overlay_links": "overlay_link_count",
    "overlay_aliases": "overlay_alias_count",
    "provider_aliases": "provider_alias_count",
}
#: Tables of the shipped ``reep-register.duckdb`` file.
SHIPPED_TABLES = frozenset(TABLES) | {"release_metadata"}

# Columns the SDK reads that this layout does not publish; they stay NULL.
_ADDITIONS = {
    "entities": ", canonical_name AS label, NULL::VARCHAR AS status, "
    "NULL::VARCHAR AS corroboration_grade, NULL::VARCHAR AS corroboration_count, "
    "NULL::VARCHAR AS source_tier_band",
    "bridges": ", NULL::VARCHAR AS rung, NULL::VARCHAR AS upstream_status",
    "redirects": ", NULL::VARCHAR AS reason",
    "overlay_aliases": ", alias AS name",
}


def schema_document(raw: bytes, ref: dict[str, Any]) -> None:
    """Bind ``schema.json`` to its descriptor entry and require the exact layout.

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
    if document["schema_version"] != SCHEMA:
        raise UnsupportedReleaseError(
            f"The release register schema {document['schema_version']!r} is not "
            "supported by this version of reep.",
            hint="Upgrade the reep package: pip install --upgrade reep",
        )
    expected = {**COLUMNS, "release_metadata": METADATA_COLUMNS}
    tables = _v4.exact(document["tables"], set(expected), "register schema tables")
    for table, columns in tables.items():
        _v4.need(isinstance(columns, list), f"{table} schema columns")
        names = []
        for column in columns:
            entry = _v4.exact(column, {"name", "type"}, f"{table} schema column")
            _v4.need(entry["type"] == "VARCHAR", f"{table} column type")
            names.append(entry["name"])
        _v4.need(names == expected[table], f"{table} schema columns")


def validate_columns(table: str, columns: list[str]) -> None:
    """Reject a table whose columns differ from the register 5 layout."""
    expected = METADATA_COLUMNS if table == "release_metadata" else COLUMNS.get(table)
    if expected is None or columns != expected:
        raise UnsupportedReleaseError(f"Unsupported register 5 {table} column layout.")


def projection(table: str, relation: str) -> str:
    """Expose the SDK's columns, keeping the ones this layout omits NULL."""
    # relation is a fixed SELECT/quoted catalogue name supplied by the store owner.
    return f"SELECT *{_ADDITIONS.get(table, '')} FROM {relation}"  # noqa: S608
