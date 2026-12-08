"""Interactive plate + sample sheet dialog for RAW files.

Shows the plate layout (one hue per sample, darker = more concentrated, grey =
control), highlights a whole sample on hover, and lets the user check and
correct each sample's dilution factor, control flag, sample type
(Environmental / Laboratory), size, location and normalization before
analysis.

Plain QWidget painting: no QWebEngineView and no QGraphicsEffect.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from PySide6.QtCore import QEvent, QPointF, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QBrush, QColor, QFont, QPainter, QPalette, QPen
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFrame,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from inaes_core.contracts import NO_LOCATION, NO_SIZE, SAMPLE_TYPE_LABELS, SAMPLE_TYPES
from inaes_core.io_universal import read_table_from_path
from inaes_core.normalization_types import (
    METHOD_SHORT_LABELS,
    NORMALIZATION_TYPES,
    TYPE_LABELS,
    methods_of_type,
    type_of_method,
)
from inaes_core.sample_sheet import (
    apply_imported_sheet,
    normalize_location_value,
    normalize_size_value,
    overrides_from_sheet,
    parse_dilution_value,
    parse_positive_value,
    recompute_edited,
    row_index_to_letters,
    set_sheet_sample_type,
    sheet_to_export_table,
)
from inaes_desktop.input_guard import protect_value_widgets

_SAMPLE_HUES = [
    "#1f77b4",
    "#d62728",
    "#2ca02c",
    "#9467bd",
    "#ff7f0e",
    "#17becf",
    "#8c564b",
    "#e377c2",
    "#bcbd22",
]
_CONTROL_COLOR = "#9e9e9e"


def _fmt_d(v: Any) -> str:
    try:
        f = float(v)
    except Exception:
        return ""
    return f"{f:g}" if np.isfinite(f) else ""


def sample_colors(sheet: pd.DataFrame) -> dict[str, QColor]:
    """Sample.name -> colour: hue per sample group, lighter = more diluted."""
    out: dict[str, QColor] = {}
    if sheet is None or len(sheet) == 0:
        return out
    groups = [str(g) for g in pd.unique(sheet.loc[sheet["Control"] != "Yes", "Sample"].astype(str))]
    hue_of = {g: QColor(_SAMPLE_HUES[i % len(_SAMPLE_HUES)]) for i, g in enumerate(groups)}
    for g in groups:
        sub = sheet[(sheet["Sample"].astype(str) == g) & (sheet["Control"] != "Yes")]
        order = sub.sort_values("Dilution.factor", kind="stable")["Sample.name"].astype(str).tolist()
        n = len(order)
        base = hue_of[g]
        for k, name in enumerate(order):
            t = 0.0 if n <= 1 else 0.62 * k / (n - 1)
            c = QColor(
                int(base.red() + (255 - base.red()) * t),
                int(base.green() + (255 - base.green()) * t),
                int(base.blue() + (255 - base.blue()) * t),
            )
            out[name] = c
    for name in sheet.loc[sheet["Control"] == "Yes", "Sample.name"].astype(str):
        out[name] = QColor(_CONTROL_COLOR)
    return out


class PlateWidget(QWidget):
    """Draws the plate; hovering highlights every well of the same sample."""

    hovered = Signal(str)
    sampleClicked = Signal(str, bool)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setMouseTracking(True)
        self.setMinimumSize(320, 180)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self._rows = 0
        self._cols = 0
        self._wells: dict[tuple[int, int], dict[str, Any]] = {}
        self._colors: dict[str, QColor] = {}
        self._edited: set[str] = set()
        self._hover: str | None = None
        self._selected: set[str] = set()

    def sizeHint(self) -> QSize:  # noqa: D401
        return QSize(640, 440)

    def set_plate(self, plate: tuple[int, int] | None, wells: pd.DataFrame) -> None:
        self._rows, self._cols = plate if plate else (0, 0)
        self._wells = {}
        if wells is not None and len(wells):
            for rec in wells.to_dict("records"):
                self._wells[(int(rec["row"]), int(rec["col"]))] = rec
        self.update()

    def set_sheet_state(self, colors: dict[str, QColor], edited: set[str]) -> None:
        self._colors = dict(colors)
        self._edited = set(edited)
        self.update()

    def set_selected(self, names: set[str]) -> None:
        self._selected = set(names)
        self.update()

    def _geometry(self) -> tuple[float, float, float, float]:
        if self._rows <= 0 or self._cols <= 0:
            return 0.0, 0.0, 0.0, 0.0
        w = float(self.width())
        h = float(self.height())
        cell = min((w - 8.0) / (self._cols + 1.0), (h - 8.0) / (self._rows + 1.0))
        cell = max(cell, 6.0)
        grid_w = cell * (self._cols + 1.0)
        grid_h = cell * (self._rows + 1.0)
        x0 = (w - grid_w) / 2.0 + cell
        y0 = (h - grid_h) / 2.0 + cell
        return x0, y0, cell, cell * 0.40

    def _well_at(self, pos: QPointF) -> tuple[int, int] | None:
        x0, y0, cell, _r = self._geometry()
        if cell <= 0:
            return None
        c = int((pos.x() - x0) // cell)
        r = int((pos.y() - y0) // cell)
        if 0 <= r < self._rows and 0 <= c < self._cols:
            return r, c
        return None

    def paintEvent(self, _event: Any) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        pal = self.palette()
        text_c = pal.color(QPalette.WindowText)
        mid_c = pal.color(QPalette.Mid)
        hl_c = pal.color(QPalette.Highlight)
        x0, y0, cell, rad = self._geometry()
        if cell <= 0:
            p.setPen(text_c)
            p.drawText(self.rect(), Qt.AlignCenter, "Plate view unavailable")
            p.end()
            return
        f = QFont(self.font())
        f.setPointSizeF(max(7.0, min(11.0, cell * 0.42)))
        p.setFont(f)
        p.setPen(text_c)
        step = 1 if cell >= 18 else 2
        for c in range(self._cols):
            if (c + 1) % step and c != 0:
                continue
            p.drawText(QRectF(x0 + c * cell, y0 - cell, cell, cell), Qt.AlignCenter, str(c + 1))
        for r in range(self._rows):
            p.drawText(QRectF(x0 - cell, y0 + r * cell, cell, cell), Qt.AlignCenter, row_index_to_letters(r))

        for r in range(self._rows):
            for c in range(self._cols):
                cx = x0 + c * cell + cell / 2.0
                cy = y0 + r * cell + cell / 2.0
                rec = self._wells.get((r, c))
                if rec is None:
                    p.setPen(QPen(mid_c, 1.0))
                    p.setBrush(Qt.NoBrush)
                    p.drawEllipse(QPointF(cx, cy), rad * 0.85, rad * 0.85)
                    continue
                name = str(rec["Sample.name"])
                p.setBrush(QBrush(self._colors.get(name, QColor(_CONTROL_COLOR))))
                if name in self._selected:
                    p.setPen(QPen(hl_c, max(2.0, cell * 0.12)))
                elif name == self._hover:
                    p.setPen(QPen(text_c, max(1.6, cell * 0.09)))
                else:
                    p.setPen(Qt.NoPen)
                p.drawEllipse(QPointF(cx, cy), rad, rad)
                if name in self._edited:
                    p.setPen(QPen(QColor("#202020"), 1.0))
                    p.setBrush(QBrush(QColor("#ffffff")))
                    p.drawEllipse(QPointF(cx, cy), rad * 0.32, rad * 0.32)
        p.end()

    def mouseMoveEvent(self, event: Any) -> None:  # noqa: N802
        pos = self._well_at(event.position())
        rec = self._wells.get(pos) if pos else None
        name = str(rec["Sample.name"]) if rec else None
        if name != self._hover:
            self._hover = name
            self.update()
        if rec:
            t = rec.get("Freezing.temperature")
            ff = rec.get("FF")
            parts = [f"Well {rec['Well']}"]
            if str(rec.get("Partition") or ""):
                parts.append(f"partition {rec['Partition']}")
            parts.append(str(rec["Sample.name"]))
            try:
                parts.append(f"T {float(t):.2f} °C")
            except Exception:
                pass
            try:
                parts.append(f"FF {float(ff):.3f}")
            except Exception:
                pass
            self.hovered.emit(" · ".join(parts))
        else:
            self.hovered.emit("")
        super().mouseMoveEvent(event)

    def leaveEvent(self, event: Any) -> None:  # noqa: N802
        if self._hover is not None:
            self._hover = None
            self.update()
        self.hovered.emit("")
        super().leaveEvent(event)

    def mousePressEvent(self, event: Any) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton:
            pos = self._well_at(event.position())
            rec = self._wells.get(pos) if pos else None
            if rec:
                additive = bool(event.modifiers() & (Qt.ShiftModifier | Qt.ControlModifier | Qt.MetaModifier))
                self.sampleClicked.emit(str(rec["Sample.name"]), additive)
        super().mousePressEvent(event)


class _HScrollArea(QScrollArea):
    """Scrolls horizontally only: keeps its content's minimum height (as a plain
    widget would) but not its minimum width, so wide content cannot widen the
    window."""

    def minimumSizeHint(self) -> QSize:
        w = self.widget()
        if w is None:
            return super().minimumSizeHint()
        bar = self.horizontalScrollBar().sizeHint().height()
        return QSize(120, w.minimumSizeHint().height() + bar)

    def eventFilter(self, obj: Any, event: Any) -> bool:
        # QScrollArea does not re-query its own size hint when the content's
        # layout changes (e.g. more parameter rows): do it, so the height follows.
        if obj is self.widget() and event.type() == QEvent.LayoutRequest:
            self.updateGeometry()
        return super().eventFilter(obj, event)


class PlateSampleSheetDialog(QDialog):
    """Plate view + sample sheet; returns per-sample corrections via overrides()."""

    COLS = [
        "Content",
        "Partition",
        "Wells",
        "Sample",
        "Type",
        "Size",
        "Location",
        "Dilution",
        "From file",
        "Control",
        "Normalization",
        "Unit",
        "Status",
    ]
    C_TYPE = 4
    C_SIZE = 5
    C_LOC = 6
    C_DIL = 7
    C_SRC = 8
    C_CTRL = 9
    C_NORM = 10
    C_UNIT = 11
    C_STATUS = 12

    def __init__(
        self,
        sheet_result: dict[str, Any],
        *,
        file_name: str = "",
        norm_spec: dict[str, Any] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        """norm_spec (from the RAW panel): run_method, run_params {field: value},
        method_units {method: text}, fields {method or 'protein_molecules_nn:molar':
        [(field, label)]}. Without it the normalization editor is hidden."""
        super().__init__(parent)
        self.setWindowTitle(f"Plate and sample sheet - {file_name}" if file_name else "Plate and sample sheet")
        # Open at most at the available screen size (small laptop screens).
        width, height = 1360, 860
        screen = (parent.screen() if parent is not None else None) or QApplication.primaryScreen()
        if screen is not None:
            avail = screen.availableGeometry()
            width = min(width, int(avail.width() * 0.95))
            height = min(height, avail.height() - 40)
        self.resize(width, height)
        self._sheet: pd.DataFrame = sheet_result["sheet"].reset_index(drop=True).copy()
        self._file_name = file_name
        self._sync = False
        self._spec = dict(norm_spec or {})
        self._param_edits: dict[str, QLineEdit] = {}

        root = QVBoxLayout(self)
        intro = QLabel(
            "Check each sample's dilution factor, control flag, type (Environmental / Laboratory), size and "
            "location, and give samples of a different kind (e.g. air on a soil plate) their own normalization. "
            "Hover a well to highlight its sample; click (Shift/Cmd-click for more) to select. Changes apply to "
            "this analysis only: the RAW file is not changed."
        )
        intro.setWordWrap(True)
        root.addWidget(intro)

        split = QSplitter(Qt.Horizontal)
        split.setChildrenCollapsible(False)

        plate_box = QGroupBox("Plate")
        pl = QVBoxLayout(plate_box)
        plate = sheet_result.get("plate")
        n_wells = int(len(sheet_result.get("wells", [])))
        if plate:
            fmt = f"{plate[0] * plate[1]}-well plate ({plate[0]} x {plate[1]}), {n_wells} wells with data"
        else:
            fmt = "No well names (e.g. A1) in this file: plate view unavailable, use the sheet."
        self.lbl_plate_format = QLabel(fmt)
        self.lbl_plate_format.setWordWrap(True)
        pl.addWidget(self.lbl_plate_format)
        self.lbl_hover = QLabel(" ")
        self.lbl_hover.setObjectName("plateHoverInfo")
        pl.addWidget(self.lbl_hover)
        self.plate = PlateWidget()
        self.plate.set_plate(plate, sheet_result.get("wells"))
        self.plate.setVisible(bool(plate))
        self.plate.hovered.connect(lambda t: self.lbl_hover.setText(t or " "))
        self.plate.sampleClicked.connect(self._on_plate_clicked)
        pl.addWidget(self.plate, 1)
        legend = QLabel(
            "Colours: one hue per sample, darker = more concentrated, grey = control. "
            "White dot = changed sample."
        )
        legend.setWordWrap(True)
        pl.addWidget(legend)
        split.addWidget(plate_box)

        sheet_box = QGroupBox("Sample sheet")
        sl = QVBoxLayout(sheet_box)
        self.table = QTableWidget(0, len(self.COLS))
        self.table.setHorizontalHeaderLabels(self.COLS)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(
            QAbstractItemView.DoubleClicked | QAbstractItemView.EditKeyPressed | QAbstractItemView.AnyKeyPressed
        )
        hh = self.table.horizontalHeader()
        hh.setSectionResizeMode(QHeaderView.ResizeToContents)
        hh.setStretchLastSection(True)
        self.table.itemChanged.connect(self._on_item_changed)
        self.table.itemSelectionChanged.connect(self._on_table_selection)
        sl.addWidget(self.table, 1)

        edit_row = QHBoxLayout()
        dil_box = QGroupBox("Dilution and control of selected samples")
        dl = QVBoxLayout(dil_box)
        bulk = QHBoxLayout()
        self.in_bulk_dil = QLineEdit()
        self.in_bulk_dil.setPlaceholderText("dilution, e.g. 10")
        self.in_bulk_dil.setMaximumWidth(160)
        self.in_bulk_dil.returnPressed.connect(self._bulk_set_dilution)
        bulk.addWidget(self.in_bulk_dil)
        self.btn_bulk_dil = QPushButton("Set dilution")
        self.btn_bulk_dil.clicked.connect(self._bulk_set_dilution)
        bulk.addWidget(self.btn_bulk_dil)
        bulk.addStretch(1)
        dl.addLayout(bulk)
        bulk2 = QHBoxLayout()
        self.btn_bulk_ctrl = QPushButton("Mark as control")
        self.btn_bulk_ctrl.clicked.connect(lambda: self._bulk_set_control("Yes"))
        bulk2.addWidget(self.btn_bulk_ctrl)
        self.btn_bulk_sample = QPushButton("Mark as sample")
        self.btn_bulk_sample.clicked.connect(lambda: self._bulk_set_control("No"))
        bulk2.addWidget(self.btn_bulk_sample)
        bulk2.addStretch(1)
        dl.addLayout(bulk2)
        self.btn_bulk_reset = QPushButton("Reset selected to file values")
        self.btn_bulk_reset.setToolTip(
            "Dilution, control, type, size and location from the file; normalization from the RAW panel."
        )
        self.btn_bulk_reset.clicked.connect(self._bulk_reset)
        dl.addWidget(self.btn_bulk_reset, 0, Qt.AlignLeft)
        dl.addStretch(1)
        edit_row.addWidget(dil_box, 1)
        self.group_box = self._build_group_box()
        edit_row.addWidget(self.group_box, 1)
        self.norm_box = self._build_norm_box()
        self.norm_box.setVisible(bool(self._spec))
        edit_row.addWidget(self.norm_box, 2)

        # Sample sheet CSV export / import: in the bottom bar, next to Apply.
        self.btn_export = QPushButton("Export sheet CSV...")
        self.btn_export.clicked.connect(self._export_csv)
        self.btn_import = QPushButton("Import sheet CSV...")
        self.btn_import.clicked.connect(self._import_csv)

        split.addWidget(sheet_box)
        split.setStretchFactor(0, 1)
        split.setStretchFactor(1, 1)
        split.setSizes([560, 800])
        bottom = QWidget()
        bottom.setObjectName("CardBody")
        bottom_lay = QHBoxLayout(bottom)
        bottom_lay.setContentsMargins(0, 0, 0, 0)
        bottom_lay.addLayout(edit_row)
        # The editors' minimum width changes with the normalization method
        # (parameter labels). In a scroll area it can no longer force the whole
        # dialog to grow wider than the screen; a horizontal bar appears instead.
        # Smaller minimum widths than the app-wide style (combo 196 px, field
        # 160 px) for this editor only, so the three boxes fit a laptop screen.
        bottom.setStyleSheet(
            "QComboBox { min-width: 110px; } QLineEdit { min-width: 80px; }"
        )
        bottom_scroll = _HScrollArea()
        bottom_scroll.setObjectName("PlateEditScroll")
        bottom_scroll.setWidget(bottom)
        bottom_scroll.setWidgetResizable(True)
        bottom_scroll.setFrameShape(QFrame.NoFrame)
        bottom_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        bottom_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        bottom_scroll.viewport().setAutoFillBackground(False)
        vsplit = QSplitter(Qt.Vertical)
        vsplit.setChildrenCollapsible(False)
        vsplit.addWidget(split)
        vsplit.addWidget(bottom_scroll)
        vsplit.setStretchFactor(0, 3)
        vsplit.setStretchFactor(1, 1)
        vsplit.setSizes([560, 230])
        root.addWidget(vsplit, 1)
        self.lbl_status = QLabel(" ")
        self.lbl_status.setWordWrap(True)
        root.addWidget(self.lbl_status)

        warns = [str(w) for w in sheet_result.get("warnings", []) if str(w).strip()]
        if warns:
            lw = QLabel("File notes: " + " ; ".join(warns[:4]))
            lw.setWordWrap(True)
            root.addWidget(lw)

        self.buttons = QDialogButtonBox()
        self.btn_apply = self.buttons.addButton("Apply", QDialogButtonBox.AcceptRole)
        self.buttons.addButton(QDialogButtonBox.Cancel)
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        bottom_bar = QHBoxLayout()
        bottom_bar.addWidget(self.btn_export)
        bottom_bar.addWidget(self.btn_import)
        bottom_bar.addStretch(1)
        bottom_bar.addWidget(self.buttons)
        root.addLayout(bottom_bar)

        # Combo boxes size to a short text instead of their longest item, so the
        # editors fit narrow windows; the drop-down list still shows full names.
        for cb in (self.cb_bulk_type, self.cb_norm_type, self.cb_norm_method, self.cb_norm_protein):
            cb.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
            cb.setMinimumContentsLength(10)
        # The app style gives buttons a fixed minimum width that can be narrower
        # than their text; keep the full text so a narrow window scrolls instead.
        for btn in bottom.findChildren(QPushButton):
            btn.ensurePolished()
            btn.setMinimumWidth(btn.sizeHint().width())

        self._fill_table()
        self._refresh_plate()
        self._update_summary()
        protect_value_widgets(self)

    # ---- data helpers -------------------------------------------------
    def sheet(self) -> pd.DataFrame:
        return self._sheet.copy()

    def overrides(self) -> dict[str, dict[str, Any]]:
        return overrides_from_sheet(self._sheet)

    def _recompute_edited(self) -> None:
        self._sheet = recompute_edited(self._sheet)

    # ---- type / size / location editor -----------------------------------
    def _build_group_box(self) -> QGroupBox:
        box = QGroupBox("Type, size and location of selected samples")
        lay = QGridLayout(box)
        self.cb_bulk_type = QComboBox()
        for key in SAMPLE_TYPES:
            self.cb_bulk_type.addItem(SAMPLE_TYPE_LABELS[key], key)
        self.cb_bulk_type.setToolTip("Laboratory: no size and no location. Environmental: values from the file.")
        lay.addWidget(QLabel("Type"), 0, 0)
        lay.addWidget(self.cb_bulk_type, 0, 1)
        self.btn_bulk_type = QPushButton("Set type")
        self.btn_bulk_type.clicked.connect(self._bulk_set_type)
        lay.addWidget(self.btn_bulk_type, 0, 2)
        self.in_bulk_size = QLineEdit()
        self.in_bulk_size.setPlaceholderText("e.g. b5; empty = no size")
        self.in_bulk_size.returnPressed.connect(self._bulk_set_size)
        lay.addWidget(QLabel("Size"), 1, 0)
        lay.addWidget(self.in_bulk_size, 1, 1)
        self.btn_bulk_size = QPushButton("Set size")
        self.btn_bulk_size.clicked.connect(self._bulk_set_size)
        lay.addWidget(self.btn_bulk_size, 1, 2)
        self.in_bulk_loc = QLineEdit()
        self.in_bulk_loc.setPlaceholderText("e.g. site; empty = none")
        self.in_bulk_loc.returnPressed.connect(self._bulk_set_location)
        lay.addWidget(QLabel("Location"), 2, 0)
        lay.addWidget(self.in_bulk_loc, 2, 1)
        self.btn_bulk_loc = QPushButton("Set location")
        self.btn_bulk_loc.clicked.connect(self._bulk_set_location)
        lay.addWidget(self.btn_bulk_loc, 2, 2)
        lay.setColumnStretch(1, 1)
        lay.setRowStretch(3, 1)
        return box

    def _group_load_selection(self) -> None:
        rows = self._selected_rows()
        if not rows:
            return
        idx = self.cb_bulk_type.findData(str(self._sheet.iloc[rows[0]].get("Sample.type", "")))
        if idx >= 0:
            self.cb_bulk_type.setCurrentIndex(idx)

    def _bulk_set_type(self) -> None:
        rows = self._require_selection()
        if not rows:
            return
        key = str(self.cb_bulk_type.currentData() or "")
        self._sheet = set_sheet_sample_type(self._sheet, rows, key).reset_index(drop=True)
        self._after_change(rows, f"{len(rows)} sample(s) set to {SAMPLE_TYPE_LABELS.get(key, key)}.")

    def _bulk_set_size(self) -> None:
        rows = self._require_selection()
        if not rows:
            return
        size = normalize_size_value(self.in_bulk_size.text())
        for i in rows:
            self._sheet.at[i, "Size"] = size
        self._after_change(rows, f"Size set to {size} for {len(rows)} sample(s).")

    def _bulk_set_location(self) -> None:
        rows = self._require_selection()
        if not rows:
            return
        loc = normalize_location_value(self.in_bulk_loc.text())
        for i in rows:
            self._sheet.at[i, "Location"] = loc
        self._after_change(rows, f"Location set to {loc} for {len(rows)} sample(s).")

    # ---- normalization editor --------------------------------------------
    def _build_norm_box(self) -> QGroupBox:
        box = QGroupBox("Normalization of selected samples")
        v = QVBoxLayout(box)
        top = QHBoxLayout()
        self.cb_norm_type = QComboBox()
        for key, label, _methods in NORMALIZATION_TYPES:
            self.cb_norm_type.addItem(label, key)
        self.cb_norm_method = QComboBox()
        top.addWidget(QLabel("Type"))
        top.addWidget(self.cb_norm_type, 1)
        top.addWidget(QLabel("Method"))
        top.addWidget(self.cb_norm_method, 1)
        v.addLayout(top)
        self.protein_row = QWidget()
        self.protein_row.setObjectName("NormProteinRow")
        self.protein_row.setStyleSheet("#NormProteinRow { background: transparent; }")
        pr = QHBoxLayout(self.protein_row)
        pr.setContentsMargins(0, 0, 0, 0)
        self.cb_norm_protein = QComboBox()
        self.cb_norm_protein.addItem("Mass concentration + molar mass", "mass")
        self.cb_norm_protein.addItem("Molar concentration", "molar")
        pr.addWidget(QLabel("Protein amount input"))
        pr.addWidget(self.cb_norm_protein, 1)
        v.addWidget(self.protein_row)
        # Parameter fields, two label/field pairs per row.
        self.norm_param_host = QWidget()
        self.norm_param_host.setObjectName("NormParamHost")
        self.norm_param_host.setStyleSheet("#NormParamHost { background: transparent; }")
        self.norm_param_grid = QGridLayout(self.norm_param_host)
        self.norm_param_grid.setContentsMargins(0, 0, 0, 0)
        self.norm_param_grid.setColumnStretch(1, 1)
        self.norm_param_grid.setColumnStretch(3, 1)
        v.addWidget(self.norm_param_host)
        self._param_labels: dict[str, str] = {}
        row = QHBoxLayout()
        self.lbl_norm_unit = QLabel(" ")
        row.addWidget(self.lbl_norm_unit)
        row.addStretch(1)
        self.btn_norm_apply = QPushButton("Apply to selected")
        self.btn_norm_apply.clicked.connect(self._norm_apply)
        row.addWidget(self.btn_norm_apply)
        self.btn_norm_run = QPushButton("Use run settings")
        self.btn_norm_run.setToolTip("Selected samples follow the method and parameters of the RAW panel again.")
        self.btn_norm_run.clicked.connect(self._norm_use_run)
        row.addWidget(self.btn_norm_run)
        v.addLayout(row)
        self.cb_norm_type.currentIndexChanged.connect(self._norm_on_type_changed)
        self.cb_norm_method.currentIndexChanged.connect(self._norm_on_method_changed)
        self.cb_norm_protein.currentIndexChanged.connect(self._norm_on_method_changed)
        self._norm_prefill: dict[str, Any] = {}
        if self._spec:
            self._norm_load(str(self._spec.get("run_method") or "mass_extraction_nm"), {})
        return box

    def _norm_method(self) -> str:
        return str(self.cb_norm_method.currentData() or "")

    def _norm_on_type_changed(self, *_args: Any) -> None:
        if self._sync:
            return
        was = self._sync
        self._sync = True
        try:
            self.cb_norm_method.clear()
            for m in methods_of_type(str(self.cb_norm_type.currentData() or "")):
                self.cb_norm_method.addItem(METHOD_SHORT_LABELS.get(m, m), m)
        finally:
            self._sync = was
        self._norm_on_method_changed()

    def _norm_fields(self, method: str) -> list[tuple[str, str]]:
        fields = self._spec.get("fields", {}) if self._spec else {}
        if method == "protein_molecules_nn" and str(self.cb_norm_protein.currentData() or "mass") == "molar":
            return list(fields.get("protein_molecules_nn:molar", []))
        return list(fields.get(method, []))

    def _norm_on_method_changed(self, *_args: Any) -> None:
        if self._sync:
            return
        method = self._norm_method()
        self.protein_row.setVisible(method == "protein_molecules_nn")
        # Keep values typed so far when switching method.
        for field, ed in self._param_edits.items():
            self._norm_prefill[field] = ed.text().strip()
        while self.norm_param_grid.count():
            it = self.norm_param_grid.takeAt(0)
            wdg = it.widget()
            if wdg is not None:
                wdg.hide()
                wdg.setParent(None)
                wdg.deleteLater()
        self._param_edits = {}
        self._param_labels = {}
        run_params = self._spec.get("run_params", {}) if self._spec else {}
        for n, (field, label) in enumerate(self._norm_fields(method)):
            ed = QLineEdit()
            val = self._norm_prefill.get(field, run_params.get(field, ""))
            try:
                ed.setText(f"{float(val):g}")
            except (TypeError, ValueError):
                ed.setText("" if val is None else str(val))
            r, c = divmod(n, 2)
            lbl = QLabel(label)
            lbl.setWordWrap(True)
            self.norm_param_grid.addWidget(lbl, r, c * 2)
            self.norm_param_grid.addWidget(ed, r, c * 2 + 1)
            self._param_edits[field] = ed
            self._param_labels[field] = label
        if not self._param_edits and method:
            lbl = QLabel("No parameters: uses the droplet volume of the RAW panel.")
            lbl.setWordWrap(True)
            self.norm_param_grid.addWidget(lbl, 0, 0, 1, 4)
        unit = (self._spec.get("method_units", {}) if self._spec else {}).get(method, "")
        self.lbl_norm_unit.setText(f"Result unit: {unit}" if unit else " ")

    def _norm_load(self, method: str, params: dict[str, Any]) -> None:
        """Show one sample's (or the run's) normalization in the editor."""
        run_params = dict(self._spec.get("run_params", {})) if self._spec else {}
        self._norm_prefill = {**run_params, **dict(params or {})}
        self._param_edits = {}
        tkey = type_of_method(method) or "soil"
        mode = str(self._norm_prefill.get("protein_input_mode") or "mass")
        was = self._sync
        self._sync = True
        try:
            self.cb_norm_type.setCurrentIndex(max(0, self.cb_norm_type.findData(tkey)))
            self.cb_norm_method.clear()
            for m in methods_of_type(tkey):
                self.cb_norm_method.addItem(METHOD_SHORT_LABELS.get(m, m), m)
            self.cb_norm_method.setCurrentIndex(max(0, self.cb_norm_method.findData(method)))
            self.cb_norm_protein.setCurrentIndex(max(0, self.cb_norm_protein.findData(mode)))
        finally:
            self._sync = was
        self._norm_on_method_changed()

    def _norm_load_selection(self) -> None:
        if not self._spec:
            return
        rows = self._selected_rows()
        if not rows:
            return
        r = self._sheet.iloc[rows[0]]
        params = dict(r.get("Normalization.params") or {}) if bool(r.get("Normalization.custom", False)) else {}
        self._norm_load(str(r["Normalization.method"]), params)

    def _norm_apply(self) -> None:
        rows = self._require_selection()
        if not rows:
            return
        method = self._norm_method()
        if not method:
            self._update_summary("Choose a method first.")
            return
        params: dict[str, Any] = {}
        for field, ed in self._param_edits.items():
            try:
                v = parse_positive_value(ed.text())
            except ValueError as exc:
                self._update_summary(f"Not applied: {self._param_labels.get(field, field)} {exc}.")
                return
            if field == "air_filter_fraction_x" and v > 1:
                self._update_summary("Not applied: filter fraction x must be <= 1.")
                return
            params[field] = v
        if method == "protein_molecules_nn":
            params["protein_input_mode"] = str(self.cb_norm_protein.currentData() or "mass")
        for i in rows:
            self._sheet.at[i, "Normalization.custom"] = True
            self._sheet.at[i, "Normalization.method"] = method
            self._sheet.at[i, "Normalization.type"] = type_of_method(method) or ""
            self._sheet.at[i, "Normalization.params"] = dict(params)
        label = f"{TYPE_LABELS.get(type_of_method(method) or '', '')}: {METHOD_SHORT_LABELS.get(method, method)}"
        self._after_change(rows, f"{label} applied to {len(rows)} sample(s).")

    def _norm_use_run(self) -> None:
        rows = self._require_selection()
        if not rows:
            return
        run_method = str(self._spec.get("run_method") or "mass_extraction_nm")
        for i in rows:
            self._clear_own_normalization(i, run_method)
        self._after_change(rows, f"{len(rows)} sample(s) follow the run settings.")
        self._norm_load_selection()

    def _clear_own_normalization(self, i: int, run_method: str | None = None) -> None:
        rm = run_method or str(self._spec.get("run_method") or self._sheet.at[i, "Normalization.method"])
        self._sheet.at[i, "Normalization.custom"] = False
        self._sheet.at[i, "Normalization.method"] = rm
        self._sheet.at[i, "Normalization.type"] = type_of_method(rm) or ""
        self._sheet.at[i, "Normalization.params"] = {}

    def _source_text(self, row: pd.Series) -> str:
        src = str(row.get("Dilution.source", ""))
        label = {"name": "name", "column": "column", "default": "default"}.get(src, src)
        txt = f"{_fmt_d(row['Dilution.from_file'])} ({label})"
        if bool(row.get("Dilution.mixed", False)):
            txt += ", mixed"
        return txt

    def _fill_table(self) -> None:
        self._sync = True
        try:
            self.table.setRowCount(len(self._sheet))
            for i, row in self._sheet.iterrows():
                vals = [
                    str(row["Sample.name"]),
                    str(row["Partition"]),
                    str(row["Wells"]),
                    str(row["Sample"]),
                    "",
                    "",
                    "",
                    _fmt_d(row["Dilution.factor"]),
                    self._source_text(row),
                    "",
                    "",
                    "",
                    "",
                ]
                for c, v in enumerate(vals):
                    it = QTableWidgetItem(v)
                    flags = Qt.ItemIsSelectable | Qt.ItemIsEnabled
                    if c == self.C_DIL:
                        flags |= Qt.ItemIsEditable
                        it.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                    if c in (self.C_SIZE, self.C_LOC):
                        flags |= Qt.ItemIsEditable
                        it.setToolTip("Double-click to edit; empty = none.")
                    if c == self.C_CTRL:
                        flags |= Qt.ItemIsUserCheckable
                        it.setToolTip(f"From file: {row['Control.from_file']}")
                    if c == self.C_SRC:
                        it.setToolTip(
                            "Dilution the analysis uses without corrections: read from a mapped column, "
                            "parsed from the sample name, or the default 1."
                        )
                    it.setFlags(flags)
                    self.table.setItem(int(i), c, it)
                self._update_row(int(i))
        finally:
            self._sync = False

    def _update_row(self, i: int) -> None:
        row = self._sheet.iloc[i]
        was = self._sync
        self._sync = True
        try:
            stype = str(row.get("Sample.type", ""))
            type_it = self.table.item(i, self.C_TYPE)
            type_it.setText(SAMPLE_TYPE_LABELS.get(stype, stype))
            type_it.setToolTip(f"From file: {SAMPLE_TYPE_LABELS.get(str(row.get('Sample.type.from_file', '')), '')}")
            size_txt = str(row.get("Size", NO_SIZE))
            self.table.item(i, self.C_SIZE).setText("" if size_txt == NO_SIZE else size_txt)
            loc_txt = str(row.get("Location", NO_LOCATION))
            self.table.item(i, self.C_LOC).setText("" if loc_txt == NO_LOCATION else loc_txt)
            self.table.item(i, self.C_DIL).setText(_fmt_d(row["Dilution.factor"]))
            ctrl_it = self.table.item(i, self.C_CTRL)
            ctrl_it.setCheckState(Qt.Checked if str(row["Control"]) == "Yes" else Qt.Unchecked)
            ctrl_it.setText("Yes" if str(row["Control"]) == "Yes" else "No")
            method = str(row.get("Normalization.method", ""))
            custom = bool(row.get("Normalization.custom", False))
            tlabel = TYPE_LABELS.get(type_of_method(method) or "", "")
            norm_it = self.table.item(i, self.C_NORM)
            norm_it.setText(METHOD_SHORT_LABELS.get(method, method) + ("" if custom else " (run)"))
            params = dict(row.get("Normalization.params") or {}) if custom else {}
            norm_it.setToolTip(
                f"Type: {tlabel}\n"
                + (", ".join(f"{k} = {v}" for k, v in params.items()) if params else "Method and parameters of the RAW panel")
            )
            f_norm = norm_it.font()
            f_norm.setBold(custom)
            norm_it.setFont(f_norm)
            unit = (self._spec.get("method_units", {}) if self._spec else {}).get(method, "")
            self.table.item(i, self.C_UNIT).setText(unit)
            st = self.table.item(i, self.C_STATUS)
            st.setText("changed" if bool(row["edited"]) else "")
            f = st.font()
            f.setBold(bool(row["edited"]))
            st.setFont(f)
        finally:
            self._sync = was

    def _refresh_plate(self) -> None:
        edited = set(self._sheet.loc[self._sheet["edited"].astype(bool), "Sample.name"].astype(str))
        self.plate.set_sheet_state(sample_colors(self._sheet), edited)

    def _update_summary(self, extra: str = "") -> None:
        n_edit = int(self._sheet["edited"].astype(bool).sum())
        n_ctrl = int((self._sheet["Control"] == "Yes").sum())
        n_own = int(self._sheet.get("Normalization.custom", pd.Series(dtype=bool)).astype(bool).sum())
        txt = f"{len(self._sheet)} samples, {n_ctrl} controls, {n_edit} changed ({n_own} with own normalization)."
        if extra:
            txt = f"{extra}  {txt}"
        self.lbl_status.setText(txt)

    def _after_change(self, rows: list[int], extra: str = "") -> None:
        self._recompute_edited()
        for i in rows:
            self._update_row(i)
        self._refresh_plate()
        self._update_summary(extra)

    # ---- selection -----------------------------------------------------
    def _selected_rows(self) -> list[int]:
        return sorted({idx.row() for idx in self.table.selectionModel().selectedRows()})

    def _on_table_selection(self) -> None:
        if self._sync:
            return
        names = {str(self._sheet.iloc[i]["Sample.name"]) for i in self._selected_rows()}
        self.plate.set_selected(names)
        self._norm_load_selection()
        self._group_load_selection()

    def _on_plate_clicked(self, name: str, additive: bool) -> None:
        hits = self._sheet.index[self._sheet["Sample.name"].astype(str) == name].tolist()
        if not hits:
            return
        i = int(hits[0])
        sm = self.table.selectionModel()
        current = set(self._selected_rows())
        if additive:
            current ^= {i}
        else:
            current = {i}
        self._sync = True
        try:
            self.table.clearSelection()
            for r in sorted(current):
                sm.select(self.table.model().index(r, 0), sm.SelectionFlag.Select | sm.SelectionFlag.Rows)
        finally:
            self._sync = False
        if current:
            self.table.scrollToItem(self.table.item(i, 0))
        self.plate.set_selected({str(self._sheet.iloc[r]["Sample.name"]) for r in current})
        self._norm_load_selection()
        self._group_load_selection()

    # ---- edits -----------------------------------------------------------
    def _on_item_changed(self, item: QTableWidgetItem) -> None:
        if self._sync:
            return
        i = item.row()
        if item.column() == self.C_DIL:
            try:
                d = parse_dilution_value(item.text())
            except ValueError as exc:
                self._update_row(i)
                self._update_summary(f"Not applied: {exc}.")
                return
            self._sheet.at[i, "Dilution.factor"] = d
            self._after_change([i])
        elif item.column() == self.C_CTRL:
            self._sheet.at[i, "Control"] = "Yes" if item.checkState() == Qt.Checked else "No"
            self._after_change([i])
        elif item.column() == self.C_SIZE:
            self._sheet.at[i, "Size"] = normalize_size_value(item.text())
            self._after_change([i])
        elif item.column() == self.C_LOC:
            self._sheet.at[i, "Location"] = normalize_location_value(item.text())
            self._after_change([i])

    def _require_selection(self) -> list[int]:
        rows = self._selected_rows()
        if not rows:
            self._update_summary("Select one or more samples first (plate or table).")
        return rows

    def _bulk_set_dilution(self) -> None:
        rows = self._require_selection()
        if not rows:
            return
        try:
            d = parse_dilution_value(self.in_bulk_dil.text())
        except ValueError as exc:
            self._update_summary(f"Not applied: {exc}.")
            return
        for i in rows:
            self._sheet.at[i, "Dilution.factor"] = d
        self._after_change(rows, f"Dilution set to {d:g} for {len(rows)} sample(s).")

    def _bulk_set_control(self, flag: str) -> None:
        rows = self._require_selection()
        if not rows:
            return
        for i in rows:
            self._sheet.at[i, "Control"] = flag
        self._after_change(rows, f"{len(rows)} sample(s) marked as {'control' if flag == 'Yes' else 'sample'}.")

    def _bulk_reset(self) -> None:
        rows = self._require_selection()
        if not rows:
            return
        for i in rows:
            self._sheet.at[i, "Dilution.factor"] = self._sheet.at[i, "Dilution.from_file"]
            self._sheet.at[i, "Control"] = self._sheet.at[i, "Control.from_file"]
            for eff in ("Sample.type", "Size", "Location"):
                if f"{eff}.from_file" in self._sheet.columns:
                    self._sheet.at[i, eff] = self._sheet.at[i, f"{eff}.from_file"]
            self._clear_own_normalization(i)
        self._after_change(rows, f"{len(rows)} sample(s) reset to file values and run settings.")
        self._norm_load_selection()

    # ---- CSV ---------------------------------------------------------------
    def _export_csv(self) -> None:
        stem = Path(self._file_name).stem if self._file_name else "raw"
        path, _ = QFileDialog.getSaveFileName(self, "Export sample sheet", f"{stem}__sample_sheet.csv", "CSV (*.csv)")
        if not path:
            return
        try:
            sheet_to_export_table(self._sheet).to_csv(path, index=False)
        except Exception as exc:
            QMessageBox.critical(self, "Export sample sheet", f"Could not save:\n{path}\n\n{exc}")
            return
        self._update_summary(f"Saved {Path(path).name}.")

    def _import_csv(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "Import sample sheet", "", "Tables (*.csv *.tsv *.txt *.xlsx *.xls)")
        if not path:
            return
        try:
            imported = read_table_from_path(Path(path))
            new_sheet, msgs = apply_imported_sheet(self._sheet, imported)
        except Exception as exc:
            QMessageBox.critical(self, "Import sample sheet", f"Could not import:\n{path}\n\n{exc}")
            return
        self._sheet = new_sheet.reset_index(drop=True)
        self._after_change(list(range(len(self._sheet))), " ".join(msgs))
