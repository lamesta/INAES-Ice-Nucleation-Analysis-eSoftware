"""Smoke test for the RAW sample sheet (plate layout + dilution/control corrections).

Usage: python3 tests/smoke_sample_sheet.py --raw demo_data/INAES_trial_raw_micropinguin.csv
"""

from __future__ import annotations

import argparse
import sys
import tempfile
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from inaes_core.io_universal import read_table_from_path  # noqa: E402
from inaes_core.raw_workflow import (  # noqa: E402
    RawAnalyzeConfig,
    compute_analyzed_curves_from_raw,
    suggest_raw_column_mapping,
)
from inaes_core.normalization_types import (  # noqa: E402
    filter_by_normalization_type,
    normalization_types_in,
)
from inaes_core.sample_sheet import (  # noqa: E402
    apply_imported_sheet,
    build_raw_sample_sheet,
    detect_plate_format,
    overrides_from_sheet,
    parse_well_name,
    set_sheet_sample_type,
    sheet_to_export_table,
)
from inaes_core.contracts import NO_LOCATION, NO_SIZE  # noqa: E402
from inaes_core.curves_mapping import CurvesMappingConfig, standardize_curves_df  # noqa: E402
from inaes_core.metadata_nm import compute_metadata_with_nm  # noqa: E402


def _cfg(raw: pd.DataFrame, method: str, **extra) -> RawAnalyzeConfig:
    m = suggest_raw_column_mapping(raw)
    return RawAnalyzeConfig(
        map_sample=m.get("Sample"),
        map_temp=m.get("Freezing.temperature"),
        map_ff=m.get("FF"),
        method=method,
        wash_volume_ml=400,
        sample_mass_g=10,
        air_filter_fraction_x=0.5,
        air_sampled_volume_L=1000,
        **extra,
    )


def _roundtrip_csv(table: pd.DataFrame) -> pd.DataFrame:
    with tempfile.TemporaryDirectory() as td:
        path = Path(td) / "sheet.csv"
        table.to_csv(path, index=False)
        return pd.read_csv(path)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--raw", required=True)
    args = ap.parse_args()
    raw = read_table_from_path(Path(args.raw))

    assert parse_well_name("C7") == (2, 6)
    assert parse_well_name("p24") == (15, 23)
    assert parse_well_name("Calibration Offset") is None
    assert detect_plate_format(8, 12) == (8, 12)
    assert detect_plate_format(16, 22) == (16, 24)

    for method in ["mass_extraction_nm", "liquid_volume", "air_washoff"]:
        cfg = _cfg(raw, method)
        res = build_raw_sample_sheet(raw, cfg)
        sheet = res["sheet"]
        assert len(sheet) > 1, "sheet must list several samples"
        assert not bool(sheet["edited"].any())
        assert overrides_from_sheet(sheet) == {}
        if res["well_col"]:
            assert res["plate"] is not None
            assert int(res["wells"]["Sample.name"].nunique()) == len(sheet)

        base, _ = compute_analyzed_curves_from_raw(raw, cfg)
        # Empty overrides: identical output.
        same, _ = compute_analyzed_curves_from_raw(raw, _cfg(raw, method, sample_overrides={}))
        pd.testing.assert_frame_equal(base, same)

        # Pick a non-control sample and change its dilution by x10.
        target = sheet[sheet["Control"] != "Yes"].iloc[0]
        name = str(target["Sample.name"])
        d_old = float(target["Dilution.from_file"])
        d_new = d_old * 10.0
        edited = sheet.copy()
        edited.loc[edited["Sample.name"] == name, "Dilution.factor"] = d_new
        ov = overrides_from_sheet(edited)
        assert ov == {name: {"dilution": d_new}}, ov
        out, status = compute_analyzed_curves_from_raw(raw, _cfg(raw, method, sample_overrides=ov))
        assert "Sample sheet corrections applied" in status
        hit = base["Sample.name"].astype(str) == name
        assert np.allclose(out.loc[hit, "Dilution.factor"], d_new)
        # Every method scales with the dilution factor (liquid_volume too since
        # the dilution was added to K).
        expected_factor = d_new / d_old
        a = out.loc[hit, "nm"].to_numpy(dtype=float)
        b = base.loc[hit, "nm"].to_numpy(dtype=float) * expected_factor
        assert np.allclose(a, b, equal_nan=True), (method, a[:3], b[:3])
        pd.testing.assert_frame_equal(out.loc[~hit], base.loc[~hit])

        # Control flag correction.
        ov2 = {name: {"control": "Yes"}}
        out2, _ = compute_analyzed_curves_from_raw(raw, _cfg(raw, method, sample_overrides=ov2))
        assert set(out2.loc[hit, "Control"].astype(str)) == {"Yes"}
        pd.testing.assert_frame_equal(out2.drop(columns=["Control"]), base.drop(columns=["Control"]))

        # Sheet export -> import round trip.
        exp = sheet_to_export_table(edited)
        with tempfile.TemporaryDirectory() as td:
            fp = Path(td) / "sheet.csv"
            exp.to_csv(fp, index=False)
            back = pd.read_csv(fp)
        reimported, msgs = apply_imported_sheet(sheet, back)
        assert overrides_from_sheet(reimported) == ov, (overrides_from_sheet(reimported), msgs)
        print(f"[{method}] samples={len(sheet)} plate={res['plate']} target={name} d {d_old:g}->{d_new:g} OK")

    # ---- Per-sample normalization (phase 3b) ----
    cfg_run = _cfg(raw, "mass_extraction_nm")
    sheet = build_raw_sample_sheet(raw, cfg_run)["sheet"]
    samples = sheet[sheet["Control"] != "Yes"]["Sample.name"].astype(str).tolist()
    assert len(samples) >= 2
    air_name, soil2_name = samples[0], samples[1]
    air_params = {"wash_volume_ml": 5.0, "air_filter_fraction_x": 0.25, "air_sampled_volume_L": 1200.0}
    soil2_params = {"wash_volume_ml": 50.0, "sample_mass_g": 2.0}
    ov = {
        air_name: {"method": "air_washoff", "params": air_params},
        soil2_name: {"method": "mass_extraction_nm", "params": soil2_params},
    }
    mixed, status = compute_analyzed_curves_from_raw(raw, _cfg(raw, "mass_extraction_nm", sample_overrides=ov))
    assert "per-sample" in status, status
    base_run, _ = compute_analyzed_curves_from_raw(raw, cfg_run)
    ref_air, _ = compute_analyzed_curves_from_raw(raw, RawAnalyzeConfig(**{**cfg_run.__dict__, "method": "air_washoff", **air_params}))
    ref_soil2, _ = compute_analyzed_curves_from_raw(raw, RawAnalyzeConfig(**{**cfg_run.__dict__, **soil2_params}))
    names = mixed["Sample.name"].astype(str)
    assert list(mixed.index) == list(base_run.index), "row order must be preserved"
    m_air = names == air_name
    m_s2 = names == soil2_name
    m_rest = ~(m_air | m_s2)
    pd.testing.assert_frame_equal(mixed.loc[m_air], ref_air.loc[m_air])
    pd.testing.assert_frame_equal(mixed.loc[m_s2], ref_soil2.loc[m_s2])
    pd.testing.assert_frame_equal(mixed.loc[m_rest], base_run.loc[m_rest])
    assert set(mixed.loc[m_air, "normalization_units"]) == {"L^-1"}
    assert normalization_types_in(mixed) == ["soil", "air"], normalization_types_in(mixed)
    air_view = filter_by_normalization_type(mixed, "air")
    assert set(air_view.loc[air_view["Control"] != "Yes", "Sample.name"]) == {air_name}
    ctrl_rows = air_view["Control"] == "Yes"
    assert bool(ctrl_rows.any()) and air_view.loc[ctrl_rows, "nm"].isna().all(), "foreign controls: nm must be NaN"
    assert air_view.loc[ctrl_rows, "FF"].notna().any(), "controls keep FF"
    soil_view = filter_by_normalization_type(mixed, "soil")
    assert air_name not in set(soil_view["Sample.name"])
    pd.testing.assert_frame_equal(soil_view.loc[soil_view["Control"] == "Yes"], mixed.loc[mixed["Control"] == "Yes"])

    # Sheet built with these overrides, export -> import keeps method and params.
    sh = build_raw_sample_sheet(raw, cfg_run, overrides=ov)["sheet"]
    assert overrides_from_sheet(sh) == ov, overrides_from_sheet(sh)
    with tempfile.TemporaryDirectory() as td:
        fp = Path(td) / "sheet.csv"
        sheet_to_export_table(sh).to_csv(fp, index=False)
        back = pd.read_csv(fp)
    fresh = build_raw_sample_sheet(raw, cfg_run)["sheet"]
    reimported, msgs = apply_imported_sheet(fresh, back)
    assert overrides_from_sheet(reimported) == ov, (overrides_from_sheet(reimported), msgs)
    # Invalid per-sample parameter reports the sample name.
    try:
        compute_analyzed_curves_from_raw(
            raw, _cfg(raw, "mass_extraction_nm", sample_overrides={air_name: {"method": "air_washoff", "params": {"air_sampled_volume_L": 0}}})
        )
        raise AssertionError("expected a ValueError")
    except ValueError as exc:
        assert air_name in str(exc), exc
    print(f"[per-sample] air={air_name} soil(own params)={soil2_name} types={normalization_types_in(mixed)} OK")

    # ---- Sample type (Environmental / Laboratory), optional Size --------------
    env_cfg = _cfg(raw, "mass_extraction_nm", sample_type="environmental")
    env_out, _ = compute_analyzed_curves_from_raw(raw, env_cfg)
    legacy_out, _ = compute_analyzed_curves_from_raw(raw, _cfg(raw, "mass_extraction_nm"))
    # Same numbers; only Size / Location differ from the legacy placeholders.
    for col in ["nm", "FF", "Freezing.temperature", "Dilution.factor", "Control"]:
        pd.testing.assert_series_equal(env_out[col], legacy_out[col], check_names=False)
    assert set(env_out["Size"].astype(str)) == {NO_SIZE}, set(env_out["Size"])
    assert set(env_out["Location"].astype(str)) == {NO_LOCATION}, set(env_out["Location"])
    lab_out, _ = compute_analyzed_curves_from_raw(raw, _cfg(raw, "mass_extraction_nm", sample_type="laboratory"))
    np.testing.assert_allclose(lab_out["nm"].to_numpy(float), env_out["nm"].to_numpy(float), equal_nan=True)

    # Per-sample type / size / location through the sheet.
    sheet_t = build_raw_sample_sheet(raw, env_cfg)["sheet"]
    names_t = sheet_t["Sample.name"].astype(str).tolist()
    s_env = names_t[1]
    sheet_t.loc[sheet_t["Sample.name"] == s_env, "Size"] = "b_5_m"
    sheet_t.loc[sheet_t["Sample.name"] == s_env, "Location"] = "Site A"
    sheet_t = set_sheet_sample_type(sheet_t, [0], "laboratory")
    ov_t = overrides_from_sheet(sheet_t)
    assert ov_t[s_env]["size"] == "b_5_m" and ov_t[s_env]["location"] == "Site A", ov_t
    out_t, _ = compute_analyzed_curves_from_raw(raw, _cfg(raw, "mass_extraction_nm", sample_type="environmental", sample_overrides=ov_t))
    rows_env = out_t["Sample.name"].astype(str) == s_env if "Sample.name" in out_t.columns else None
    if rows_env is not None:
        assert set(out_t.loc[rows_env, "Size"]) == {"b_5_m"}, set(out_t.loc[rows_env, "Size"])
        assert set(out_t.loc[rows_env, "Location"]) == {"Site A"}
    np.testing.assert_allclose(out_t["nm"].to_numpy(float), env_out["nm"].to_numpy(float), equal_nan=True)
    # CSV round trip with type / size / location.
    back_t = _roundtrip_csv(sheet_to_export_table(sheet_t))
    fresh_t = build_raw_sample_sheet(raw, env_cfg)["sheet"]
    re_t, msgs_t = apply_imported_sheet(fresh_t, back_t)
    assert overrides_from_sheet(re_t) == ov_t, (overrides_from_sheet(re_t), ov_t, msgs_t)
    # Laboratory -> Environmental restores the file values.
    undo = set_sheet_sample_type(set_sheet_sample_type(fresh_t, [2], "laboratory"), [2], "environmental")
    assert overrides_from_sheet(undo) == {}, overrides_from_sheet(undo)

    # Analyzed curves: environmental without Size -> NO_SIZE; nM10 without suffix.
    std_env, _, _ = standardize_curves_df(env_out.drop(columns=["Size", "Location"]), CurvesMappingConfig(sample_type="environmental"))
    assert set(std_env["Size"].astype(str)) == {NO_SIZE}, set(std_env["Size"])
    meta = pd.DataFrame({"Sample": sorted(std_env.loc[std_env["Control"] != "Yes", "Sample"].astype(str).unique())})
    meta_nm, _ = compute_metadata_with_nm(std_env, meta)
    assert "nM10" in meta_nm.columns and "nM15" in meta_nm.columns, meta_nm.columns.tolist()
    assert np.isfinite(pd.to_numeric(meta_nm["nM10"], errors="coerce")).any(), meta_nm
    # Same LOESS values as the same curves labelled b_5_m.
    std_b5 = std_env.assign(Size="b_5_m")
    meta_b5, _ = compute_metadata_with_nm(std_b5, meta)
    np.testing.assert_allclose(
        pd.to_numeric(meta_nm["nM10"]).to_numpy(float), pd.to_numeric(meta_b5["nM10_b5"]).to_numpy(float), equal_nan=True
    )
    assert "nM10" not in meta_b5.columns
    print(f"[sample type] env/lab nm identical, per-sample size/location {s_env}, nM10 without suffix OK")

    print("SMOKE_SAMPLE_SHEET_OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
