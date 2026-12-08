"""Sample sheet and plate layout for RAW droplet-freezing files.

The sample sheet has one row per original sample name (RAW "Content", the unit
the analysis groups by). It shows the dilution factor and control flag that the
RAW standardization resolved from the file, and lets the user correct them.
Corrections are returned as an overrides dict for ``RawAnalyzeConfig``; with no
corrections the analysis is unchanged.

Pure functions, no Qt.
"""

from __future__ import annotations

import re
from dataclasses import replace
from typing import Any

import numpy as np
import pandas as pd

from inaes_core.contracts import (
    NO_LOCATION,
    NO_SIZE,
    SAMPLE_TYPE_ENVIRONMENTAL,
    SAMPLE_TYPE_LABORATORY,
    normalize_sample_type,
)
from inaes_core.curves_mapping import (
    _canon_col,
    _clean_mapping_value,
    _coerce_control_text,
    _normalize_size_label,
    _split_sample_name_components,
)
from inaes_core.normalization_types import type_of_method
from inaes_core.raw_workflow import (
    RAW_VALI_METHOD_HELP,
    SAMPLE_PARAM_FIELDS,
    RawAnalyzeConfig,
    _extract_and_standardize_raw_df,
)

_WELL_RE = re.compile(r"^\s*([A-Za-z]{1,2})\s*0*(\d{1,3})\s*$")

WELL_COLUMN_ALIASES = ["well name", "well", "well_name", "wellname", "well_id", "well id", "position"]
PARTITION_COLUMN_ALIASES = ["partition", "partition name", "group"]

SHEET_EXPORT_COLUMNS = [
    "Content",
    "Partition",
    "Wells",
    "Sample",
    "Dilution.factor",
    "Control",
    "Sample.type",
    "Size",
    "Location",
    "Dilution.from_file",
    "Control.from_file",
    "Normalization.type",
    "Normalization.method",
]


def _find_column(df: pd.DataFrame, aliases: list[str]) -> str | None:
    canon = {_canon_col(c): str(c) for c in df.columns}
    for alias in aliases:
        hit = canon.get(_canon_col(alias))
        if hit is not None:
            return hit
    return None


def detect_well_column(df: pd.DataFrame) -> str | None:
    return _find_column(df, WELL_COLUMN_ALIASES)


def detect_partition_column(df: pd.DataFrame) -> str | None:
    return _find_column(df, PARTITION_COLUMN_ALIASES)


def _row_letters_to_index(letters: str) -> int:
    idx = 0
    for ch in letters.upper():
        idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return idx - 1


def row_index_to_letters(idx: int) -> str:
    n = int(idx) + 1
    out = ""
    while n > 0:
        n, rem = divmod(n - 1, 26)
        out = chr(ord("A") + rem) + out
    return out


def parse_well_name(value: Any) -> tuple[int, int] | None:
    """'C7' -> (2, 6) as zero-based (row, column); None if not a well name."""
    m = _WELL_RE.match(str(value or ""))
    if not m:
        return None
    col = int(m.group(2))
    if col < 1:
        return None
    return _row_letters_to_index(m.group(1)), col - 1


def detect_plate_format(n_rows_used: int, n_cols_used: int) -> tuple[int, int]:
    """Smallest standard plate (96, 384, 1536) that contains the used wells."""
    for rows, cols in ((8, 12), (16, 24), (32, 48)):
        if n_rows_used <= rows and n_cols_used <= cols:
            return rows, cols
    return max(1, int(n_rows_used)), max(1, int(n_cols_used))


def _fmt_dilution(v: Any) -> str:
    try:
        f = float(v)
    except Exception:
        return ""
    if not np.isfinite(f):
        return ""
    return f"{f:g}"


def normalize_size_value(value: Any) -> str:
    """User-typed size -> canonical label (b5 -> b_5_m); blank -> NO_SIZE."""
    txt = str(value if value is not None else "").strip()
    if not txt or txt.lower() in {"nan", "none", "-", "\u2014"} or txt == NO_SIZE:
        return NO_SIZE
    return _normalize_size_label(txt) or NO_SIZE


def normalize_location_value(value: Any) -> str:
    """User-typed location; blank -> NO_LOCATION."""
    txt = str(value if value is not None else "").strip()
    if not txt or txt.lower() in {"nan", "none", "-", "\u2014"}:
        return NO_LOCATION
    return txt


def _first_value(values: pd.Series, default: str) -> str:
    vals = [str(v) for v in pd.unique(values.astype(str)) if str(v).strip() and str(v).lower() != "nan"]
    return vals[0] if vals else default


def set_sheet_sample_type(sheet: pd.DataFrame, rows: list[int], sample_type: str) -> pd.DataFrame:
    """Set the type of some rows. Laboratory clears Size and Location;
    Environmental restores the values the file gives an environmental sample."""
    stype = normalize_sample_type(sample_type)
    if stype is None:
        raise ValueError(f"Unknown sample type: {sample_type}")
    out = sheet.copy()
    for i in rows:
        idx = out.index[i]
        out.at[idx, "Sample.type"] = stype
        if stype == SAMPLE_TYPE_LABORATORY:
            out.at[idx, "Size"] = NO_SIZE
            out.at[idx, "Location"] = NO_LOCATION
        else:
            out.at[idx, "Size"] = str(out.at[idx, "Size.env"])
            out.at[idx, "Location"] = str(out.at[idx, "Location.env"])
    return recompute_edited(out)


def build_raw_sample_sheet(
    raw_df: pd.DataFrame,
    cfg: RawAnalyzeConfig,
    *,
    overrides: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build the sample sheet and the plate layout for a RAW table.

    Uses the same standardization as the analysis (mapping, dilution parsing,
    control detection), so the "from file" values are exactly the ones the
    analysis would use without corrections.

    Returns a dict with:
      sheet    DataFrame, one row per sample name, in file order
      wells    DataFrame (Well, row, col, Sample.name, Partition, Freezing.temperature, FF)
               or empty when the file has no well column
      plate    (rows, cols) of the plate, or None
      well_col / partition_col  detected source columns (or None)
      warnings list of strings
    """
    base_cfg = replace(cfg, sample_overrides=None)
    df_std, warnings = _extract_and_standardize_raw_df(raw_df, base_cfg)
    overrides = dict(overrides or {})
    # Sample type of the file (RAW panel). Size / Location an environmental
    # sample would get (column, name, manual value) are kept so that a sample
    # switched back from Laboratory recovers them.
    file_type = normalize_sample_type(cfg.sample_type) or SAMPLE_TYPE_ENVIRONMENTAL
    if file_type == SAMPLE_TYPE_ENVIRONMENTAL and normalize_sample_type(cfg.sample_type) is not None:
        df_env = df_std
    else:
        df_env, _ = _extract_and_standardize_raw_df(
            raw_df, replace(base_cfg, sample_type=SAMPLE_TYPE_ENVIRONMENTAL)
        )

    well_col = detect_well_column(raw_df)
    partition_col = detect_partition_column(raw_df)
    map_dil = _clean_mapping_value(cfg.map_dilution)
    dil_col_values = (
        pd.to_numeric(raw_df.loc[df_std.index, map_dil], errors="coerce")
        if map_dil and map_dil in raw_df.columns
        else pd.Series(np.nan, index=df_std.index, dtype=float)
    )

    names = df_std["Sample.name"].astype(str)
    run_method = str(cfg.method or "mass_extraction_nm")
    rows: list[dict[str, Any]] = []
    for name in pd.unique(names):
        mask = names == name
        sub = df_std.loc[mask]
        dil_vals = pd.to_numeric(sub["Dilution.factor"], errors="coerce").dropna().unique()
        ctrl_vals = sub["Control"].astype(str).unique()
        dil_file = float(dil_vals[0]) if len(dil_vals) else 1.0
        ctrl_file = str(ctrl_vals[0]) if len(ctrl_vals) else "No"

        if bool(np.isfinite(dil_col_values.loc[mask]).any()):
            source = "column"
        else:
            _, _, d_name = _split_sample_name_components(name)
            if bool(cfg.auto_dilution_from_sample) and d_name is not None and np.isfinite(d_name):
                source = "name"
            else:
                source = "default"

        partitions = ""
        wells_txt = ""
        if partition_col:
            parts = [str(p) for p in pd.unique(raw_df.loc[sub.index, partition_col].astype(str))]
            partitions = ", ".join(parts)
        if well_col:
            wl = [str(w) for w in raw_df.loc[sub.index, well_col].astype(str) if parse_well_name(w) is not None]
            if wl:
                wells_txt = f"{wl[0]}-{wl[-1]}" if len(wl) > 1 else wl[0]

        spec = overrides.get(str(name), {}) if isinstance(overrides.get(str(name)), dict) else {}
        dil_eff = float(spec["dilution"]) if spec.get("dilution") is not None else dil_file
        ctrl_eff = str(spec["control"]) if spec.get("control") is not None else ctrl_file
        own_method = str(spec.get("method") or "").strip()
        if own_method and own_method not in RAW_VALI_METHOD_HELP:
            own_method = ""
        own_params = dict(spec.get("params") or {}) if own_method else {}

        size_file = _first_value(sub["Size"], NO_SIZE) if "Size" in sub.columns else NO_SIZE
        loc_file = _first_value(sub["Location"], NO_LOCATION) if "Location" in sub.columns else NO_LOCATION
        env_sub = df_env.loc[df_env.index.intersection(sub.index)]
        size_env = _first_value(env_sub["Size"], NO_SIZE) if len(env_sub) else size_file
        loc_env = _first_value(env_sub["Location"], NO_LOCATION) if len(env_sub) else loc_file
        type_eff = normalize_sample_type(spec.get("sample_type")) or file_type
        size_eff = normalize_size_value(spec["size"]) if "size" in spec else size_file
        loc_eff = normalize_location_value(spec["location"]) if "location" in spec else loc_file
        if "sample_type" in spec and type_eff != file_type:
            # Overrides saved before Size / Location were explicit.
            if "size" not in spec:
                size_eff = NO_SIZE if type_eff == SAMPLE_TYPE_LABORATORY else size_env
            if "location" not in spec:
                loc_eff = NO_LOCATION if type_eff == SAMPLE_TYPE_LABORATORY else loc_env
        rows.append(
            {
                "Sample.name": str(name),
                "Partition": partitions,
                "Wells": wells_txt,
                "n_wells": int(mask.sum()),
                "Sample": str(sub["Sample"].iloc[0]),
                "Dilution.from_file": dil_file,
                "Dilution.source": source,
                "Dilution.mixed": bool(len(dil_vals) > 1),
                "Control.from_file": ctrl_file,
                "Dilution.factor": dil_eff,
                "Control": ctrl_eff,
                "Normalization.custom": bool(own_method),
                "Normalization.method": own_method or run_method,
                "Normalization.type": type_of_method(own_method or run_method) or "",
                "Normalization.params": own_params,
                "Sample.type.from_file": file_type,
                "Sample.type": type_eff,
                "Size.from_file": size_file,
                "Size": size_eff,
                "Size.env": size_env,
                "Location.from_file": loc_file,
                "Location": loc_eff,
                "Location.env": loc_env,
                "edited": False,
            }
        )
    sheet = recompute_edited(pd.DataFrame(rows))

    wells = pd.DataFrame(columns=["Well", "row", "col", "Sample.name", "Partition", "Freezing.temperature", "FF"])
    plate: tuple[int, int] | None = None
    if well_col:
        recs: list[dict[str, Any]] = []
        for idx in df_std.index:
            pos = parse_well_name(raw_df.at[idx, well_col])
            if pos is None:
                continue
            recs.append(
                {
                    "Well": str(raw_df.at[idx, well_col]).strip(),
                    "row": pos[0],
                    "col": pos[1],
                    "Sample.name": str(df_std.at[idx, "Sample.name"]),
                    "Partition": str(raw_df.at[idx, partition_col]) if partition_col else "",
                    "Freezing.temperature": df_std.at[idx, "Freezing.temperature"],
                    "FF": df_std.at[idx, "FF"],
                }
            )
        if recs:
            wells = pd.DataFrame(recs)
            plate = detect_plate_format(int(wells["row"].max()) + 1, int(wells["col"].max()) + 1)
        else:
            warnings.append(f"Column '{well_col}' has no recognizable well names (e.g. A1); plate view unavailable.")

    return {
        "sheet": sheet,
        "wells": wells,
        "plate": plate,
        "well_col": well_col,
        "partition_col": partition_col,
        "warnings": list(warnings),
    }


def _group_changed(r: pd.Series) -> bool:
    """Sample type, Size or Location differ from the file values."""
    for eff, ref in (("Sample.type", "Sample.type.from_file"), ("Size", "Size.from_file"), ("Location", "Location.from_file")):
        if eff in r.index and ref in r.index and str(r[eff]) != str(r[ref]):
            return True
    return False


def recompute_edited(sheet: pd.DataFrame) -> pd.DataFrame:
    out = sheet.copy()
    if len(out) == 0:
        out["edited"] = pd.Series(dtype=bool)
        return out
    custom = out["Normalization.custom"] if "Normalization.custom" in out.columns else [False] * len(out)
    group = [_group_changed(r) for _, r in out.iterrows()]
    out["edited"] = [
        bool(float(a) != float(b) or str(c) != str(d) or bool(e) or g)
        for a, b, c, d, e, g in zip(
            out["Dilution.factor"], out["Dilution.from_file"], out["Control"], out["Control.from_file"], custom, group
        )
    ]
    return out


def overrides_from_sheet(sheet: pd.DataFrame) -> dict[str, dict[str, Any]]:
    """Corrections (effective value != file value, own normalization) as
    RawAnalyzeConfig.sample_overrides."""
    out: dict[str, dict[str, Any]] = {}
    if sheet is None or len(sheet) == 0:
        return out
    for _, r in sheet.iterrows():
        spec: dict[str, Any] = {}
        if float(r["Dilution.factor"]) != float(r["Dilution.from_file"]):
            spec["dilution"] = float(r["Dilution.factor"])
        if str(r["Control"]) != str(r["Control.from_file"]):
            spec["control"] = str(r["Control"])
        if bool(r.get("Normalization.custom", False)):
            spec["method"] = str(r["Normalization.method"])
            spec["params"] = dict(r.get("Normalization.params") or {})
        if _group_changed(r):
            # Explicit values: the analysis does not need to re-derive them.
            spec["sample_type"] = str(r["Sample.type"])
            spec["size"] = str(r["Size"])
            spec["location"] = str(r["Location"])
        if spec:
            out[str(r["Sample.name"])] = spec
    return out


def sheet_to_export_table(sheet: pd.DataFrame) -> pd.DataFrame:
    out = pd.DataFrame(
        {
            "Content": sheet["Sample.name"].astype(str),
            "Partition": sheet["Partition"].astype(str),
            "Wells": sheet["Wells"].astype(str),
            "Sample": sheet["Sample"].astype(str),
            "Dilution.factor": sheet["Dilution.factor"].map(_fmt_dilution),
            "Control": sheet["Control"].astype(str),
            "Sample.type": sheet.get("Sample.type", pd.Series(SAMPLE_TYPE_ENVIRONMENTAL, index=sheet.index)).astype(str),
            "Size": sheet.get("Size", pd.Series(NO_SIZE, index=sheet.index)).astype(str),
            "Location": sheet.get("Location", pd.Series(NO_LOCATION, index=sheet.index)).astype(str),
            "Dilution.from_file": sheet["Dilution.from_file"].map(_fmt_dilution),
            "Control.from_file": sheet["Control.from_file"].astype(str),
        }
    )
    custom = sheet["Normalization.custom"].astype(bool) if "Normalization.custom" in sheet.columns else pd.Series(False, index=sheet.index)
    out["Normalization.type"] = [
        str(t) if c else "" for t, c in zip(sheet.get("Normalization.type", [""] * len(sheet)), custom)
    ]
    out["Normalization.method"] = [
        str(m) if c else "" for m, c in zip(sheet.get("Normalization.method", [""] * len(sheet)), custom)
    ]
    out = out[SHEET_EXPORT_COLUMNS]
    # One column per parameter used by any sample with its own normalization.
    params_list = [
        dict(p or {}) if c else {} for p, c in zip(sheet.get("Normalization.params", [{}] * len(sheet)), custom)
    ]
    for field in SAMPLE_PARAM_FIELDS:
        if any(field in p for p in params_list):
            out[field] = [str(p[field]) if field in p else "" for p in params_list]
    return out


def parse_positive_value(value: Any) -> float:
    txt = str(value if value is not None else "").strip().replace(" ", "")
    if "," in txt and "." not in txt:
        txt = txt.replace(",", ".")
    try:
        v = float(txt)
    except Exception:
        raise ValueError(f"not a number: '{value}'") from None
    if not np.isfinite(v) or v <= 0:
        raise ValueError(f"must be > 0: '{value}'")
    return v


def parse_dilution_value(value: Any) -> float:
    txt = str(value if value is not None else "").strip().replace(" ", "")
    if "," in txt and "." not in txt:
        txt = txt.replace(",", ".")
    try:
        d = float(txt)
    except Exception:
        raise ValueError(f"Not a number: '{value}'") from None
    if not np.isfinite(d) or d <= 0:
        raise ValueError(f"Dilution factor must be > 0: '{value}'")
    return d


def apply_imported_sheet(sheet: pd.DataFrame, imported: pd.DataFrame) -> tuple[pd.DataFrame, list[str]]:
    """Copy Dilution.factor / Control from an imported sheet (matched by Content)
    onto the current sheet. Returns the updated sheet and messages."""
    msgs: list[str] = []
    cols = {_canon_col(c): str(c) for c in imported.columns}
    c_content = cols.get(_canon_col("Content")) or cols.get(_canon_col("Sample.name"))
    if not c_content:
        raise ValueError("The imported file needs a 'Content' column.")
    c_dil = cols.get(_canon_col("Dilution.factor"))
    c_ctrl = cols.get(_canon_col("Control"))
    c_meth = cols.get(_canon_col("Normalization.method"))
    c_type = cols.get(_canon_col("Sample.type"))
    c_size = cols.get(_canon_col("Size"))
    c_loc = cols.get(_canon_col("Location"))
    if not any([c_dil, c_ctrl, c_meth, c_type, c_size, c_loc]):
        raise ValueError(
            "The imported file needs at least one of: Dilution.factor, Control, Normalization.method, "
            "Sample.type, Size, Location."
        )
    param_cols = {f: cols[_canon_col(f)] for f in SAMPLE_PARAM_FIELDS if _canon_col(f) in cols}

    out = sheet.copy()
    pos = {str(n): i for i, n in enumerate(out["Sample.name"].astype(str))}
    matched = 0
    unmatched: list[str] = []
    invalid: list[str] = []
    for _, r in imported.iterrows():
        name = str(r[c_content]).strip()
        if name not in pos:
            unmatched.append(name)
            continue
        i = out.index[pos[name]]
        matched += 1
        if c_dil and str(r[c_dil]).strip() not in {"", "nan", "None"}:
            try:
                out.at[i, "Dilution.factor"] = parse_dilution_value(r[c_dil])
            except ValueError as exc:
                invalid.append(f"{name}: {exc}")
        if c_ctrl and str(r[c_ctrl]).strip() not in {"", "nan", "None"}:
            c = _coerce_control_text(r[c_ctrl])
            if c in {"Yes", "No"}:
                out.at[i, "Control"] = c
            else:
                invalid.append(f"{name}: control '{r[c_ctrl]}' is not Yes/No")
        if c_type and "Sample.type" in out.columns and str(r[c_type]).strip() not in {"", "nan", "None"}:
            t = normalize_sample_type(r[c_type])
            if t is None:
                invalid.append(f"{name}: sample type '{r[c_type]}' is not Environmental/Laboratory")
            else:
                out = set_sheet_sample_type(out, [pos[name]], t)
        if c_size and "Size" in out.columns and str(r[c_size]).strip() not in {"nan", "None"}:
            out.at[i, "Size"] = normalize_size_value(r[c_size])
        if c_loc and "Location" in out.columns and str(r[c_loc]).strip() not in {"nan", "None"}:
            out.at[i, "Location"] = normalize_location_value(r[c_loc])
        if c_meth:
            m = str(r[c_meth]).strip()
            if m in {"", "nan", "None"}:
                continue
            if m not in RAW_VALI_METHOD_HELP:
                invalid.append(f"{name}: unknown normalization method '{m}'")
                continue
            params: dict[str, Any] = {}
            for field, col in param_cols.items():
                v = str(r[col]).strip()
                if v in {"", "nan", "None"}:
                    continue
                if field == "protein_input_mode":
                    params[field] = v
                    continue
                try:
                    params[field] = parse_positive_value(v)
                except ValueError as exc:
                    invalid.append(f"{name}: {field} {exc}")
            out.at[i, "Normalization.custom"] = True
            out.at[i, "Normalization.method"] = m
            out.at[i, "Normalization.type"] = type_of_method(m) or ""
            out.at[i, "Normalization.params"] = params
    out = recompute_edited(out)
    msgs.append(f"Matched {matched} of {len(imported)} rows.")
    if unmatched:
        msgs.append(f"Not in this file ({len(unmatched)}): " + ", ".join(unmatched[:6]) + (" ..." if len(unmatched) > 6 else ""))
    if invalid:
        msgs.append("Skipped invalid values: " + "; ".join(invalid[:6]) + (" ..." if len(invalid) > 6 else ""))
    return out, msgs
