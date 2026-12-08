from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import pandas as pd
from PySide6.QtCore import QObject, Signal

from inaes_core.normalization_types import filter_by_normalization_type, normalization_types_in


@dataclass
class LoadedTable:
    path: Path
    df: pd.DataFrame


class AppState(QObject):
    curves_raw_changed = Signal()
    curves_standardized_changed = Signal()
    metadata_changed = Signal()
    nm_axis_label_changed = Signal()
    nm_target_temps_changed = Signal()
    # Emitted when the set of normalization types in the active curves, or the
    # selected type, changes.
    normalization_types_changed = Signal()

    def __init__(self) -> None:
        super().__init__()
        self.curves_raw: LoadedTable | None = None
        self.curves_standardized: LoadedTable | None = None
        self.metadata: LoadedTable | None = None
        self.nm_axis_label: str = "nm (g^-1)"
        # Temperatures (deg C) of the last "nm at selected temperatures" run; offered
        # as extra LOESS responses (next to nM10 / nM15) in Boxplots and Correlations.
        self.nm_target_temps: list[float] = []
        # Active curves as published (all normalization types). When they mix two
        # or more types, curves_standardized holds only the selected type.
        self.curves_standardized_full: LoadedTable | None = None
        self.normalization_types: list[str] = []
        self.normalization_type: str | None = None

    def set_curves_raw(self, table: LoadedTable | None) -> None:
        # Any new raw/analyzed source invalidates previously standardized cache.
        self.curves_raw = table
        if self.curves_standardized is not None:
            self.curves_standardized = None
            self._clear_normalization_types()
            self.curves_standardized_changed.emit()
        elif table is None:
            # Keep signal semantics stable even when already None.
            self.curves_standardized_changed.emit()
        self.curves_raw_changed.emit()

    def _clear_normalization_types(self) -> None:
        self.curves_standardized_full = None
        had = bool(self.normalization_types) or self.normalization_type is not None
        self.normalization_types = []
        self.normalization_type = None
        if had:
            self.normalization_types_changed.emit()

    def _view_of(self, table: LoadedTable | None) -> LoadedTable | None:
        if table is None or self.normalization_type is None:
            return table
        return LoadedTable(path=table.path, df=filter_by_normalization_type(table.df, self.normalization_type))

    def set_curves_standardized(self, table: LoadedTable | None) -> None:
        old_types = list(self.normalization_types)
        old_sel = self.normalization_type
        self.curves_standardized_full = table
        types = normalization_types_in(table.df) if table is not None else []
        if len(types) >= 2:
            self.normalization_types = types
            if self.normalization_type not in types:
                self.normalization_type = types[0]
        else:
            # A single type (or no type information): tables pass through unchanged.
            self.normalization_types = types
            self.normalization_type = None
        self.curves_standardized = self._view_of(table)
        if self.normalization_types != old_types or self.normalization_type != old_sel:
            self.normalization_types_changed.emit()
        self.curves_standardized_changed.emit()

    def set_normalization_type(self, type_key: str | None) -> None:
        if type_key not in self.normalization_types or type_key == self.normalization_type:
            return
        self.normalization_type = type_key
        self.curves_standardized = self._view_of(self.curves_standardized_full)
        self.normalization_types_changed.emit()
        self.curves_standardized_changed.emit()

    def set_metadata(self, table: LoadedTable | None) -> None:
        self.metadata = table
        self.metadata_changed.emit()

    def set_nm_axis_label(self, label: str | None) -> None:
        txt = str(label or "").strip()
        if not txt:
            txt = "nm (g^-1)"
        if txt == self.nm_axis_label:
            return
        self.nm_axis_label = txt
        self.nm_axis_label_changed.emit()

    def set_nm_target_temps(self, temps: list[float] | None) -> None:
        vals = [float(t) for t in (temps or [])]
        if vals == self.nm_target_temps:
            return
        self.nm_target_temps = vals
        self.nm_target_temps_changed.emit()
