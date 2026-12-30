"""Window: documents on the left, preview in the middle, details and words on the right."""

from __future__ import annotations

import hashlib
import os
import sys
import time
from collections import deque
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pymupdf
from PySide6.QtCore import QEventLoop, QLockFile, QModelIndex, QObject, Qt, QTimer, Signal, Slot
from PySide6.QtGui import QImage, QKeySequence, QPainter, QPalette, QShortcut
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QCompleter,
    QFileDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListView,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMenu,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSplitter,
    QStyle,
    QTabWidget,
    QToolButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from . import engine, errorlog, work
from .detect import KINDS, Broker, Detection, date_spellings, load_brokers, parse_date
from .documents import (
    BANK,
    CHECK,
    DATE,
    DOC,
    FIELD,
    FILTERS,
    ISINS,
    KIND,
    READING,
    Doc,
    DocDelegate,
    DocFilter,
    DocModel,
    level_color,
)
from .store import FIELDS, ROOT, Result, Store, inside, list_pdfs
from .viewer import PageArea

CATEGORY, WORD = Qt.ItemDataRole.UserRole, Qt.ItemDataRole.UserRole + 1
OTHER_WORDS = "Other words / Weitere Wörter"
# Not a category of the store, which has a list of its own for these.
WITH_VALUE = "Words with the value behind them / Wörter mit dem Wert dahinter"
ROWS = "Rows of tables, by their first column / Tabellenzeilen, nach der ersten Spalte"
# Other versions move text under the black bars, see requirements.txt.
PYMUPDF = "1.28.2"
NO_DOCUMENT = "Choose a document on the left to see its preview."
CREATING = "Creating preview …"
PATIENCE = 10  # seconds that a document in progress may take after the window is closed
STYLE = """
#start { background: palette(highlight); color: palette(highlighted-text); border: none;
         border-radius: 6px; padding: 9px; font-weight: 600; }
#start:disabled { background: palette(button); color: palette(placeholder-text); }
#info, #info > QWidget, #info QLabel { background: transparent; }
#title { font-size: 11pt; font-weight: 600; }
#hint { color: palette(placeholder-text); }
"""


# --- Work outside the window thread ----------------------------------------


class Worker(QObject):
    """Runs jobs one after the other: in a thread, which hands everything that touches
    PyMuPDF to a second process with "in_helper"."""

    finished = Signal(object, object, object)

    def __init__(self) -> None:
        super().__init__()
        self.pool = ThreadPoolExecutor(max_workers=1)
        self.helper = work.Helper()
        self.urgent: deque = deque()
        self.waiting: deque = deque()
        self.jobs: set[Future] = set()  # not finished yet
        self.finished.connect(self.deliver)

    def run(self, job: Callable[[], Any], then: Callable[[Any, Exception | None], None],
            urgent: bool = False) -> None:
        """Urgent jobs overtake those that are still waiting."""
        (self.urgent if urgent else self.waiting).append((job, then))
        future = self.pool.submit(self.next_job)
        self.jobs.add(future)
        future.add_done_callback(self.jobs.discard)

    def in_helper(self, job: Callable, *args: Any) -> Any:
        """Only within a job. The function and its arguments must be picklable."""
        return self.helper.run(ROOT, job, *args)

    def next_job(self) -> None:
        job, then = (self.urgent or self.waiting).popleft()
        result, error = None, None
        try:
            result = job()
        except Exception as exc:
            error = exc
            if not isinstance(exc, engine.NotSafe) and not getattr(exc, "logged", False):
                errorlog.write(exc, ROOT)
        self.finished.emit(then, result, error)

    @Slot(object, object, object)
    def deliver(self, then: Callable, result: Any, error: Exception | None) -> None:
        then(result, error)

    def stop(self) -> None:
        self.finished.disconnect()
        self.pool.shutdown(wait=False, cancel_futures=True)
        end = time.monotonic() + PATIENCE
        while self.jobs and time.monotonic() < end:
            QApplication.processEvents(QEventLoop.ProcessEventsFlag.ExcludeUserInputEvents)
            time.sleep(0.01)
        if self.jobs:
            self.helper.kill()
        self.pool.shutdown(wait=True)
        self.helper.stop()


def message(error: Exception) -> str:
    if isinstance(error, engine.NotSafe):
        return str(error)
    if isinstance(error, pymupdf.FileDataError | pymupdf.EmptyFileError):
        return "Not a readable PDF file."
    if isinstance(error, OSError):
        return f"File not accessible: {error.strerror or error}"
    return f"Unexpected error: {type(error).__name__}, see {errorlog.NAME}"


def as_image(picture: work.Picture) -> QImage:
    # The copy owns its memory.
    return QImage(*picture, QImage.Format.Format_RGB888).copy()


class Choice(QComboBox):
    """A drop-down list that also accepts names that are not in it."""

    def __init__(self, choices: list[str]) -> None:
        super().__init__(editable=True, insertPolicy=QComboBox.InsertPolicy.NoInsert)
        self.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.setMinimumContentsLength(12)
        self.addItems(choices)
        # As a list below the field. Within the field it would turn "Example" into
        # "Example Broker" unasked.
        self.completer().setCompletionMode(QCompleter.CompletionMode.PopupCompletion)

    def wheelEvent(self, event) -> None:
        event.ignore()  # must not change a value in passing


class Title(QLabel):
    """Leaves out the middle of a text that does not fit."""

    def __init__(self, text: str) -> None:
        super().__init__(text)
        self.setObjectName("title")
        self.setMinimumWidth(60)

    def paintEvent(self, _event) -> None:
        QPainter(self).drawText(self.rect(), Qt.AlignmentFlag.AlignVCenter, self.fontMetrics()
                                .elidedText(self.text(), Qt.TextElideMode.ElideMiddle, self.width()))


def heading(text: str) -> QLabel:
    label = QLabel(text)
    label.setObjectName("title")
    return label


def hint(text: str) -> QLabel:
    label = QLabel(text, wordWrap=True)
    label.setObjectName("hint")
    return label


# --- Window ----------------------------------------------------------------


class Window(QMainWindow):
    def __init__(self, store: Store) -> None:
        super().__init__()
        self.store = store
        self.worker = Worker()
        self.preview_request = 0
        self.preview_data = b""  # the document in the preview
        self.preview_doc: Doc | None = None
        self.preview_place = (0.0, 0.0)
        self.pending = 0
        self.total = 0
        self.failed = 0
        self.unread = 0
        self.cancelled = False
        self.closing = False
        self.setWindowTitle("PDF Redact")
        self.resize(1500, 900)
        self.setStyleSheet(STYLE)

        self.brokers: list[Broker] = []
        self.model = DocModel()
        self.model.edited.connect(self.doc_edited)
        self.shown = DocFilter(self.model)

        self.preview_timer = QTimer(self, singleShot=True, interval=250)
        self.preview_timer.timeout.connect(self.load_preview)
        self.count_timer = QTimer(self, singleShot=True, interval=30)
        self.count_timer.timeout.connect(self.show_counts)
        self.model.dataChanged.connect(self.data_changed)

        self.summary = QLabel()
        self.statusBar().addWidget(self.summary, 1)
        splitter = QSplitter(childrenCollapsible=False)
        splitter.addWidget(self.build_documents())
        splitter.addWidget(self.build_preview())
        splitter.addWidget(self.build_side())
        for number, (share, width) in enumerate(((0, 340), (1, 800), (0, 360))):
            splitter.setStretchFactor(number, share)
            if number != 1:  # the preview needs room for its buttons
                splitter.widget(number).setMinimumWidth(min(width, 280))
        splitter.setSizes([340, 800, 360])

        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(12, 8, 12, 4)
        layout.setSpacing(8)
        layout.addLayout(self.build_folders())
        layout.addWidget(splitter, 1)
        self.setCentralWidget(page)

        QShortcut(QKeySequence.StandardKey.Refresh, self, self.reload)
        # Nothing of this may change while files are being written.
        self.fixed_in_a_run = [self.words_tab, self.general_tab, self.form, self.reload_button,
                               self.selection, self.password_button, self.mark_button,
                               *self.folder_labels.values()]
        self.show_folders()
        self.reload()

    # Layout

    def build_folders(self) -> QHBoxLayout:
        row = QHBoxLayout()
        self.folder_labels: dict[str, QToolButton] = {}
        for key, title in (("input", "Input"), ("output", "Output")):
            row.addWidget(QLabel(title))
            button = QToolButton(popupMode=QToolButton.ToolButtonPopupMode.MenuButtonPopup)
            button.clicked.connect(lambda _=False, k=key: self.open_folder(k))
            menu = QMenu(button)
            menu.addAction("Open folder", lambda k=key: self.open_folder(k))
            menu.addAction("Choose another folder …", lambda k=key: self.change_folder(k))
            button.setMenu(menu)
            self.folder_labels[key] = button
            row.addWidget(button)
            row.addSpacing(16)
        row.addStretch(1)
        self.reload_button = QPushButton("Reload")
        self.reload_button.setToolTip("Read the input folder again (F5)")
        self.reload_button.clicked.connect(self.reload)
        row.addWidget(self.reload_button)
        return row

    def build_documents(self) -> QWidget:
        box = QWidget()
        layout = QVBoxLayout(box)
        layout.setContentsMargins(0, 0, 4, 0)
        layout.addWidget(heading("Documents"))
        self.search = QLineEdit(placeholderText="Search", clearButtonEnabled=True)
        self.group = QComboBox()
        for name in FILTERS:
            self.group.addItem(name, name)
        self.search.textChanged.connect(self.filter_documents)
        self.group.currentIndexChanged.connect(self.filter_documents)
        layout.addWidget(self.search)
        layout.addWidget(self.group)
        layout.addWidget(self.build_selection())

        self.doc_list = QListView(uniformItemSizes=True)
        self.doc_list.setModel(self.shown)
        self.doc_list.setModelColumn(CHECK)
        self.doc_list.setItemDelegate(DocDelegate(self.doc_list))
        self.doc_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.doc_list.selectionModel().currentChanged.connect(self.document_chosen)
        self.doc_list.doubleClicked.connect(self.double_clicked)
        layout.addWidget(self.doc_list, 1)

        self.progress = QProgressBar(textVisible=False, visible=False)
        layout.addWidget(self.progress)
        self.start_button = QPushButton("Redact")
        self.start_button.setObjectName("start")
        self.start_button.clicked.connect(self.start)
        layout.addWidget(self.start_button)
        return box

    def build_selection(self) -> QWidget:
        self.selection = QWidget()
        row = QHBoxLayout(self.selection)
        self.select_all = QCheckBox(tristate=True)
        self.select_all.setToolTip("Select all documents in the list, or none")
        self.select_all.clicked.connect(self.toggle_all)
        # In line with the check marks of the documents
        size = self.select_all.style().pixelMetric(QStyle.PixelMetric.PM_IndicatorWidth)
        row.setContentsMargins((DocDelegate.LEFT - size) // 2 - 2, 0, 0, 0)
        row.addWidget(self.select_all, 1)
        self.select_new = QPushButton()
        self.select_new.setToolTip(
            "Select only the documents that are new or changed since the last run")
        self.select_new.clicked.connect(lambda: self.check(lambda doc: doc.todo))
        row.addWidget(self.select_new)
        return self.selection

    def build_preview(self) -> QWidget:
        box = QWidget()
        layout = QVBoxLayout(box)
        layout.setContentsMargins(4, 0, 4, 0)
        row = QHBoxLayout()
        self.preview_title = Title("Preview")
        row.addWidget(self.preview_title, 1)
        self.redacted_button = QPushButton("Redacted", checkable=True, checked=True)
        self.original_button = QPushButton("Original", checkable=True)
        views = QButtonGroup(self)
        for button in (self.redacted_button, self.original_button):
            button.setMinimumWidth(80)
            views.addButton(button)
            row.addWidget(button)
        self.original_button.toggled.connect(self.load_preview)
        row.addSpacing(8)

        self.viewer = PageArea()
        self.viewer.setFrameShape(QFrame.Shape.NoFrame)
        self.mark_button = QPushButton("Mark rows", checkable=True)
        self.mark_button.setToolTip(
            "Draw a frame around rows of a table that should be removed from every document.\n"
            "Start at the first column and stop behind the last value that belongs to it.")
        self.mark_button.toggled.connect(self.viewer.set_marking)
        self.viewer.marked.connect(self.read_mark)
        self.mark_button.setMinimumWidth(80)
        row.addWidget(self.mark_button)
        row.addSpacing(8)
        self.viewer.blurred.connect(self.sharpen)
        self.fit_button = QPushButton("100 %")
        self.viewer.zoomed.connect(lambda percent: self.fit_button.setText(f"{percent} %"))
        for button, tip, keys, zoom in (
            (QPushButton("−"), "Smaller (Ctrl and mouse wheel)", ("Ctrl+-",), 1 / 1.25),
            (self.fit_button, "Back to the usual size (Ctrl+0)", ("Ctrl+0",), 0),
            (QPushButton("+"), "Larger (Ctrl and mouse wheel)", ("Ctrl++", "Ctrl+="), 1.25),
        ):
            def change(_=False, zoom=zoom) -> None:
                self.viewer.set_zoom(self.viewer.zoom * zoom if zoom else 1.0)

            button.setToolTip(tip)
            button.setFixedWidth(64 if button is self.fit_button else 34)
            button.clicked.connect(change)
            for key in keys:
                QShortcut(QKeySequence(key), self, change)
            row.addWidget(button)
        layout.addLayout(row)
        layout.addWidget(self.viewer, 1)
        return box

    def build_side(self) -> QWidget:
        tabs = QTabWidget()
        self.words_tab, self.general_tab = self.build_terms(), self.build_general()
        tabs.addTab(self.build_details(), "Document")
        tabs.addTab(self.words_tab, "My words")
        tabs.addTab(self.general_tab, "General words")
        self.tabs = tabs
        return tabs

    def build_details(self) -> QWidget:
        self.details = QWidget()
        layout = QVBoxLayout(self.details)
        self.status = QLabel(wordWrap=True, textFormat=Qt.TextFormat.PlainText)
        layout.addWidget(self.status)
        self.password_button = QPushButton("Enter password …")
        self.password_button.clicked.connect(lambda: self.ask_password(self.form_doc))
        layout.addWidget(self.password_button)

        self.form = QWidget()
        form = QFormLayout(self.form)
        form.setContentsMargins(0, 6, 0, 6)
        self.form_doc: Doc | None = None
        self.fields: dict[int, QLineEdit | Choice] = {
            BANK: Choice([]), KIND: Choice(KINDS), ISINS: QLineEdit(),
            DATE: QLineEdit(placeholderText="2026-01-31 or 31.1.2026"),
        }
        for (column, widget), title in zip(self.fields.items(), ("Broker", "Kind", "ISIN", "Date")):
            form.addRow(title, widget)
            self.line_of(column).editingFinished.connect(lambda c=column: self.commit(c))
            self.line_of(column).returnPressed.connect(lambda c=column: self.confirm(c))
            if isinstance(widget, Choice):
                widget.activated.connect(lambda _, c=column: self.commit(c))
        layout.addWidget(self.form)
        layout.addWidget(hint("New name"))
        self.new_name = QLabel(wordWrap=True, textFormat=Qt.TextFormat.PlainText)
        self.new_name.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self.new_name)
        row = QHBoxLayout()
        self.open_original = QPushButton("Open original")
        self.open_original.clicked.connect(lambda: os.startfile(self.form_doc.path))
        self.open_result = QPushButton("Open result")
        self.open_result.clicked.connect(lambda: os.startfile(self.form_doc.written))
        row.addWidget(self.open_original)
        row.addWidget(self.open_result)
        layout.addLayout(row)

        layout.addSpacing(6)
        layout.addWidget(hint("In the preview"))
        self.preview_info = QLabel(wordWrap=True, textFormat=Qt.TextFormat.PlainText)
        self.preview_info.setAlignment(Qt.AlignmentFlag.AlignTop)
        scroll = QScrollArea(widgetResizable=True, frameShape=QFrame.Shape.NoFrame)
        scroll.setObjectName("info")
        scroll.setWidget(self.preview_info)
        layout.addWidget(scroll, 1)
        return self.details

    def build_terms(self) -> QWidget:
        box = QWidget()
        layout = QVBoxLayout(box)
        self.term_input = QLineEdit(placeholderText="Type a word, press Enter")
        self.term_input.returnPressed.connect(self.add_terms)
        layout.addWidget(self.term_input)
        self.term_list = QTreeWidget(headerHidden=True, expandsOnDoubleClick=False, indentation=12)
        self.term_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.term_list.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.term_list.itemDoubleClicked.connect(self.edit_item)
        QShortcut(QKeySequence(Qt.Key.Key_F2), self.term_list,
                  lambda: self.edit_item(self.term_list.currentItem()),
                  context=Qt.ShortcutContext.WidgetShortcut)
        QShortcut(QKeySequence.StandardKey.Delete, self.term_list, self.remove_terms,
                  context=Qt.ShortcutContext.WidgetShortcut)
        layout.addWidget(self.term_list, 1)
        edit = QPushButton("Edit …")
        edit.clicked.connect(lambda: self.edit_item(self.term_list.currentItem()))
        remove = QPushButton("Delete")
        remove.clicked.connect(self.remove_terms)
        help_button = QPushButton("Help", checkable=True)
        row = QHBoxLayout()
        for button in (edit, remove, help_button):
            row.addWidget(button)
        layout.addLayout(row)
        self.unhide = QPushButton("Show hidden categories")
        self.unhide.clicked.connect(self.show_hidden)
        layout.addWidget(self.unhide)
        text = hint(
            "Double-click a category to enter as many words as you like, one per line, also those "
            "of joint holders, children or earlier addresses. Double-click a word to change it. "
            "Delete removes a word or hides an empty category.\n\n"
            "In the first list, enter words such as “Vorgangsnummer”: they are removed together "
            "with the value beside or below them. The second list is for rows of tables: every "
            "row that starts with the text is removed with all its columns. “Mark rows” above "
            "the preview adds them, and also remembers how far you have marked.\n\n"
            "Enter first and last name separately, otherwise “Herr Mustermann” stays. Case, "
            "spaces, ä/ae and Nr./Nummer do not matter. German IBANs are always removed."
        )
        text.setVisible(False)
        help_button.toggled.connect(text.setVisible)
        layout.addWidget(text)
        self.fill_term_list()
        return box

    def build_general(self) -> QWidget:
        box = QWidget()
        layout = QVBoxLayout(box)
        layout.addWidget(hint("These are removed from every document, as whole words only. "
                              "They come from settings.json."))
        self.general_list = QListWidget()
        for word in self.store.general:
            item = QListWidgetItem(word)
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            off = word in self.store.general_off
            item.setCheckState(Qt.CheckState.Unchecked if off else Qt.CheckState.Checked)
            self.general_list.addItem(item)
        self.general_list.itemChanged.connect(self.general_changed)
        layout.addWidget(self.general_list, 1)
        return box

    # Folders and list

    def show_folders(self) -> None:
        for key, button in self.folder_labels.items():
            path = str(getattr(self.store, key))
            # The window must not become wider than the screen because of a long path.
            button.setText(button.fontMetrics().elidedText(path, Qt.TextElideMode.ElideMiddle, 300))
            button.setToolTip(f"Open folder {path}")

    def open_folder(self, key: str) -> None:
        folder: Path = getattr(self.store, key)
        folder.mkdir(parents=True, exist_ok=True)
        os.startfile(folder)

    def change_folder(self, key: str) -> None:
        chosen = QFileDialog.getExistingDirectory(
            self, "Choose folder", str(getattr(self.store, key)))
        if not chosen:
            return
        folders = {"input": self.store.input, "output": self.store.output, key: Path(chosen)}
        if inside(folders["input"], folders["output"]):
            QMessageBox.warning(self, "Folder", "The input folder must not be the output "
                                "folder or lie inside it.")
            return
        setattr(self.store, key, Path(chosen))
        self.store.save()
        self.show_folders()
        self.reload()

    def reload(self) -> None:
        if self.pending:
            return
        self.commit_all()
        self.read_brokers()
        folder = self.store.input
        known = {doc.path: doc for doc in self.model.docs}
        chosen = self.current_doc()
        docs = []
        for path in list_pdfs(folder, self.store.output):
            doc = Doc(path, str(path.relative_to(folder)))
            if old := known.get(path):
                doc.password, doc.checked = old.password, old.checked
                doc.earlier = old
                if not old.digest:  # not read yet, or locked: keep what is known so far
                    doc.earlier = old.earlier
                    doc.edited, doc.unsaved = set(old.edited), old.unsaved
                    for name in old.edited:
                        setattr(doc, name, getattr(old, name))
            docs.append(doc)
        self.model.reset(docs)
        self.summary.setText(f"{len(docs)} documents" if docs
                             else "No PDFs in the input folder. Add files, then press F5.")
        for doc in docs:
            self.analyse(doc)
        # Nothing is chosen at the start, so that no document is redacted unasked.
        again = next((n for n, doc in enumerate(docs) if chosen and doc.path == chosen.path), None)
        if again is None:
            self.document_chosen()
        else:
            self.shown.keep = docs[again]
            self.shown.invalidate()
            self.choose(again)
        self.count_timer.start()

    def choose(self, row: int) -> None:
        """row: position among all documents"""
        self.doc_list.setCurrentIndex(self.shown.mapFromSource(self.model.index(row, CHECK)))

    def current_doc(self) -> Doc | None:
        index = self.doc_list.currentIndex()
        return index.data(DOC) if index.isValid() else None

    def document_chosen(self, *_: Any) -> None:
        self.fill_form()
        self.preview_timer.start()
        if self.shown.keep is not self.form_doc:
            self.shown.keep = self.form_doc
            # Not now, while the list is still changing the selection.
            QTimer.singleShot(0, self.shown, self.shown.invalidate)

    def filter_documents(self) -> None:
        self.shown.keep = None
        self.shown.choose(self.search.text(), self.group.currentData())
        self.shown.keep = self.current_doc()
        self.count_timer.start()

    def data_changed(self, first: QModelIndex, *_: Any) -> None:
        self.count_timer.start()
        if self.form_doc and self.model.docs[first.row()] is self.form_doc:
            self.fill_form()

    def show_counts(self) -> None:
        docs = self.model.docs
        for row, (name, belongs) in enumerate(FILTERS.items()):
            self.group.setItemText(row, f"{name} ({sum(map(belongs, docs))})")
        checked = sum(doc.checked for doc in docs)
        self.select_all.setText(f"{checked} of {len(docs)} selected")
        self.select_all.setCheckState(
            Qt.CheckState.Unchecked if not checked else
            Qt.CheckState.Checked if self.all_checked() else Qt.CheckState.PartiallyChecked)
        new = sum(doc.todo and bool(doc.digest) for doc in self.shown.shown())
        self.select_new.setText(f"New and changed ({new})")
        self.select_new.setEnabled(bool(new))
        if not self.pending:
            self.start_button.setText(
                "Redact" if not checked else f"Redact {checked} document{'s' * (checked > 1)}")
            self.start_button.setEnabled(bool(checked))

    # Details of a document

    def line_of(self, column: int) -> QLineEdit:
        widget = self.fields[column]
        return widget.lineEdit() if isinstance(widget, Choice) else widget

    def fill_form(self) -> None:
        doc = self.current_doc()
        other, self.form_doc = doc is not self.form_doc, doc
        self.details.setEnabled(doc is not None)
        values = {} if doc is None else {
            BANK: doc.bank, KIND: doc.kind, ISINS: ", ".join(doc.isins), DATE: doc.date}
        for column in self.fields:
            line = self.line_of(column)
            if other or not line.isModified():  # not while typing
                line.setText(values.get(column, ""))
                line.setCursorPosition(0)
        self.status.setText(doc.status if doc else "No document chosen.")
        palette = QApplication.palette()
        color = (level_color(doc.level, palette) if doc and doc.level
                 else palette.color(QPalette.ColorRole.WindowText))
        self.status.setStyleSheet(f"color: {color.name()}; font-weight: 600;")
        self.new_name.setText(doc.new_name if doc else "")
        self.password_button.setVisible(bool(doc and doc.locked))
        self.open_result.setEnabled(bool(doc and doc.written))

    def commit(self, column: int) -> bool:
        """Takes over a field of the form, unless it is not valid."""
        doc, line = self.form_doc, self.line_of(column)
        if self.pending or doc not in self.model.docs:
            return False
        index = self.model.index(self.model.docs.index(doc), column)
        line.setModified(False)
        if line.text() == index.data(Qt.ItemDataRole.EditRole):
            return True
        if not self.model.setData(index, line.text()):
            self.summary.setText(f"Not changed: “{line.text()}” is not a valid "
                                 f"{'date' if column == DATE else 'ISIN'}.")
            self.fill_form()
            return False
        return True

    def commit_all(self) -> None:
        """Also what is still being typed."""
        for column in self.fields:
            if self.line_of(column).isModified():
                self.commit(column)

    def confirm(self, column: int) -> None:
        """Enter in a doubtful field: it is right as it is."""
        doc, name = self.form_doc, FIELD[column]
        if (self.commit(column) and doc.digest and name in doc.doubts
                and name not in doc.edited and (doc.bank or column != BANK)):
            doc.edited.add(name)
            self.doc_edited(doc)
            self.model.refresh(doc)

    def read_brokers(self) -> None:
        try:
            self.brokers = load_brokers(self.store.brokers)
        except (ValueError, OSError) as exc:
            self.brokers = []
            QMessageBox.warning(self, "Brokers", str(exc))
        box = self.fields[BANK]
        text = box.currentText()
        box.clear()
        box.addItems(sorted((broker.name for broker in self.brokers), key=str.casefold))
        box.setCurrentText(text)

    def analyse(self, doc: Doc) -> None:
        brokers = self.brokers
        self.worker.run(lambda: self.worker.in_helper(work.read_document, doc.path,
                                                      doc.password, brokers),
                        lambda result, error: self.analysed(doc, result, error))

    def analysed(self, doc: Doc, result: tuple[str, Detection] | None,
                 error: Exception | None) -> None:
        if doc not in self.model.docs:
            return
        doc.locked = isinstance(error, engine.NeedsPassword)
        if error:
            doc.checked = doc.todo = False
            doc.show("password needed" if doc.locked else message(error), "error")
            self.model.refresh(doc)
            return
        doc.digest, found = result
        doc.written = self.store.previous(doc.digest)
        doc.doubts = found.doubts
        earlier = doc.earlier if doc.earlier and doc.earlier.digest == doc.digest else None
        if doc.earlier and not earlier:
            doc.checked = False  # another content than the one that was selected
        doc.earlier = None
        source: Doc | Result | None = self.store.written.get(doc.digest)
        if earlier and earlier.unsaved:
            source, doc.unsaved = earlier, True
        for name in FIELDS:
            if name in doc.edited:
                continue  # corrected while the file was still being read
            corrected = source and name in source.edited and getattr(source, name) != "?"
            setattr(doc, name, getattr(source if corrected else found, name))
            if corrected:
                doc.edited.add(name)
        if doc.unsaved:
            doc.written = None
        twin = next((d for d in self.model.docs if d is not doc and d.digest == doc.digest), None)
        if twin:
            doc.checked = doc.todo = False
            doc.show(f"duplicate, same content as {twin.label}", "warn")
        elif doc.written:
            self.show_written(doc)
        else:
            doc.todo = True
            doc.show_ready()
        self.model.refresh(doc)

    def show_written(self, doc: Doc) -> None:
        """Status of a document whose result is in the output folder."""
        saved = self.store.written[doc.digest]
        outdated = not saved.words or saved.version != engine.VERSION
        doc.todo = outdated or saved.words != self.store.fingerprint()
        if outdated:
            doc.show("written by an older version, redact again", "warn")
        elif doc.todo:
            doc.show("word list changed, redact again", "warn")
        elif saved.notes:
            doc.show("already in output, please look at it: " + "; ".join(saved.notes), "warn")
        else:
            doc.show("already in output", "done")

    def doc_edited(self, doc: Doc) -> None:
        doc.unsaved = True
        doc.written = None
        if doc.digest:  # otherwise it is locked, damaged or not read yet
            doc.todo = True
            doc.show_ready()

    def check(self, wanted: Callable[[Doc], bool]) -> None:
        """Selects these among the documents in the list, and no others."""
        shown = self.shown.shown()
        for doc in self.model.docs:
            doc.checked = doc in shown and bool(doc.digest) and wanted(doc)
        for doc in self.model.docs:
            self.model.refresh(doc)

    def check_all(self, state: bool) -> None:
        self.check(lambda doc: state)

    def all_checked(self) -> bool:
        """Exactly the documents in the list are selected, as far as they can be read."""
        shown = {doc for doc in self.shown.shown() if doc.digest}
        return bool(shown) and shown == {doc for doc in self.model.docs if doc.checked}

    def toggle_all(self) -> None:
        self.check_all(not self.all_checked())
        self.show_counts()  # at once, because the click has changed the mark by itself

    def double_clicked(self, index: QModelIndex) -> None:
        doc = index.data(DOC)
        if doc.locked:
            self.ask_password(doc)
        else:
            os.startfile(doc.path)

    def ask_password(self, doc: Doc) -> None:
        password, ok = QInputDialog.getText(
            self, "Password", f"Password for {doc.label}:", QLineEdit.EchoMode.Password)
        if ok:
            doc.password = password
            self.analyse(doc)
            self.preview_timer.start()

    # Words

    def fill_term_list(self) -> None:
        position = self.term_list.verticalScrollBar().value()
        self.term_list.clear()
        labels = [WITH_VALUE, ROWS] + ([""] if self.store.other else []) + self.store.categories()
        for label in labels:
            words = self.words_of(label) if label in ("", WITH_VALUE, ROWS) else (
                self.store.lists.get(label, []))
            title = label or OTHER_WORDS
            head = QTreeWidgetItem([title if words else f"{title} …"])
            head.setToolTip(0, title)
            head.setData(0, CATEGORY, label)
            font = head.font(0)
            if words:
                font.setBold(True)
            else:
                font.setItalic(True)
                head.setForeground(0, QApplication.palette().placeholderText())
            head.setFont(0, font)
            for word in words:
                item = QTreeWidgetItem(head, [word])
                item.setData(0, CATEGORY, label)
                item.setData(0, WORD, word)
                if label == ROWS:
                    width = self.store.row_widths.get(word)
                    item.setToolTip(0, f"{word}\nremoved up to " + (
                        f"{width:.0%} of the page width to the right" if width
                        else "the end of the line"))
            self.term_list.addTopLevelItem(head)
        self.term_list.expandAll()
        self.unhide.setVisible(bool(self.store.hidden))
        self.term_list.verticalScrollBar().setValue(position)

    def add_terms(self) -> None:
        if self.add_term(self.term_input.text()):
            self.term_input.clear()

    def add_term(self, value: str) -> bool:
        value = value.strip()
        if not value:
            return False
        if not engine.usable(value):
            self.summary.setText("A word needs at least two letters or digits.")
            return False
        if value.casefold() not in (term.casefold() for term in self.store.terms):
            self.store.other.append(value)
        self.terms_changed()
        return True

    def words_of(self, label: str) -> list[str]:
        if label == WITH_VALUE:
            return self.store.with_value
        if label == ROWS:
            return self.store.rows
        return self.store.lists.setdefault(label, []) if label else self.store.other

    def edit_item(self, item: QTreeWidgetItem | None, _column: int = 0) -> None:
        """Opens the list of a category, or a single word."""
        if item is None:
            return
        label, word = item.data(0, CATEGORY), item.data(0, WORD)
        if word is None:
            text, ok = QInputDialog.getMultiLineText(
                self, "Words to remove", f"{label or OTHER_WORDS}\nOne per line:",
                "\n".join(self.words_of(label)))
            if ok:
                self.set_words(label, text.splitlines())
            return
        value, ok = QInputDialog.getText(
            self, "Change word", "Word to remove:", QLineEdit.EchoMode.Normal, word)
        if ok:
            self.change_term(label, word, value.strip())

    def set_words(self, label: str, lines: list[str]) -> None:
        words: dict[str, str] = {}
        too_short = []
        for line in filter(None, (line.strip() for line in lines)):
            if engine.usable(line):
                words.setdefault(line.casefold(), line)
            else:
                too_short.append(line)
        self.words_of(label)[:] = words.values()
        self.terms_changed()
        if too_short:
            self.summary.setText("Left out, a word needs at least two letters or digits: "
                                 + ", ".join(too_short))

    def change_term(self, label: str, old: str, new: str) -> None:
        if new == old:
            return
        words = self.words_of(label)
        if not engine.usable(new):
            self.summary.setText("Not changed: a word needs at least two letters or digits.")
            return
        if new.casefold() in (word.casefold() for word in words if word != old):
            self.summary.setText(f"Not changed: “{new}” is already in the list.")
            return
        words[words.index(old)] = new
        if label == ROWS and old in self.store.row_widths:
            self.store.row_widths[new] = self.store.row_widths.pop(old)
        self.terms_changed()

    def remove_terms(self) -> None:
        """Deletes the selected words and hides the selected empty categories."""
        selected = [(item.data(0, CATEGORY), item.data(0, WORD))
                    for item in self.term_list.selectedItems()]
        for label, word in selected:
            if word is not None:
                self.words_of(label).remove(word)
        changed = any(word is not None for _label, word in selected)
        for label, word in selected:
            if word is None and label not in ("", WITH_VALUE, ROWS) and not changed:
                if self.store.lists.get(label):
                    self.summary.setText("Not deleted: select the words of the category instead.")
                else:
                    self.store.hidden.append(label)
                    changed = True
        if changed:
            self.terms_changed()

    def show_hidden(self) -> None:
        self.store.hidden.clear()
        self.store.save()
        self.fill_term_list()

    def general_changed(self) -> None:
        items = (self.general_list.item(row) for row in range(self.general_list.count()))
        self.store.general_off = [
            item.text() for item in items if item.checkState() == Qt.CheckState.Unchecked]
        self.terms_changed()

    def terms(self) -> list[engine.Term]:
        return engine.build_terms(self.store.terms, self.store.active_general(),
                                  self.store.with_value, self.store.row_terms())

    def terms_changed(self) -> None:
        try:
            self.store.save()
        finally:  # if that fails, there is a message, and the word counts until the end
            self.fill_term_list()
            for doc in self.model.docs:
                if doc.written:
                    self.show_written(doc)
                    self.model.refresh(doc)
            self.preview_timer.start()

    # Marking rows in the preview

    def read_mark(self, page: int, area: tuple[float, float, float, float]) -> None:
        doc = self.preview_doc
        if doc is None or self.pending:
            return
        self.summary.setText("Reading the marked rows …")

        def done(rows, error) -> None:
            self.summary.setText("")
            if self.pending or self.closing:
                return
            if error or not rows:
                self.summary.setText(message(error) if error else
                                     "No row found there. It needs a text in its first column.")
            else:
                self.add_rows(rows)

        self.worker.run(lambda: self.worker.in_helper(
            work.rows_at, doc.path, doc.password, page, area), done, urgent=True)

    def add_rows(self, rows: list[tuple[str, float]]) -> None:
        text, ok = QInputDialog.getMultiLineText(
            self, "Remove rows", "From every document, remove the rows that start with this text, "
            "whatever stands behind it.\nOne per line:", "\n".join(label for label, _width in rows))
        if not ok:
            return
        lines = [line.strip() for line in text.splitlines()]
        widths = dict(rows)
        if len(lines) == len(rows):  # a corrected text still belongs to its row
            widths |= {line: width for line, (_label, width) in zip(lines, rows)}
        for line in filter(engine.usable, lines):
            known = next(
                (word for word in self.store.rows if word.casefold() == line.casefold()), None)
            if known is None:
                self.store.rows.append(line)
            self.store.row_widths[known or line] = widths.get(line, 0)
        self.terms_changed()

    # Preview

    def load_preview(self) -> None:
        original = self.original_button.isChecked()
        self.preview_request += 1
        request = self.preview_request
        doc = self.current_doc()
        if self.viewer.images:
            self.preview_place = self.viewer.place()
        if doc is not self.preview_doc:  # the same place only within a document
            self.preview_place = (0.0, 0.0)
        self.preview_doc = doc
        self.preview_title.setText(doc.label if doc else "Preview")
        self.preview_title.setToolTip(doc.label if doc else "")
        if doc is None:
            self.preview_info.setText("")
            self.viewer.show_pages([], NO_DOCUMENT)
            return
        terms = self.terms()
        # Not the previous document below the new title.
        self.show_pages([], CREATING)

        def job():
            if request != self.preview_request:  # another document was chosen meanwhile
                return None
            data, pictures, *rest = self.worker.in_helper(
                work.preview, doc.path, terms, doc.password, original)
            return data, [as_image(picture) for picture in pictures], *rest

        def done(result, error) -> None:
            if request != self.preview_request:
                return
            if error:
                self.show_pages([], message(error))
                return
            self.preview_data, images, count, hits, notes = result
            self.show_pages(images, self.describe(hits, notes, original, count))

        self.worker.run(job, done, urgent=True)

    def describe(
        self, hits: dict[str, int], notes: list[str], original: bool, count: int
    ) -> str:
        lines = [f"Please look at it: {'; '.join(notes)}"] if notes else []
        if not original:
            shown = [f"{label} ({number}×)" for label, number in hits.items()]
            words = dict.fromkeys((*self.store.terms, *self.store.with_value, *self.store.rows))
            missing = [word for word in words if word not in hits]
            lines.append("Removed: " + (", ".join(shown) or "nothing"))
            if missing:
                lines.append("Not found: " + ", ".join(missing))
        if count > work.PREVIEW_PAGES:
            lines.append(f"Showing {work.PREVIEW_PAGES} of {count} pages.")
        return "\n".join(lines)

    def show_pages(self, images: list[QImage], info: str) -> None:
        self.preview_info.setText(info)
        self.viewer.show_pages(images, info, self.preview_place)

    def sharpen(self, wanted: dict[int, int]) -> None:
        request, data = self.preview_request, self.preview_data

        def job():
            if request != self.preview_request:
                return {}
            pictures = self.worker.in_helper(work.render, data, wanted)
            return {number: as_image(picture) for number, picture in pictures.items()}

        def done(images, error) -> None:
            if images and request == self.preview_request:
                self.viewer.set_sharp(images)

        self.worker.run(job, done, urgent=True)

    # Redaction

    def start(self) -> None:
        if self.pending:  # the button says "Cancel" now
            self.cancelled = True
            self.start_button.setEnabled(False)
            return
        self.commit_all()
        chosen = [doc for doc in self.model.docs if doc.checked and doc.digest]
        if not (self.store.terms or self.store.with_value or self.store.rows):
            QMessageBox.information(self, "Word list", "Your own word list is still empty.")
            return
        if not chosen:
            self.summary.setText("No document selected.")
            return
        terms = self.terms()
        self.failed, self.cancelled = 0, False
        self.unread = sum(doc.checked and doc.status == READING for doc in self.model.docs)
        ready = []
        words = self.store.fingerprint()
        for doc in chosen:
            if twin := next((d for d in ready if d.digest == doc.digest), None):
                doc.checked = doc.todo = False
                doc.show(f"duplicate, same content as {twin.label}", "warn")
            elif doc.bank:
                ready.append(doc)
                doc.show("redacting …")
            else:
                self.failed += 1
                doc.show("not written: please choose a broker", "error")
            self.model.refresh(doc)
        self.pending = self.total = len(ready)
        self.set_busy(bool(ready))
        for doc in ready:
            self.worker.run(lambda d=doc: self.process(d, d.stem, terms, words),
                            lambda result, error, d=doc: self.processed(d, result, error))
        if not ready:
            self.finish()

    def set_busy(self, busy: bool) -> None:
        """No changes to names, words or folders while files are being written."""
        for widget in self.fixed_in_a_run:
            widget.setEnabled(not busy)
        self.progress.setVisible(busy)
        self.progress.setMaximum(max(1, self.total))
        self.progress.setValue(0)
        if busy:
            self.start_button.setText("Cancel")
            self.start_button.setEnabled(True)
        else:
            self.show_counts()

    def process(self, doc: Doc, stem: str, terms: list[engine.Term], words: str):
        if self.cancelled:
            raise engine.NotSafe("cancelled")
        # The file may have been exchanged since it was read.
        if hashlib.sha256(doc.path.read_bytes()).hexdigest() != doc.digest:
            raise engine.NotSafe("The file has changed. Please reload (F5).")
        own = [term for term in terms if not term.general]
        named = {term.label for term, _start, _end in
                 engine.matches(f"{stem}\n{date_spellings(doc.date)}", own)}
        # The list may have a date of birth in yet another spelling.
        named |= {term.label for term in own if doc.date and parse_date(term.label) == doc.date}
        if named:
            raise engine.NotSafe("The new file name contains " + ", ".join(sorted(named))
                                 + ". Please correct broker, kind, ISIN or date.")
        data, hits, notes = self.worker.in_helper(
            engine.clean_pdf, doc.path, terms, doc.password)
        # General words such as "Herr" say nothing about the own details.
        if not hits.keys() & {term.label for term in own}:
            notes.insert(0, "none of your own words found")
        # Otherwise nobody would know later on that the name may be wrong.
        notes += doc.open_points
        details = Result(bank=doc.bank, kind=doc.kind, isins=list(doc.isins), date=doc.date,
                         edited=sorted(doc.edited), words=words, notes=notes,
                         version=engine.VERSION)
        return self.store.write(doc.digest, stem, data, details), hits, details.notes

    def processed(self, doc: Doc, result: Any, error: Exception | None) -> None:
        self.pending -= 1
        if error:
            self.failed += 1
            doc.show(f"not written: {message(error)}", "error")
        else:
            doc.written, hits, notes = result
            doc.checked = doc.todo = doc.unsaved = False
            if notes:
                doc.show("written, please look at it: " + "; ".join(notes), "warn")
            else:
                doc.show(f"written, {sum(hits.values())} places removed", "done")
        self.model.refresh(doc)
        self.progress.setValue(self.total - self.pending)
        if self.pending:
            self.summary.setText(f"{self.pending} documents left …")
        else:
            self.finish()

    def finish(self) -> None:
        self.set_busy(False)
        text = "Done."
        if self.failed:
            text += f" {self.failed} not written, see the status."
        if self.unread:
            text += f" {self.unread} left out, they were still being read."
        self.summary.setText(text)

    def closeEvent(self, event) -> None:
        for timer in (self.preview_timer, self.count_timer, self.viewer.timer):
            timer.stop()
        if self.closing:  # closed again while waiting
            event.ignore()
            return
        self.closing = True
        self.summary.setText("Finishing the document in progress …")
        self.centralWidget().setEnabled(False)
        self.worker.stop()
        super().closeEvent(event)


def show_error(kind: type[BaseException], error: BaseException, _trace: Any = None) -> None:
    """There is no console, so errors would otherwise go unnoticed."""
    errorlog.write(error, ROOT)
    text = message(error) if isinstance(error, Exception) else kind.__name__
    QMessageBox.critical(None, "PDF Redact", text)


def main() -> int:
    app = QApplication(sys.argv)
    sys.excepthook = show_error
    try:
        if pymupdf.VersionBind != PYMUPDF:
            raise ValueError(f"PyMuPDF {PYMUPDF} is needed, but {pymupdf.VersionBind} is installed."
                             " Please start the program with pdf-redact.cmd.")
        # Two windows would overwrite each other's word list.
        lock = QLockFile(str(ROOT / "settings.private.json.lock"))
        lock.setStaleLockTime(0)
        if not lock.tryLock(100) and lock.error() == QLockFile.LockError.LockFailedError:
            raise ValueError("The program is already open.")
        store = Store()
        for folder in (store.input, store.output):
            try:
                folder.mkdir(parents=True, exist_ok=True)
            except OSError:
                pass  # e.g. a drive that is not connected; the list is then empty
        if not store.public.exists():
            QMessageBox.warning(None, "PDF Redact", "settings.json is missing. General words such "
                                "as titles are not removed.")
        window = Window(store)
    except ValueError as exc:
        QMessageBox.critical(None, "PDF Redact", str(exc))
        return 1
    except Exception as exc:
        show_error(type(exc), exc)
        return 1
    window.showMaximized()
    return app.exec()
