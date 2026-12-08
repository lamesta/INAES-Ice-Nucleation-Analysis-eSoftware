"""Guard against accidental value changes by mouse wheel / trackpad.

Spin boxes, combo boxes and sliders change their value when a wheel event lands on
them, which easily happens while scrolling a settings panel. The guard is installed
on each of those widgets (``protect_value_widgets``): it blocks the wheel event and
leaves it unaccepted, so Qt propagates it to the parent widgets and the enclosing
scroll area keeps scrolling while the value stays untouched. Values are still edited
by typing, by the +/- arrows, by dragging a slider handle or by opening a combo box.

The filter is deliberately per widget and never installed on the QApplication: with
PySide6 an application-wide Python event filter must wrap every object that receives
an event, including objects being destroyed, and that crashes INAES (verified: even a
filter that only returns False segfaults while switching tabs).
"""

from __future__ import annotations

from PySide6.QtCore import QCoreApplication, QEvent, QObject
from PySide6.QtWidgets import (
    QAbstractScrollArea,
    QAbstractSlider,
    QAbstractSpinBox,
    QComboBox,
    QWidget,
)

_GUARDED_TYPES = (QAbstractSpinBox, QComboBox, QAbstractSlider)
_PROTECTED_PROPERTY = "_inaes_wheel_guarded"


class WheelValueGuard(QObject):
    """Event filter installed on individual value widgets."""

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:  # type: ignore[override]
        if event.type() == QEvent.Type.Wheel:
            # Not delivered to the value widget and left unaccepted: Qt offers the
            # event to the parent widgets, up to the scroll area. Open combo box
            # popups are separate item views, so their list still scrolls.
            event.ignore()
            return True
        return False


_guard: WheelValueGuard | None = None


def _shared_guard() -> WheelValueGuard:
    global _guard
    if _guard is None:
        _guard = WheelValueGuard(QCoreApplication.instance())
    return _guard


def _is_scroll_bar(widget: QWidget) -> bool:
    # Scroll bars belong to scroll areas: the wheel must keep working on them.
    parent = widget.parentWidget()
    if parent is None:
        return False
    return isinstance(parent, QAbstractScrollArea) or isinstance(parent.parentWidget(), QAbstractScrollArea)


def protect_value_widgets(root: QWidget | None) -> int:
    """Install the wheel guard on every value widget under ``root`` (idempotent).

    Returns the number of widgets newly protected.
    """
    if root is None:
        return 0
    guard = _shared_guard()
    candidates: list[QWidget] = []
    if isinstance(root, _GUARDED_TYPES):
        candidates.append(root)
    for cls in _GUARDED_TYPES:
        candidates.extend(root.findChildren(cls))
    added = 0
    for widget in candidates:
        if bool(widget.property(_PROTECTED_PROPERTY)):
            continue
        if isinstance(widget, QAbstractSlider) and _is_scroll_bar(widget):
            continue
        widget.installEventFilter(guard)
        widget.setProperty(_PROTECTED_PROPERTY, True)
        added += 1
    return added
