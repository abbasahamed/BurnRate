"""Shared FOCUS normaliser. Task 2.2 (Codex).

Maps a provider's billing frame onto :class:`~mlcost.models.CostLineItem` using the column map
and aliases in ``contracts/focus_columns.md`` (``mlcost.models.FOCUS_COLUMN_ALIASES``). Rows
missing a required column are returned as dead letters with a reason, never dropped silently.

Contract note: BUILD_PLAN section 8.3 typed this function as returning
``list[CostLineItem]``, while task 2.2 also requires a dead-letter list. Task 0.1 resolved
this by returning :class:`FocusNormaliseResult`, which carries both.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import polars as pl

from mlcost.models import CostLineItem, Source


@dataclass(frozen=True, slots=True)
class RejectedRow:
    """A source row that could not be normalised."""

    row_index: int
    reason: str
    raw: dict[str, object]


@dataclass(frozen=True, slots=True)
class FocusNormaliseResult:
    """Normalised rows plus the dead-letter list."""

    items: list[CostLineItem] = field(default_factory=list)
    rejected: list[RejectedRow] = field(default_factory=list)


def normalise_focus_frame(df: pl.DataFrame, source: Source, provider: str) -> FocusNormaliseResult:
    """Normalise a FOCUS-shaped frame into contract rows."""
    raise NotImplementedError("Task 2.2: FOCUS normaliser")
