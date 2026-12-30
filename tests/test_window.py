"""The window with invented documents, without showing it on the screen."""

import json
import os
import subprocess
import sys
import time
from pathlib import Path

os.environ["QT_QPA_PLATFORM"] = "offscreen"

import pymupdf
import pytest
from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
from PySide6.QtGui import QFocusEvent, QKeyEvent, QMouseEvent, QWheelEvent
from PySide6.QtWidgets import QApplication, QInputDialog, QMessageBox

from pdf_redact import app, engine, work
from pdf_redact.store import Store

ISIN = "XX000SAMPL08"
LINES = ["Wertpapierabrechnung: Kauf", ISIN, "Schlusstag 02.01.2026", "Example Broker GmbH", "Max Mustermann, Beispielname"]
NAME = f"Example Broker_Kauf_{ISIN}_2026-01-02.pdf"


def make(path, *lines, **save):
    doc = pymupdf.open()
    page = doc.new_page()
    for number, line in enumerate(lines):
        page.insert_text((50, 60 + number * 14), line, fontsize=10)
    doc.save(path, **save)


def text_of(path):
    with pymupdf.open(path) as doc:
        return "".join(page.get_text() for page in doc)


@pytest.fixture
def root(tmp_path, monkeypatch):
    QApplication.instance() or QApplication([])
    shown = []
    for kind in ("warning", "information", "critical"):
        monkeypatch.setattr(QMessageBox, kind, lambda *args: shown.append(args[-1]))
    (tmp_path / "Input").mkdir()
    (tmp_path / "brokers.json").write_text(json.dumps(
        {"Example Broker": {"strong": ["example broker gmbh"]}}))
    (tmp_path / "settings.private.json").write_text('{"terms": ["Max", "Mustermann"]}')
    make(tmp_path / "Input" / "a.pdf", *LINES)
    monkeypatch.setattr(app, "ROOT", tmp_path)
    # Faster, and replaced functions count. Tests of the second process switch it on.
    monkeypatch.setattr(work.Helper, "separate", False)
    return tmp_path


@pytest.fixture
def opened(root):
    windows = []

    def open_window():
        while windows:
            windows.pop().close()
        window = app.Window(Store(root))
        windows.append(window)
        wait(window)
        window.choose(0)
        wait(window)
        return window

    yield open_window
    for window in windows:
        window.close()


def wait(window):
    """Until every job, including the preview, is done."""
    end = time.monotonic() + 20
    while time.monotonic() < end:
        QApplication.processEvents()
        if not (window.preview_timer.isActive() or window.pending
                or window.preview_info.text() == "Creating preview …"
                or any(doc.status == "reading …" for doc in window.model.docs)):
            return
        time.sleep(0.01)
    raise AssertionError("the window did not finish")


def edit(window, row, column, value):
    assert window.model.setData(window.model.index(row, column), value)


def redact(window):
    window.check_all(True)
    window.start()
    wait(window)


def test_redacting_a_document(root, opened):
    window = opened()
    doc = window.model.docs[0]
    assert (doc.status, doc.checked, doc.todo) == ("ready", False, True)
    assert "Removed: " in window.preview_info.text() and window.viewer.images
    redact(window)
    assert doc.status.startswith("written, ") and not doc.checked
    text = text_of(root / "Output" / NAME)
    assert "Mustermann" not in text and "Max" not in text and ISIN in text


def test_changed_word_list_is_remembered(root, opened):
    window = opened()
    redact(window)
    window.reload()
    wait(window)
    assert window.model.docs[0].status == "already in output"
    window.add_term("Beispielname")
    for _start in range(2):
        doc = window.model.docs[0]
        assert doc.todo and not doc.checked and doc.status == "word list changed, redact again"
        window.reload()
        wait(window)
        assert window.model.docs[0].status == "word list changed, redact again"
        window = opened()
    redact(window)
    assert "Beispielname" not in text_of(root / "Output" / NAME)
    assert opened().model.docs[0].status == "already in output"


def test_notes_are_remembered(root, opened):
    make(root / "Input" / "a.pdf", *LINES, "MaxMeier")
    redact(opened())
    doc = opened().model.docs[0]
    assert "MaxMeier" in doc.status and doc.level == "warn"


def test_corrections_survive_reload_and_restart(root, opened):
    window = opened()
    edit(window, 0, app.BANK, "Hand Bank")
    edit(window, 0, app.ISINS, "")
    edit(window, 0, app.DATE, "3.1.2026")
    assert not window.model.setData(window.model.index(0, app.DATE), "31.2.2026")
    window.model.setData(window.model.index(0, app.CHECK), Qt.CheckState.Checked.value,
                         Qt.ItemDataRole.CheckStateRole)
    window.reload()
    wait(window)
    doc = window.model.docs[0]
    assert (doc.bank, doc.isins, doc.checked) == ("Hand Bank", [], True)
    redact(window)
    window = opened()
    doc = window.model.docs[0]
    assert (doc.bank, doc.isins) == ("Hand Bank", [])
    redact(window)
    assert [p.name for p in (root / "Output").iterdir()] == ["Hand Bank_Kauf_2026-01-03.pdf"]


def test_own_word_in_the_file_name_is_refused(root, opened):
    window = opened()
    edit(window, 0, app.BANK, "Mustermann Bank")
    redact(window)
    assert "file name contains Mustermann" in window.model.docs[0].status
    assert not list((root / "Output").glob("*"))


def test_changed_file_is_refused(root, opened):
    window = opened()
    make(root / "Input" / "a.pdf", *LINES, "changed")
    redact(window)
    assert "has changed" in window.model.docs[0].status


def test_editing_a_locked_file_does_not_make_it_ready(root, opened):
    make(root / "Input" / "a.pdf", *LINES, user_pw="geheim", encryption=pymupdf.PDF_ENCRYPT_AES_256)
    window = opened()
    edit(window, 0, app.BANK, "Hand Bank")
    doc = window.model.docs[0]
    assert "password needed" in doc.status and not doc.checked


def test_duplicates_are_written_once(root, opened):
    (root / "Input" / "b.pdf").write_bytes((root / "Input" / "a.pdf").read_bytes())
    window = opened()
    redact(window)
    assert len(list((root / "Output").iterdir())) == 1
    assert "duplicate" in window.model.docs[1].status


def test_preview_does_not_show_the_previous_document(root, opened):
    make(root / "Input" / "b.pdf", *LINES, "second")
    window = opened()
    assert window.viewer.images
    window.choose(1)
    window.load_preview()
    assert not window.viewer.images and window.preview_info.text() == "Creating preview …"
    wait(window)
    assert window.viewer.images


def test_previews_overtake_waiting_jobs(root):
    worker, order = app.Worker(), []
    worker.run(lambda: time.sleep(0.2), lambda *_: None)
    worker.run(lambda: order.append("write"), lambda *_: None)
    worker.run(lambda: order.append("preview"), lambda *_: None, urgent=True)
    end = time.monotonic() + 5
    while len(order) < 2 and time.monotonic() < end:
        time.sleep(0.01)
    worker.stop()
    assert order == ["preview", "write"]


def test_unusable_settings_and_second_start_are_reported(root, monkeypatch):
    shown = []
    monkeypatch.setattr(app, "ROOT", root)
    monkeypatch.setattr(app, "QApplication", lambda _args: QApplication.instance())
    monkeypatch.setattr(app.sys, "excepthook", app.sys.excepthook)
    monkeypatch.setattr(QMessageBox, "critical", lambda *args: shown.append(args[-1]))

    def broken():
        raise TypeError

    monkeypatch.setattr(app, "Store", broken)
    assert app.main() == 1 and "TypeError" in shown.pop()
    assert "TypeError" in (root / "errors.log").read_text("utf-8")
    lock = app.QLockFile(str(root / "settings.private.json.lock"))
    assert lock.tryLock(100)
    assert app.main() == 1 and shown == ["The program is already open."]
    lock.unlock()
    monkeypatch.setattr(app, "PYMUPDF", "0")
    assert app.main() == 1 and "is needed" in shown[-1]


def test_cancelling_keeps_the_rest_for_later(root, opened):
    for number in range(4):
        make(root / "Input" / f"b{number}.pdf", *LINES, str(number))
    window = opened()
    window.worker.run(lambda: time.sleep(0.3), lambda *_: None)
    window.check_all(True)
    window.start()
    assert window.start_button.text() == "Cancel" and window.start_button.isEnabled()
    window.start()
    wait(window)
    assert {doc.status for doc in window.model.docs} == {"not written: cancelled"}
    assert window.start_button.text() == "Redact 5 documents"
    redact(window)
    assert len(list((root / "Output").iterdir())) == 5


def test_word_counts_even_if_it_cannot_be_saved(root, opened, monkeypatch):
    window = opened()

    def fail():
        raise PermissionError

    monkeypatch.setattr(window.store, "save", fail)
    with pytest.raises(PermissionError):
        window.add_term("Beispielname")
    assert window.term_list.topLevelItem(2).child(2).text(0) == "Beispielname"


def test_long_paths_do_not_widen_the_window(root, opened):
    window = opened()
    window.store.input = root / ("long folder name " * 8) / ("x" * 80)
    window.show_folders()
    assert window.folder_labels["input"].minimumSizeHint().width() < 400
    assert "x" * 80 in window.folder_labels["input"].toolTip()


def test_documents_still_being_read_are_mentioned(root, opened):
    make(root / "Input" / "b.pdf", *LINES, "second")
    window = opened()
    window.check_all(True)
    window.model.docs[1].status, window.model.docs[1].digest = "reading …", ""
    window.start()
    window.model.docs[1].status = ""
    wait(window)
    assert "1 left out" in window.summary.text()


def test_changing_an_own_word(root, opened, monkeypatch):
    window = opened()
    window.add_term("Beispielnam")
    redact(window)
    answers = []
    monkeypatch.setattr(QInputDialog, "getText", lambda *args: answers.pop())

    def change(row, value, ok=True):
        answers.append((value, ok))
        window.term_list.itemDoubleClicked.emit(window.term_list.topLevelItem(2).child(row), 0)
        return Store(root).terms

    before = ["Max", "Mustermann", "Beispielnam"]
    assert change(2, "Beispielname", ok=False) == before
    assert change(2, " ") == before
    assert change(2, "MAX") == before and "already in the list" in window.summary.text()
    assert change(2, " Beispielname ") == ["Max", "Mustermann", "Beispielname"]
    assert change(0, "MAX") == ["MAX", "Mustermann", "Beispielname"]
    assert window.model.docs[0].status == "word list changed, redact again"


def test_several_entries_in_a_category(root, opened, monkeypatch):
    (root / "settings.json").write_text('{"suggestions": ["Account number", "City"]}')
    make(root / "Input" / "a.pdf", *LINES, "Depot 12345678 und Depot 87 654 321")
    window = opened()
    tree, shown = window.term_list, []

    def find(label, word=None):
        for head in (tree.topLevelItem(row) for row in range(tree.topLevelItemCount())):
            if head.data(0, app.CATEGORY) == label:
                return head if word is None else next(
                    head.child(n) for n in range(head.childCount()) if head.child(n).text(0) == word)
        return None

    def answer(text):
        def ask(*args):
            shown.append(args[-1])
            return text, True
        monkeypatch.setattr(QInputDialog, "getMultiLineText", ask)

    answer("12345678\n\n 87654321 \n12345678\nx")
    tree.itemDoubleClicked.emit(find("Account number"), 0)
    assert Store(root).lists == {"Account number": ["12345678", "87654321"]}
    assert window.summary.text().endswith(": x") and find("Account number").childCount() == 2
    redact(window)
    text = text_of(next((root / "Output").iterdir()))
    assert "12345678" not in text and "654" not in text and "und Depot" in text

    answer("12345678\n87654321\n11112222")
    tree.itemDoubleClicked.emit(find("Account number"), 0)
    assert shown == ["", "12345678\n87654321"]

    def delete(item):
        tree.clearSelection()
        item.setSelected(True)
        window.remove_terms()

    delete(find("Account number", "87654321"))
    delete(find("Account number"))
    assert Store(root).lists["Account number"] == ["12345678", "11112222"]
    delete(find("City"))
    assert find("City") is None and Store(root).hidden == ["City"]


@pytest.mark.parametrize("word", [
    "02.01.2026", "2.1.2026", "02.01.26", "2.1.26", "2. Januar 2026", "Januar 2026"])
def test_date_of_birth_does_not_get_into_the_file_name(root, opened, word):
    window = opened()
    window.add_term(word)
    redact(window)
    assert "file name contains" in window.model.docs[0].status


def test_broker_entered_before_the_password(root, opened, monkeypatch):
    make(root / "Input" / "a.pdf", *LINES, user_pw="geheim", encryption=pymupdf.PDF_ENCRYPT_AES_256)
    window = opened()
    edit(window, 0, app.BANK, "Hand Bank")
    window.reload()
    wait(window)
    monkeypatch.setattr(QInputDialog, "getText", lambda *args: ("geheim", True))
    assert not window.password_button.isHidden()
    window.password_button.click()
    wait(window)
    doc = window.model.docs[0]
    assert (doc.bank, doc.kind, doc.isins, doc.date) == ("Hand Bank", "Kauf", [ISIN], "2026-01-02")
    window.reload()  # the password is still known
    wait(window)
    doc = window.model.docs[0]
    assert doc.status == "ready" and doc.bank == "Hand Bank"


def test_a_correction_leaves_the_other_doubts(root, opened):
    make(root / "Input" / "a.pdf", "Wertpapierabrechnung: Kauf", "Datum 02.01.2026", "Mustermann")
    window = opened()
    doc = window.model.docs[0]
    assert doc.status == "please check: broker not recognised, no ISIN found, date uncertain"
    edit(window, 0, app.BANK, "Hand Bank")
    assert doc.status == "please check: no ISIN found, date uncertain"
    window.reload()
    wait(window)
    assert window.model.docs[0].status == "please check: no ISIN found, date uncertain"
    edit(window, 0, app.DATE, "3.1.2026")
    edit(window, 0, app.ISINS, ISIN)
    assert window.model.docs[0].status == "ready"


def test_reloading_twice_keeps_corrections(root, opened):
    window = opened()
    edit(window, 0, app.BANK, "Hand Bank")
    edit(window, 0, app.DATE, "3.1.2026")
    window.reload()
    window.reload()
    wait(window)
    doc = window.model.docs[0]
    assert (doc.bank, doc.date, doc.kind) == ("Hand Bank", "2026-01-03", "Kauf")


def test_reload_does_nothing_during_a_run(root, opened):
    window = opened()
    docs = window.model.docs
    window.worker.run(lambda: time.sleep(0.2), lambda *_: None)
    window.check_all(True)
    window.start()
    window.reload()
    assert window.model.docs is docs
    wait(window)


def test_without_broker_nothing_is_written(root, opened):
    window = opened()
    edit(window, 0, app.BANK, "")
    redact(window)
    assert "choose a broker" in window.model.docs[0].status
    assert not (root / "Output").exists()


def test_result_without_own_words_is_noted(root, opened):
    make(root / "Input" / "a.pdf", "Wertpapierabrechnung: Kauf", ISIN, "Example Broker GmbH")
    window = opened()
    redact(window)
    assert "none of your own words found" in window.model.docs[0].status


def test_hidden_categories_come_back(root, opened):
    (root / "settings.json").write_text('{"suggestions": ["City"]}')
    window = opened()
    assert window.unhide.isHidden()
    window.term_list.topLevelItem(3).setSelected(True)
    window.remove_terms()
    assert not window.unhide.isHidden() and window.term_list.topLevelItemCount() == 3
    window.unhide.click()
    assert window.unhide.isHidden() and window.term_list.topLevelItemCount() == 4
    assert Store(root).hidden == []


def test_general_words_can_be_switched_off(root, opened):
    (root / "settings.json").write_text('{"words": ["Kauf", "Frau"]}')
    window = opened()
    window.general_list.item(0).setCheckState(Qt.CheckState.Unchecked)
    assert Store(root).general_off == ["Kauf"]
    redact(window)
    assert "Kauf" in text_of(root / "Output" / NAME)


def test_input_must_not_lie_in_the_output(root, opened, monkeypatch):
    window = opened()
    before = window.store.input
    monkeypatch.setattr(app.QFileDialog, "getExistingDirectory", lambda *args: str(root))
    window.change_folder("output")
    assert window.store.output != root and window.store.input == before


def test_closing_right_after_a_new_word(root, opened):
    window = opened()
    window.add_term("Beispielname")
    assert window.preview_timer.isActive()
    opened()  # closes the first one
    assert not window.preview_timer.isActive()


def test_words_with_the_value_behind_them(root, opened, monkeypatch):
    make(root / "Input" / "a.pdf", *LINES, "Vorgangsnummer: AB 123456")
    window = opened()
    head = window.term_list.topLevelItem(0)
    assert head.data(0, app.CATEGORY) == app.WITH_VALUE
    monkeypatch.setattr(QInputDialog, "getMultiLineText", lambda *args: ("Vorgangsnummer", True))
    before = window.store.fingerprint()
    window.edit_item(head)
    wait(window)
    assert "AB 123456" in window.preview_info.text()
    assert Store(root).with_value == ["Vorgangsnummer"] and window.store.fingerprint() != before
    redact(window)
    assert "123456" not in text_of(root / "Output" / NAME)
    window.term_list.topLevelItem(0).child(0).setSelected(True)
    window.remove_terms()
    assert Store(root).with_value == [] and window.store.fingerprint() == before
    window.term_list.topLevelItem(0).setSelected(True)
    window.remove_terms()  # stays, there is no other place for such words
    assert window.term_list.topLevelItem(0).data(0, app.CATEGORY) == app.WITH_VALUE
    assert window.store.hidden == []


def test_unexpected_errors_are_logged(root, opened, monkeypatch):
    window = opened()

    def broken(*args):
        raise ValueError("bad value 'Max Mustermann' in C:/Users/Max/a.pdf at 4711")

    monkeypatch.setattr(app.engine, "scanned_pages", broken)
    redact(window)
    assert "Unexpected error: ValueError, see errors.log" in window.model.docs[0].status
    log = (root / "errors.log").read_text("utf-8")
    assert "broken: raise ValueError" in log and "clean_pdf: " in log
    lines = [line for line in log.splitlines() if line.startswith("  ValueError")]
    assert lines and not any(word in line for word in ("Max", "4711", "a.pdf") for line in lines)


def test_refused_files_are_not_logged(root, opened, monkeypatch):
    def refused(*args):
        raise app.engine.NotSafe("Still found in the file: Mustermann.")

    monkeypatch.setattr(app.engine, "scanned_pages", refused)
    redact(opened())
    assert not (root / "errors.log").exists()


def test_a_word_with_its_value_is_enough_to_start(root, opened):
    (root / "settings.private.json").write_text('{"with_value": ["Vorgangsnummer"]}')
    make(root / "Input" / "a.pdf", *LINES, "Vorgangsnummer: AB 123456")
    redact(opened())
    assert "123456" not in text_of(root / "Output" / NAME)


def test_window_with_a_second_process(root, opened, monkeypatch):
    monkeypatch.setattr(work.Helper, "separate", True)
    make(root / "Input" / "b.pdf", *LINES, user_pw="geheim", encryption=pymupdf.PDF_ENCRYPT_AES_256)
    (root / "Input" / "c.pdf").write_bytes(b"no pdf")
    window = opened()
    assert window.worker.helper.pool is not None
    assert len(window.viewer.images) == 1 and window.viewer.images[0].width() > 1000
    assert [doc.status for doc in window.model.docs] == [
        "ready", "password needed", "Not a readable PDF file."]
    redact(window)
    assert window.model.docs[0].status.startswith("written, ")
    assert "Mustermann" not in text_of(root / "Output" / NAME)
    opened()  # closes the first one
    assert window.worker.helper.pool is None


def test_errors_of_the_second_process(tmp_path):
    helper = work.Helper()
    try:
        with pytest.raises(ValueError) as caught:
            helper.run(tmp_path, int, "Mustermann")
        assert caught.value.logged
        log = (tmp_path / "errors.log").read_text("utf-8")
        assert "work.py" in log and "Mustermann" not in log
        with pytest.raises(engine.NotSafe, match="crashed"):
            helper.run(tmp_path, os._exit, 1)
        assert "BrokenProcessPool" in (tmp_path / "errors.log").read_text("utf-8")
        assert helper.run(tmp_path, len, "abc") == 3  # started again
    finally:
        helper.stop()


def test_errors_that_cannot_be_passed_on(tmp_path):
    class Odd(Exception):
        def __init__(self, first, second):
            super().__init__(first)

    def broken():
        raise Odd(1, 2)

    with pytest.raises(RuntimeError, match="Odd") as caught:
        work.call(tmp_path, broken)
    assert caught.value.logged and "broken" in (tmp_path / "errors.log").read_text("utf-8")


def test_errors_are_logged_once(root, opened, monkeypatch):
    window = opened()
    monkeypatch.setattr(engine, "scanned_pages", lambda doc: 1 / 0)
    redact(window)
    log = (root / "errors.log").read_text("utf-8")
    assert log.count("PyMuPDF") == log.count("ZeroDivisionError: ") == 1


def test_second_process_ends_with_a_crashed_window(tmp_path):
    script = tmp_path / "crash.py"
    script.write_text("""
import os, pathlib
from pdf_redact import work
if __name__ == "__main__":
    print(work.Helper().run(pathlib.Path("."), os.getpid), flush=True)
    os._exit(1)
""")
    project = str(Path(__file__).parent.parent)
    done = subprocess.run([sys.executable, str(script)], cwd=tmp_path, capture_output=True,
                          text=True, timeout=30, env={**os.environ, "PYTHONPATH": project})
    helper = done.stdout.strip()
    assert helper.isdigit()
    for _ in range(50):
        # The output has the code page of the console, whatever Python expects.
        found = subprocess.run(["tasklist", "/FI", f"PID eq {helper}"], capture_output=True,
                               text=True, errors="replace").stdout
        if helper not in found:
            return
        time.sleep(0.1)
    raise AssertionError("the second process is still there")


def test_nothing_is_chosen_or_redacted_at_the_start(root, monkeypatch):
    def forbidden(*args):
        raise AssertionError("redacted unasked")

    monkeypatch.setattr(engine, "clean_pdf", forbidden)
    window = app.Window(Store(root))
    wait(window)
    assert window.current_doc() is None and not window.viewer.images
    assert window.viewer.text == app.NO_DOCUMENT and not window.details.isEnabled()
    assert not window.model.docs[0].checked and not window.start_button.isEnabled()
    window.start()
    assert not (root / "Output").exists() and "No document selected" in window.summary.text()
    window.close()


def wheel(viewer, x, y, notches, keys=Qt.KeyboardModifier.ControlModifier):
    view = viewer.viewport()
    QApplication.sendEvent(view, QWheelEvent(
        QPointF(x, y), QPointF(view.mapToGlobal(QPoint(x, y))), QPoint(), QPoint(0, 120 * notches),
        Qt.MouseButton.NoButton, keys, Qt.ScrollPhase.NoScrollPhase, False))


def test_zoom_with_the_mouse_wheel(root, opened):
    window = opened()
    window.resize(1400, 800)
    window.show()
    wait(window)
    viewer = window.viewer

    def under_mouse():
        point, page = viewer.canvas.mapFrom(viewer.viewport(), QPoint(200, 150)), viewer.places[0]
        return (point.x() - page.left()) / page.width(), (point.y() - page.top()) / page.height()

    before = under_mouse()
    wheel(viewer, 200, 150, 3)
    assert 1.4 < viewer.zoom < 1.6 and window.fit_button.text() == "152 %"
    assert under_mouse() == pytest.approx(before, abs=0.01)
    wheel(viewer, 200, 150, 50)
    assert viewer.zoom == 6 and viewer.canvas.width() > 3000
    wheel(viewer, 200, 150, -100)
    assert viewer.zoom == 0.25
    window.fit_button.click()
    assert viewer.zoom == 1 and window.fit_button.text() == "100 %"
    wheel(viewer, 200, 150, -1, Qt.KeyboardModifier.NoModifier)
    assert viewer.zoom == 1 and viewer.verticalScrollBar().value() > 0


def test_zoomed_pages_are_drawn_again_in_more_detail(root, opened):
    window = opened()
    window.resize(1400, 800)
    window.show()
    window.viewer.set_zoom(3.0)
    end = time.monotonic() + 10
    while not window.viewer.sharp and time.monotonic() < end:
        QApplication.processEvents()
        time.sleep(0.01)
    assert window.viewer.sharp[0].width() > window.viewer.images[0].width() * 1.5
    # The view stays in place to compare it with the original.
    window.viewer.verticalScrollBar().setValue(700)
    window.original_button.click()
    assert not window.viewer.images
    wait(window)
    assert window.viewer.verticalScrollBar().value() == 700 and window.viewer.zoom == 3
    assert "Removed" not in window.preview_info.text()


def test_searching_and_filtering_documents(root, opened):
    for name in "bcd":
        make(root / "Input" / f"{name}.pdf", *LINES, name)
    (root / "Input" / "e.pdf").write_bytes(b"no pdf")
    window = opened()

    def shown():
        window.show_counts()
        return "".join(doc.label[0] for doc in window.shown.shown())

    window.check(lambda doc: doc.label == "b.pdf")
    window.start()
    wait(window)
    for group, names in (("Done", "b"), ("Problems", "e"), ("To do", "acd"), ("All documents", "abcde")):
        window.group.setCurrentIndex(window.group.findData(group))
        assert shown() == names and window.group.currentText() == f"{group} ({len(names)})"
    window.search.setText("C.PDF")
    assert shown() == "c"
    window.check_all(True)  # only what is in the list
    assert [doc.label for doc in window.model.docs if doc.checked] == ["c.pdf"]
    window.show_counts()
    assert window.start_button.text() == "Redact 1 document"
    window.search.clear()
    window.check(lambda doc: doc.todo)
    assert [doc.label[0] for doc in window.model.docs if doc.checked] == ["a", "c", "d"]


def test_correcting_a_document_in_the_form(root, opened):
    make(root / "Input" / "b.pdf", *LINES, "second")
    window = opened()

    def enter(column, text):
        line = window.line_of(column)
        line.setText(text)
        line.setModified(True)
        line.editingFinished.emit()
        return line.text()

    assert window.line_of(app.BANK).text() == "Example Broker"
    assert window.fields[app.BANK].findText("Example Broker") == 0
    assert enter(app.BANK, "Hand Bank") == "Hand Bank"
    assert enter(app.DATE, "3.1.2026") == "2026-01-03"
    assert enter(app.DATE, "31.2.2026") == "2026-01-03" and "not a valid date" in window.summary.text()
    assert enter(app.ISINS, "XX1") == ISIN and "not a valid ISIN" in window.summary.text()
    assert window.new_name.text() == f"Hand Bank_Kauf_{ISIN}_2026-01-03.pdf"
    window.choose(1)
    assert window.line_of(app.BANK).text() == "Example Broker"
    assert [doc.bank for doc in window.model.docs] == ["Hand Bank", "Example Broker"]


def test_check_mark_by_mouse_and_keyboard(root, opened):
    window = opened()
    window.resize(1400, 800)
    window.show()
    QApplication.processEvents()
    view, doc = window.doc_list.viewport(), window.model.docs[0]

    def click(x):
        at = QPointF(x, window.doc_list.visualRect(window.shown.index(0, 0)).center().y())
        for kind, held in ((QEvent.Type.MouseButtonPress, Qt.MouseButton.LeftButton),
                           (QEvent.Type.MouseButtonRelease, Qt.MouseButton.NoButton)):
            QApplication.sendEvent(view, QMouseEvent(
                kind, at, QPointF(view.mapToGlobal(at.toPoint())), Qt.MouseButton.LeftButton, held,
                Qt.KeyboardModifier.NoModifier))

    click(15)
    assert doc.checked
    click(120)
    assert doc.checked
    click(15)
    assert not doc.checked
    for state in (True, False):
        QApplication.sendEvent(window.doc_list, QKeyEvent(
            QEvent.Type.KeyPress, Qt.Key.Key_Space, Qt.KeyboardModifier.NoModifier, " "))
        assert doc.checked == state
    assert not window.grab().isNull()  # draws the list and the pages


def test_exchanged_file_is_no_longer_selected(root, opened):
    window = opened()
    window.check_all(True)
    make(root / "Input" / "a.pdf", *LINES, "changed")
    window.reload()
    wait(window)
    assert not window.model.docs[0].checked


def write(line, text):
    """As typed with the keyboard"""
    line.selectAll()
    line.insert(text)
    assert line.isModified()


def test_chosen_document_stays_in_the_filtered_list(root, opened):
    for name in "abc":
        make(root / "Input" / f"{name}.pdf", "Wertpapierabrechnung: Kauf", ISIN,
             "Schlusstag 02.01.2026", "Mustermann", name)
    window = opened()
    window.group.setCurrentIndex(window.group.findData("Please check"))
    window.choose(1)
    QApplication.processEvents()
    write(window.line_of(app.BANK), "Hand Bank")
    window.line_of(app.BANK).editingFinished.emit()
    write(window.line_of(app.DATE), "5.1.2026")
    window.line_of(app.DATE).editingFinished.emit()
    docs = window.model.docs
    assert [(doc.bank, doc.date) for doc in docs] == [
        ("", "2026-01-02"), ("Hand Bank", "2026-01-05"), ("", "2026-01-02")]
    window.choose(2)
    QApplication.processEvents()
    assert window.shown.shown() == [docs[0], docs[2]] and window.current_doc() is docs[2]


def test_unfinished_entry_survives_reloading(root, opened):
    window = opened()
    write(window.line_of(app.DATE), "3.1.2026")
    window.reload()
    wait(window)
    assert window.line_of(app.DATE).text() == "2026-01-03" == window.model.docs[0].date
    write(window.line_of(app.BANK), "Hand Bank")
    redact(window)
    assert (root / "Output" / f"Hand Bank_Kauf_{ISIN}_2026-01-03.pdf").exists()


def test_typing_is_not_overwritten_by_the_background(root, opened):
    window = opened()
    line = window.line_of(app.DATE)
    write(line, "3.1.")
    window.model.refresh(window.model.docs[0])
    assert line.text() == "3.1."


def test_damaged_files_cannot_be_selected(root, opened):
    (root / "Input" / "b.pdf").write_bytes(b"no pdf")
    window = opened()
    assert not window.model.setData(window.model.index(1, app.CHECK), Qt.CheckState.Checked.value,
                                    Qt.ItemDataRole.CheckStateRole)
    assert not window.model.docs[1].checked


def test_every_isin_must_be_valid(root, opened):
    window = opened()
    index = window.model.index(0, app.ISINS)
    assert not window.model.setData(index, f"{ISIN}, XX000SAMPL17")
    assert window.model.setData(index, f"{ISIN.lower()} XX000SAMPL16;")
    assert window.model.docs[0].isins == [ISIN, "XX000SAMPL16"]


def test_broker_is_not_completed_unasked(root, opened):
    line = opened().line_of(app.BANK)
    line.clear()
    QApplication.sendEvent(line, QFocusEvent(QEvent.Type.FocusIn))
    for letter in "Example":
        QApplication.sendEvent(line, QKeyEvent(
            QEvent.Type.KeyPress, 0, Qt.KeyboardModifier.NoModifier, letter))
    assert line.text() == "Example"


def test_doubts_stay_until_they_are_confirmed(root, opened):
    make(root / "Input" / "a.pdf", "Wertpapierabrechnung: Kauf", "Datum 02.01.2026", "Mustermann",
         "Example Broker GmbH")
    window = opened()
    redact(window)
    for status in ("written, please", "already in output, please"):
        doc = window.model.docs[0]
        assert doc.status.startswith(status) and "no ISIN found; date uncertain" in doc.status
        window = opened()
    window.line_of(app.DATE).returnPressed.emit()
    assert window.model.docs[0].status == "please check: no ISIN found"
    write(window.line_of(app.ISINS), "XX1")
    window.line_of(app.ISINS).returnPressed.emit()  # not valid, so nothing is confirmed
    assert window.model.docs[0].status == "please check: no ISIN found"
    window.line_of(app.ISINS).returnPressed.emit()
    assert window.model.docs[0].status == "ready"
    redact(window)
    assert opened().model.docs[0].status == "already in output"


def test_missing_broker_cannot_be_confirmed(root, opened):
    make(root / "Input" / "a.pdf", *LINES[:3], "Mustermann")
    window = opened()
    window.line_of(app.BANK).returnPressed.emit()
    assert "broker not recognised" in window.model.docs[0].status


def test_results_of_an_older_version_are_out_of_date(root, opened, monkeypatch):
    window = opened()
    redact(window)
    assert opened().model.docs[0].status == "already in output"
    monkeypatch.setattr(engine, "VERSION", engine.VERSION + 1)
    doc = opened().model.docs[0]
    assert doc.status == "written by an older version, redact again" and doc.todo


def test_nothing_changes_during_a_run(root, opened):
    window = opened()
    window.worker.run(lambda: time.sleep(0.2), lambda *_: None)
    window.check_all(True)
    window.start()
    fixed = (window.words_tab, window.general_tab, window.form, window.reload_button,
             window.selection, window.folder_labels["output"])
    assert not any(widget.isEnabled() for widget in fixed) and not window.progress.isHidden()
    wait(window)
    assert all(widget.isEnabled() for widget in fixed) and window.progress.isHidden()


def test_outdated_preview_is_not_shown(root, opened, monkeypatch):
    doc = pymupdf.open(root / "Input" / "a.pdf")
    doc.new_page()
    doc.save(root / "Input" / "b.pdf")
    window = opened()
    real, seen = work.preview, []

    def slow(path, *rest):
        seen.append(path.name)
        time.sleep(0.3)
        return real(path, *rest)

    monkeypatch.setattr(work, "preview", slow)
    window.load_preview()
    while not seen:
        time.sleep(0.01)
    shown = []
    monkeypatch.setattr(window, "show_pages", lambda images, info: shown.append(len(images)))
    window.choose(1)
    window.load_preview()
    window.preview_timer.stop()
    end = time.monotonic() + 10
    while len(shown) < 2 and time.monotonic() < end:
        QApplication.processEvents()
    assert seen == ["a.pdf", "b.pdf"] and shown == [0, 2]


def test_preview_names_what_is_missing(root, opened):
    (root / "settings.private.json").write_text(
        '{"terms": ["Mustermann", "Unbekannt"], "with_value": ["Vorgangsnummer"]}')
    doc = pymupdf.open()
    for number in range(work.PREVIEW_PAGES + 2):
        doc.new_page().insert_text((50, 60), f"Mustermann und noch mehr Text, Seite {number}")
    doc.save(root / "Input" / "a.pdf")
    window = opened()
    text = window.preview_info.text()
    assert "Not found: Unbekannt, Vorgangsnummer" in text and "Showing 30 of 32 pages" in text
    assert len(window.viewer.images) == work.PREVIEW_PAGES


def test_very_large_pages_are_shown_smaller(tmp_path):
    doc = pymupdf.open()
    doc.new_page(width=14400, height=14400).insert_text((50, 60), "Kauf und noch mehr Text")
    doc.save(tmp_path / "a.pdf")
    data, [(_bytes, width, height, _stride)], *_rest = work.preview(tmp_path / "a.pdf", [], "", True)
    assert 1500 < width <= work.LARGEST and height == width
    assert 3000 < work.render(data, {0: 300})[0][1] <= work.LARGEST_SHARP


def test_sharpness_has_a_limit(root, opened):
    window = opened()
    window.resize(1400, 800)
    window.show()
    wanted = []
    window.viewer.blurred.disconnect()
    window.viewer.blurred.connect(wanted.append)
    window.viewer.set_zoom(6)
    window.viewer.look_sharp()
    assert wanted == [{0: 300}]


def test_moving_the_page_with_the_mouse(root, opened):
    window = opened()
    window.resize(1400, 800)
    window.show()
    wait(window)
    view, bar = window.viewer.viewport(), window.viewer.verticalScrollBar()

    def send(kind, y):
        at = QPointF(200, y)
        QApplication.sendEvent(view, QMouseEvent(
            kind, at, QPointF(view.mapToGlobal(at.toPoint())), Qt.MouseButton.LeftButton,
            Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier))

    send(QEvent.Type.MouseButtonPress, 300)
    send(QEvent.Type.MouseMove, 220)
    assert bar.value() == 80
    send(QEvent.Type.MouseButtonRelease, 220)
    send(QEvent.Type.MouseMove, 100)
    assert bar.value() == 80


def test_closing_does_not_wait_forever(root, opened, monkeypatch):
    monkeypatch.setattr(work.Helper, "separate", True)
    monkeypatch.setattr(app, "PATIENCE", 0.3)
    window = opened()
    results = []

    def job():
        try:
            window.worker.in_helper(time.sleep, 60)
        except engine.NotSafe as error:
            results.append(str(error))

    window.worker.run(job, lambda *_: None)
    start = time.monotonic()
    window.close()
    assert time.monotonic() - start < 5 and results == ["cancelled"]
    assert not (root / "errors.log").exists()


def test_selecting_takes_one_click(root, opened):
    for name in "bcd":
        make(root / "Input" / f"{name}.pdf", *LINES, name)
    (root / "Input" / "e.pdf").write_bytes(b"damaged")
    window = opened()
    box, new = window.select_all, window.select_new

    def state():
        window.show_counts()
        return box.checkState(), "".join(doc.label[0] for doc in window.model.docs if doc.checked)

    none, some, every = (Qt.CheckState.Unchecked, Qt.CheckState.PartiallyChecked,
                         Qt.CheckState.Checked)
    assert state() == (none, "") and box.text() == "0 of 5 selected"
    box.click()
    assert box.checkState() == every and state() == (every, "abcd")  # not the damaged one
    box.click()
    assert box.checkState() == none and state() == (none, "")
    window.check(lambda doc: doc.label == "b.pdf")
    assert state() == (some, "b")
    box.click()
    assert state() == (every, "abcd")

    # Only what is in the list, also if other documents were selected before
    window.shown.keep = None
    window.doc_list.setCurrentIndex(window.shown.index(-1, 0))
    window.search.setText("b.pdf")
    assert state() == (some, "abcd")
    box.click()
    assert state() == (every, "b")
    window.search.clear()
    assert state() == (some, "b")

    window.model.docs[0].todo = False
    window.show_counts()
    assert new.text() == "New and changed (3)" and new.isEnabled()
    new.click()
    assert state() == (some, "bcd")
    for doc in window.model.docs:
        doc.todo = False
    window.show_counts()
    assert new.text() == "New and changed (0)" and not new.isEnabled()


def test_marking_rows_in_the_preview(root, opened, monkeypatch):
    doc = pymupdf.open()
    page = doc.new_page()
    for x, y, text in [(50, 60, "Wertpapierabrechnung: Kauf Example Broker GmbH"), (50, 100, "Kennung"),
                       (200, 100, "Anna"), (300, 100, "Bernd"), (420, 100, "Kunde"), (500, 100, "Clara"),
                       (50, 120, "Kurs"), (200, 120, "99,10")]:
        page.insert_text((x, y), text, fontsize=10)
    doc.save(root / "Input" / "a.pdf")
    window = opened()
    window.resize(1400, 800)
    window.show()
    wait(window)
    answers, asked = [], []
    window.store.other.clear()  # and nothing but rows
    monkeypatch.setattr(QInputDialog, "getMultiLineText",
                        lambda *args: asked.append(args[-1]) or answers.pop())
    viewer = window.viewer

    def drag(left, top, right, bottom):
        place = viewer.places[0]
        scale = place.width() / 595
        ends = [viewer.canvas.mapTo(viewer.viewport(), QPoint(
            round(place.left() + x * scale), round(place.top() + y * scale)))
            for x, y in ((left, top), (right, bottom))]
        for kind, at in ((QEvent.Type.MouseButtonPress, ends[0]), (QEvent.Type.MouseMove, ends[1]),
                         (QEvent.Type.MouseButtonRelease, ends[1])):
            QApplication.sendEvent(viewer.viewport(), QMouseEvent(
                kind, QPointF(at), QPointF(viewer.viewport().mapToGlobal(at)),
                Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier))
            if kind == QEvent.Type.MouseMove:
                viewer.grab()  # draws the frame
        end = time.monotonic() + 10
        while window.summary.text().startswith("Reading") and time.monotonic() < end:
            QApplication.processEvents()
            time.sleep(0.01)
        wait(window)

    drag(45, 90, 340, 105)
    assert not asked  # moves the page
    window.mark_button.click()
    assert viewer.viewport().cursor().shape() == Qt.CursorShape.CrossCursor
    drag(45, 90, 46, 91)  # a mere click
    drag(45, 400, 340, 420)
    assert not asked and "No row found" in window.summary.text()
    answers.append(("", False))
    drag(45, 90, 340, 105)
    assert asked == ["Kennung"] and not window.store.rows
    answers.append(("Kennung\n", True))
    drag(340, 105, 45, 90)  # also the other way round
    assert window.store.rows == ["Kennung"] and 0.4 < window.store.row_widths["Kennung"] < 0.6
    assert "Kennung (1×)" in window.preview_info.text()
    # The same row again, in the redacted preview, now up to the end of the line
    answers.append(("KENNUNG", True))
    drag(45, 90, 560, 105)
    assert window.store.rows == ["Kennung"] and not window.store.row_widths["Kennung"]
    assert Store(root).row_terms() == {"Kennung": 0}
    head = window.term_list.topLevelItem(1)
    assert head.text(0) == app.ROWS and "end of the line" in head.child(0).toolTip(0)
    window.store.row_widths["Kennung"] = 0.5
    window.change_term(app.ROWS, "Kennung", "Kurs")
    assert window.store.row_terms() == {"Kurs": 0.5}
    window.mark_button.click()
    assert viewer.viewport().cursor().shape() == Qt.CursorShape.ArrowCursor
    redact(window)
    assert "99,10" not in text_of(window.model.docs[0].written)
