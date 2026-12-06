"""The public register 5 layout, published inside the v4 download envelope.

Release 2026-11-23.1 keeps the ``reep-public-release/v4`` descriptor but ships a
narrower register: six identity tables, no ``matches``, ``edges`` or
``entity_search``, and a ``schema.json`` that names ``reep-public-register/5``. The
descriptor's file inventory tells the two layouts apart; ``schema.json`` then binds
the exact tables and columns before any data is read. The layout itself is
``_layouts.V5``; this module keeps its names.
"""

from __future__ import annotations

from reep._layouts import METADATA_COLUMNS as _METADATA
from reep._layouts import V5 as LAYOUT

SCHEMA = LAYOUT.schema
TABLES = LAYOUT.tables
#: Exact columns of each table, from the release's own ``schema.json``.
COLUMNS: dict[str, list[str]] = {t: list(c) for t, c in LAYOUT.columns.items()}
METADATA_COLUMNS = list(_METADATA)
FILES = LAYOUT.files
COUNT_KEYS = dict(LAYOUT.count_keys)
#: Tables of the shipped ``reep-register.duckdb`` file.
SHIPPED_TABLES = LAYOUT.shipped_tables

schema_document = LAYOUT.schema_document
validate_columns = LAYOUT.validate_columns
projection = LAYOUT.projection
