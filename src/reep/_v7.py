"""The public register 7 layout: register 6 plus ``corroboration_status``.

Register 7 (from release ``2026-12-18.1``) adds the trailing column
``corroboration_status`` to ``entities`` while preserving the 7-table inventory
and forward tolerance of register 6. The layout itself is ``_layouts.V7``.
"""

from __future__ import annotations

from reep._layouts import HISTORY_OUTCOMES
from reep._layouts import V7 as LAYOUT

__all__ = [
    "COLUMNS",
    "COUNT_KEYS",
    "FILES",
    "HISTORY_OUTCOMES",
    "LAYOUT",
    "SCHEMA",
    "SHIPPED_TABLES",
    "TABLES",
]

SCHEMA = LAYOUT.schema
TABLES = LAYOUT.tables
#: Known columns of each table, in order; a release may add columns after them.
COLUMNS: dict[str, list[str]] = {t: list(c) for t, c in LAYOUT.columns.items()}
FILES = LAYOUT.files
COUNT_KEYS = dict(LAYOUT.count_keys)
#: Known tables of the shipped ``reep-register.duckdb`` file.
SHIPPED_TABLES = LAYOUT.shipped_tables
