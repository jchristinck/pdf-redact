"""Log of unexpected errors.

It says where in the program something went wrong, never what the statement
contains: no file names, no words, no text of the document.
"""

from __future__ import annotations

import platform
import re
import traceback
from datetime import datetime
from pathlib import Path

import pymupdf

NAME = "errors.log"
LARGEST = 200_000


def describe(error: BaseException) -> str:
    """The message without anything that may come from a document or a path."""
    steps = traceback.extract_tb(error.__traceback__)
    if type(error).__module__.startswith("pymupdf") or steps and "pymupdf" in steps[-1].filename:
        # These messages quote the file, in no fixed form. Only the number is safe.
        code = re.match(r"code=\d+", str(error))
        return f"{type(error).__name__}{': ' + code[0] if code else ''}"
    # A value usually stands in quotation marks or brackets, or behind a colon.
    text = re.sub(r"(['\"“‘(<\[{]).*(['\"”’)>\]}])", r"\1…\2", str(error), flags=re.DOTALL)
    text = re.sub(r"\S*[\\/@]\S*", "…", re.sub(r"\d", "#", text.partition(":")[0]))
    return f"{type(error).__name__}: {' '.join(text.split())[:200]}"


def entry(error: BaseException) -> str:
    lines = [f"{datetime.now():%Y-%m-%d %H:%M:%S}  Python {platform.python_version()}, "
             f"PyMuPDF {pymupdf.VersionBind}"]
    seen: list[BaseException] = []
    cause: BaseException | None = error
    while cause and cause not in seen:
        seen.append(cause)
        lines.append(f"  {describe(cause)}")
        # The line of code, never the values in it.
        lines += [f"    {Path(step.filename).name}:{step.lineno} {step.name}: {step.line}"
                  for step in traceback.extract_tb(cause.__traceback__)]
        cause = cause.__cause__ or cause.__context__
    return "\n".join(lines) + "\n\n"


def write(error: BaseException, folder: Path) -> None:
    path = folder / NAME
    try:
        old = path.read_text("utf-8", "replace") if path.exists() else ""
        if len(old) > LARGEST:  # only the later half, from the start of an entry
            path.write_text(old[len(old) // 2 :].partition("\n\n")[2], "utf-8")
        with path.open("a", encoding="utf-8") as file:
            file.write(entry(error))
    except OSError:
        pass  # the window shows the error anyway
