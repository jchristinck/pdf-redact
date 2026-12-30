"""The slow work on PDFs, done in a second process.

Python lets only one thread compute at a time, so a thread of its own would still
make the window stall. No Qt in here: the second process does not need it.
"""

from __future__ import annotations

import ctypes
import hashlib
import multiprocessing
import os
import pickle
import sys
import threading
from collections.abc import Callable
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from pathlib import Path
from typing import Any

import pymupdf

from . import engine, errorlog
from .detect import Broker, Detection, detect

PREVIEW_PAGES = 30
DPI = 130  # of the preview; larger only for the pages that are looked at
# Pixels along the longer side. Very large pages would not fit into the memory.
LARGEST, LARGEST_SHARP = 2000, 5000
# Pixels, width, height, bytes per line
Picture = tuple[bytes, int, int, int]


class Helper:
    """The second process. It starts with the first job, and again after a crash."""

    # The tests switch this off where they replace parts of the program.
    separate = True

    def __init__(self) -> None:
        self.pool: ProcessPoolExecutor | None = None
        self.killed = False

    def run(self, folder: Path, job: Callable, *args: Any) -> Any:
        """Waits for the result. folder: where errors are logged"""
        if not self.separate:
            return call(folder, job, *args)
        if self.pool is None:
            self.pool = ProcessPoolExecutor(
                1, multiprocessing.get_context("spawn"), initializer=prepare)
        try:
            return self.pool.submit(call, folder, job, *args).result()
        except BrokenProcessPool as error:
            self.stop()
            if self.killed:
                raise engine.NotSafe("cancelled") from None
            errorlog.write(error, folder)
            raise engine.NotSafe("The PDF library crashed while working on this file.") from None

    def stop(self) -> None:
        if self.pool:
            self.pool.shutdown()
        self.pool = None

    def kill(self) -> None:
        """Ends a job that takes too long. Results are only written by the first process."""
        self.killed = True
        for process in multiprocessing.active_children():
            process.terminate()


def prepare() -> None:
    """The window and other programs go first. If the window crashes, this ends too."""
    threading.Thread(target=end_with_window, daemon=True).start()
    if sys.platform == "win32":
        below_normal = 0x4000
        kernel = ctypes.windll.kernel32
        kernel.GetCurrentProcess.restype = ctypes.c_void_p
        kernel.SetPriorityClass(ctypes.c_void_p(kernel.GetCurrentProcess()), below_normal)


def end_with_window() -> None:
    if window := multiprocessing.parent_process():
        window.join()
        os._exit(1)


def call(folder: Path, job: Callable, *args: Any) -> Any:
    try:
        return job(*args)
    except engine.NotSafe:
        raise
    except Exception as error:
        # Here, because the place of the error does not get to the other process.
        errorlog.write(error, folder)
        try:
            pickle.loads(pickle.dumps(error))
        except Exception:
            error = RuntimeError(type(error).__name__)
        error.logged = True
        raise error from None


def read_document(path: Path, password: str, brokers: list[Broker]) -> tuple[str, Detection]:
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    with engine.open_pdf(path, password) as doc:
        return digest, detect("\n".join(page.get_text(sort=True) for page in doc), brokers)


def rows_at(path: Path, password: str, number: int,
            area: tuple[float, float, float, float]) -> list[tuple[str, float]]:
    """area: the marked part of the page, as shares of its width and height"""
    with engine.open_pdf(path, password) as doc:
        engine.strip_hidden_places(doc)  # as before the redaction
        page = doc[number]
        size = page.rect
        return engine.rows_at(page, pymupdf.Rect(
            area[0] * size.width, area[1] * size.height, area[2] * size.width, area[3] * size.height))


def picture(page: pymupdf.Page, dpi: int, largest: int) -> Picture:
    longer = max(page.rect.width, page.rect.height, 1)
    pix = page.get_pixmap(dpi=max(1, min(dpi, int(72 * largest / longer))), alpha=False)
    return bytes(pix.samples), pix.width, pix.height, pix.stride


def render(data: bytes, wanted: dict[int, int]) -> dict[int, Picture]:
    """wanted: page -> dots per inch"""
    with pymupdf.open(stream=data, filetype="pdf") as doc:
        return {number: picture(doc[number], dpi, LARGEST_SHARP) for number, dpi in wanted.items()}


def preview(
    path: Path, terms: list[engine.Term], password: str, original: bool
) -> tuple[bytes, list[Picture], int, dict[str, int], list[str]]:
    """(document, its first pages, number of pages, places removed per word, notes)"""
    if original:
        with engine.open_pdf(path, password) as doc:
            data, hits, notes = doc.tobytes(encryption=pymupdf.PDF_ENCRYPT_NONE), {}, []
    else:
        data, hits, notes = engine.clean_pdf(path, terms, password)
    with pymupdf.open(stream=data, filetype="pdf") as doc:
        pictures = [picture(page, DPI, LARGEST)
                    for page in doc.pages(0, min(PREVIEW_PAGES, len(doc)))]
        return data, pictures, len(doc), hits, notes
