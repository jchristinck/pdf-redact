"""The documents of the input folder and the list that shows them."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from PySide6.QtCore import (
    QAbstractTableModel,
    QEvent,
    QModelIndex,
    QRect,
    QSize,
    QSortFilterProxyModel,
    Qt,
    Signal,
)
from PySide6.QtGui import QColor, QPalette
from PySide6.QtWidgets import (
    QApplication,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionButton,
    QStyleOptionViewItem,
)

from .detect import file_stem, find_isins, parse_date

CHECK, FILE, STATUS, BANK, KIND, ISINS, DATE, NAME = range(8)
FIELD = {BANK: "bank", KIND: "kind", ISINS: "isins", DATE: "date"}
DOC = Qt.ItemDataRole.UserRole + 2
# level: (on a light, on a dark background)
COLORS = {
    "done": ("#1a7f37", "#56d364"), "warn": ("#9a6700", "#e3b341"), "error": ("#cf222e", "#ff7b72"),
}
READING = "reading …"


@dataclass(eq=False)
class Doc:
    path: Path
    label: str
    checked: bool = False  # only ever set by the user
    digest: str = ""
    bank: str = ""
    kind: str = ""
    isins: list[str] = field(default_factory=list)
    date: str = ""
    password: str = ""
    locked: bool = False
    edited: set[str] = field(default_factory=set)  # fields corrected by hand
    doubts: dict[str, str] = field(default_factory=dict)  # field -> what to check
    earlier: "Doc | None" = None  # the same file before the list was reloaded
    unsaved: bool = False  # corrected after the last run
    todo: bool = False  # readable, and there is no up-to-date result
    written: Path | None = None
    status: str = READING
    level: str = ""

    @property
    def stem(self) -> str:
        return file_stem(self.bank or "Broker missing", self.kind, self.isins, self.date)

    @property
    def new_name(self) -> str:
        if self.written:
            return self.written.name
        return f"{self.stem}.pdf" if self.kind else ""

    @property
    def open_points(self) -> list[str]:
        return [text for name, text in self.doubts.items() if name not in self.edited]

    @property
    def unusable(self) -> bool:
        """Locked or damaged; a document that is still being read is not."""
        return self.level == "error" and not self.digest

    def show_ready(self) -> None:
        if self.open_points:
            self.show("please check: " + ", ".join(self.open_points), "warn")
        else:
            self.show("ready")

    def show(self, status: str, level: str = "") -> None:
        self.status, self.level = status, level


def level_color(level: str, palette: QPalette) -> QColor:
    dark = palette.base().color().lightness() < 128
    return QColor(COLORS[level][dark]) if level else palette.placeholderText().color()


class DocModel(QAbstractTableModel):
    edited = Signal(object)

    def __init__(self) -> None:
        super().__init__()
        self.docs: list[Doc] = []

    def reset(self, docs: list[Doc]) -> None:
        self.beginResetModel()
        self.docs = docs
        self.endResetModel()

    def refresh(self, doc: Doc) -> None:
        if doc in self.docs:
            row = self.docs.index(doc)
            self.dataChanged.emit(self.index(row, 0), self.index(row, NAME))

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self.docs)

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:
        return 0 if parent.isValid() else NAME + 1

    def flags(self, index):
        flags = Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable
        if index.column() == CHECK:
            flags |= Qt.ItemFlag.ItemIsUserCheckable
        return flags

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        doc, column = self.docs[index.row()], index.column()
        if role == DOC:
            return doc
        if role == Qt.ItemDataRole.CheckStateRole and column == CHECK:
            return Qt.CheckState.Checked if doc.checked else Qt.CheckState.Unchecked
        if column == CHECK and role == Qt.ItemDataRole.ToolTipRole:
            return "\n".join(filter(None, (doc.label, doc.status, doc.new_name)))
        if column == CHECK and role == Qt.ItemDataRole.AccessibleTextRole:
            return f"{doc.label}, {doc.status}"
        if column != CHECK and role in (Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.EditRole):
            return {
                FILE: doc.label, BANK: doc.bank, KIND: doc.kind, ISINS: ", ".join(doc.isins),
                DATE: doc.date, NAME: doc.new_name, STATUS: doc.status,
            }[column]
        return None

    def setData(self, index, value, role=Qt.ItemDataRole.EditRole):
        doc, column = self.docs[index.row()], index.column()
        if role == Qt.ItemDataRole.CheckStateRole and column == CHECK:
            if doc.unusable:
                return False
            doc.checked = Qt.CheckState(value) == Qt.CheckState.Checked
        elif role == Qt.ItemDataRole.EditRole and column in FIELD:
            before = (doc.bank, doc.kind, doc.isins, doc.date)
            if column == BANK:
                doc.bank = value.strip()
            elif column == KIND:
                doc.kind = value.strip() or doc.kind
            elif column == DATE:
                day = parse_date(value)
                if value.strip() and not day:
                    return False
                doc.date = day
            else:
                isins = find_isins(value.upper())
                if set(re.split(r"[\s,;/+]+", value.upper())) - {"", *isins}:
                    return False
                doc.isins = isins
            if (doc.bank, doc.kind, doc.isins, doc.date) != before:
                doc.edited.add(FIELD[column])
                self.edited.emit(doc)
        else:
            return False
        self.refresh(doc)
        return True


# Name in the window -> which documents are shown
FILTERS = {
    "All documents": lambda doc: True,
    "To do": lambda doc: doc.todo,
    "Please check": lambda doc: doc.level == "warn",
    "Problems": lambda doc: doc.level == "error",
    "Done": lambda doc: bool(doc.written) and not doc.todo,
}


class DocFilter(QSortFilterProxyModel):
    def __init__(self, model: DocModel) -> None:
        super().__init__()
        self.text = ""
        self.group = "All documents"
        # The chosen document stays in the list, also if a correction changes its status.
        # Otherwise the next correction would go to its neighbour.
        self.keep: Doc | None = None
        self.setFilterKeyColumn(-1)
        self.setSourceModel(model)

    def choose(self, text: str, group: str) -> None:
        self.text, self.group = text.strip().casefold(), group
        self.invalidate()

    def filterAcceptsRow(self, row, _parent):
        doc = self.sourceModel().docs[row]
        words = " ".join((doc.label, doc.new_name, doc.status)).casefold()
        return doc is self.keep or self.text in words and FILTERS[self.group](doc)

    def shown(self) -> list[Doc]:
        return [self.index(row, CHECK).data(DOC) for row in range(self.rowCount())]


class DocDelegate(QStyledItemDelegate):
    """A document in two lines: file name, then status and what was recognised."""

    LEFT, SPACE = 34, 7

    def sizeHint(self, option, _index):
        return QSize(120, option.fontMetrics.height() * 2 + 2 * self.SPACE + 2)

    def paint(self, painter, option, index):
        doc: Doc = index.data(DOC)
        option = QStyleOptionViewItem(option)
        style = option.widget.style() if option.widget else QApplication.style()
        painter.save()
        # Drawn here, because some styles hardly mark the chosen row.
        accent = option.palette.color(QPalette.ColorRole.Highlight)
        if option.state & QStyle.StateFlag.State_Selected:
            painter.fillRect(option.rect, QColor(accent.red(), accent.green(), accent.blue(), 60))
            painter.fillRect(QRect(option.rect.topLeft(), QSize(3, option.rect.height())), accent)
        elif option.state & QStyle.StateFlag.State_MouseOver:
            painter.fillRect(option.rect, QColor(accent.red(), accent.green(), accent.blue(), 20))

        box = QStyleOptionButton()
        size = style.pixelMetric(QStyle.PixelMetric.PM_IndicatorWidth)
        box.rect = QRect(option.rect.left() + (self.LEFT - size) // 2,
                         option.rect.center().y() - size // 2, size, size)
        box.palette = option.palette
        box.state = QStyle.StateFlag.State_On if doc.checked else QStyle.StateFlag.State_Off
        if not doc.unusable:
            box.state |= QStyle.StateFlag.State_Enabled
        style.drawPrimitive(
            QStyle.PrimitiveElement.PE_IndicatorCheckBox, box, painter, option.widget)

        line = option.fontMetrics.height()
        area = option.rect.adjusted(self.LEFT, self.SPACE, -10, 0)
        area.setHeight(line)
        painter.setPen(option.palette.color(QPalette.ColorRole.Text))
        painter.drawText(area, Qt.AlignmentFlag.AlignVCenter, option.fontMetrics.elidedText(
            doc.label, Qt.TextElideMode.ElideMiddle, area.width()))

        area.translate(0, line + 2)
        known = " · ".join(filter(None, (doc.bank, doc.kind, doc.date)))
        details = " · ".join(filter(None, (doc.status, known)))
        painter.setPen(level_color(doc.level, option.palette))
        painter.drawText(area, Qt.AlignmentFlag.AlignVCenter, option.fontMetrics.elidedText(
            details, Qt.TextElideMode.ElideRight, area.width()))
        painter.restore()

    def editorEvent(self, event, model, option, index):
        """A click on the check mark, or the space bar."""
        clicked = (event.type() == QEvent.Type.MouseButtonRelease
                   and event.button() == Qt.MouseButton.LeftButton
                   and event.position().x() < option.rect.left() + self.LEFT)
        pressed = event.type() == QEvent.Type.KeyPress and event.key() == Qt.Key.Key_Space
        if not (clicked or pressed):
            return False
        new = Qt.CheckState.Unchecked if index.data(DOC).checked else Qt.CheckState.Checked
        return model.setData(index, new.value, Qt.ItemDataRole.CheckStateRole)
