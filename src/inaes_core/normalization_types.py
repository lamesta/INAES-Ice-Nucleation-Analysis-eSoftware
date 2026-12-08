"""Normalization types: a fixed grouping of the RAW normalization methods.

Every type has exactly one unit, so all methods of a type can share a plot axis.
A table that mixes several types (e.g. soil and air samples on one plate) is
viewed one type at a time; the type of a row comes from its
``normalization_method`` column.

Pure functions, no Qt.
"""

from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd

# (key, label, methods) in display order.
NORMALIZATION_TYPES: list[tuple[str, str, list[str]]] = [
    ("soil", "Soil / sediment", ["mass_extraction_nm"]),
    ("suspension", "Suspension (known mass concentration)", ["mass_concentration_nm"]),
    ("water", "Water / liquid", ["liquid_volume"]),
    ("air", "Air", ["air_washoff", "air_drop_on"]),
    ("surface", "Surface area", ["surface_area_direct", "surface_area_bet_from_mass"]),
    ("cells", "Cells", ["cell_concentration"]),
    ("fungal", "Fungal biomass", ["fungal_biomass_nm"]),
    ("protein", "Proteins", ["protein_molecules_nn"]),
    ("custom", "Custom dose", ["custom_dose"]),
]

METHOD_SHORT_LABELS: dict[str, str] = {
    "mass_extraction_nm": "Mass extraction",
    "mass_concentration_nm": "Mass concentration",
    "liquid_volume": "Liquid volume",
    "air_washoff": "Filter wash-off",
    "air_drop_on": "Filter drop-on",
    "surface_area_direct": "Direct area per drop",
    "surface_area_bet_from_mass": "BET area from mass",
    "cell_concentration": "Cell concentration",
    "fungal_biomass_nm": "Fungal biomass",
    "protein_molecules_nn": "Protein molecules",
    "custom_dose": "Custom dose",
}

TYPE_LABELS: dict[str, str] = {k: lbl for k, lbl, _m in NORMALIZATION_TYPES}
METHOD_TO_TYPE: dict[str, str] = {m: k for k, _lbl, ms in NORMALIZATION_TYPES for m in ms}

METHOD_COLUMN = "normalization_method"


def type_of_method(method: Any) -> str | None:
    return METHOD_TO_TYPE.get(str(method or "").strip())


def methods_of_type(type_key: str) -> list[str]:
    for k, _lbl, ms in NORMALIZATION_TYPES:
        if k == type_key:
            return list(ms)
    return []


def row_types(df: pd.DataFrame) -> pd.Series | None:
    """Normalization type per row, or None when the table has no method column."""
    if not isinstance(df, pd.DataFrame) or METHOD_COLUMN not in df.columns:
        return None
    return df[METHOD_COLUMN].map(type_of_method)


def _is_control(df: pd.DataFrame) -> pd.Series:
    if "Control" not in df.columns:
        return pd.Series(False, index=df.index)
    return df["Control"].astype(str).str.strip().str.lower().isin({"yes", "true", "1", "y"})


def normalization_types_in(df: pd.DataFrame) -> list[str]:
    """Types present among the non-control rows, in display order."""
    t = row_types(df)
    if t is None:
        return []
    present = set(t[~_is_control(df)].dropna().astype(str))
    return [k for k, _lbl, _ms in NORMALIZATION_TYPES if k in present]


def methods_present(df: pd.DataFrame, type_key: str) -> dict[str, int]:
    """Number of non-control samples per method of one type."""
    t = row_types(df)
    if t is None:
        return {}
    mask = (t == type_key) & ~_is_control(df)
    sub = df.loc[mask]
    key = "Sample.name" if "Sample.name" in sub.columns else "Sample"
    out: dict[str, int] = {}
    for m, g in sub.groupby(METHOD_COLUMN, sort=False):
        out[str(m)] = int(g[key].nunique()) if key in g.columns else int(len(g))
    return out


def filter_by_normalization_type(df: pd.DataFrame, type_key: str) -> pd.DataFrame:
    """Rows of one normalization type.

    Controls are kept in every view (their frozen fraction is unitless and is
    needed for comparison), but a control whose nm was computed with another
    type gets nm = NaN, because its value is in a different unit.
    """
    t = row_types(df)
    if t is None:
        return df
    ctrl = _is_control(df)
    keep = (t == type_key) | ctrl
    out = df.loc[keep].copy()
    foreign_ctrl = ctrl.loc[keep] & (t.loc[keep] != type_key)
    if bool(foreign_ctrl.any()) and "nm" in out.columns:
        out.loc[foreign_ctrl, "nm"] = np.nan
    return out
