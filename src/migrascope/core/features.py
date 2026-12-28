"""Switches that turn off one part of the analysis, to measure what each part contributes."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class Features:
    # Follow table aliases in SQL. Without it, a qualified column is treated as unqualified.
    aliases: bool = True
    # Follow imports. Without it, an imported name matches any model with that class name.
    imports: bool = True
    # Use the schema built from migrations when reading SQL.
    schema: bool = True
    # Work out what variables hold. Without it, only complete expressions have a type.
    types: bool = True
    # Look up names assigned to constants.
    constants: bool = True


ALL_FEATURES = Features()
