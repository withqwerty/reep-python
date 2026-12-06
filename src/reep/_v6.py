"""The public register 6 layout: register 5 plus ``id_history``.

Register 6 adds one table, ``id_history(reep_id, outcome, successor_id,
effective_date)``: what happened to a Reep ID that a release published. It merged
into another ID, it was split (some of its provider IDs now belong to a new ID), or
it was retired (withdrawn, no survivor), with the UTC day of the fact.

The reader is forward tolerant: a register 6 release may add tables, and add
columns after the known ones, without breaking an installed SDK. The layout itself
is ``_layouts.V6``; this module names its parts.
"""

from __future__ import annotations

from reep._layouts import HISTORY_OUTCOMES
from reep._layouts import V6 as LAYOUT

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
