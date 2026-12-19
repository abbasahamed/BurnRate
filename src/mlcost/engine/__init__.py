"""Reconciliation and allocation engine (BUILD_PLAN section 9).

Every function here is pure (DataFrames in, contract models out) so property tests can drive
it directly. Any change must keep the conservation invariant of ``contracts/metrics.md`` true.
"""
