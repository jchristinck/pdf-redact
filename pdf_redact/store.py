"""Settings, word list and output files. Everything is kept in the program folder."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import uuid
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent


@dataclass
class Result:
    """What was written for an original."""

    path: str = ""
    checksum: str = ""  # of the written file, to notice if it was exchanged
    bank: str = ""
    kind: str = ""
    isins: list[str] = field(default_factory=list)
    date: str = "?"  # written before there were dates
    edited: list[str] = field(default_factory=list)  # which of them were corrected by hand
    words: str = ""  # fingerprint of the word list that was used
    notes: list[str] = field(default_factory=list)
    version: int = 0  # of the redaction, see engine.VERSION


FIELDS = ("bank", "kind", "isins", "date")


class Store:
    def __init__(self, root: Path = ROOT) -> None:
        # Part of the repository: general words and suggestions. Never written to.
        self.public = root / "settings.json"
        # Ignored by Git: own words, folders and everything else that is saved.
        self.file = root / "settings.private.json"
        self.brokers = root / "brokers.json"
        self.input = root / "Input"
        self.output = root / "Output"
        # Category, usually one of the suggestions -> own words. Words without a
        # category are in "other".
        self.lists: dict[str, list[str]] = {}
        self.other: list[str] = []
        # Words such as "Order number": the value behind them is removed as well.
        self.with_value: list[str] = []
        # First columns of tables, whose rows are removed, and how far they go as a share
        # of the page width. Without an entry, up to the end of the line.
        self.rows: list[str] = []
        self.row_widths: dict[str, float] = {}
        # Suggestions that are not shown.
        self.hidden: list[str] = []
        # Checksum of an original -> its result, so that a second run replaces
        # the earlier file instead of adding "(2)".
        self.written: dict[str, Result] = {}
        # General words that are switched off.
        self.general_off: list[str] = []
        shared = read_json(self.public)
        self.general = words_in(shared, "words", self.public)
        self.suggestions = words_in(shared, "suggestions", self.public)
        data = read_json(self.file)
        self.input = folder_in(data, "input", self.input, self.file)
        self.output = folder_in(data, "output", self.output, self.file)
        self.other = words_in(data, "terms", self.file)
        lists = entry(data, "lists", {}, self.file)
        self.lists = {label: words_in(lists, label, self.file) for label in lists}
        self.with_value = words_in(data, "with_value", self.file)
        self.rows = words_in(data, "rows", self.file)
        self.row_widths = entry(data, "row_widths", {}, self.file)
        if not all(type(width) in (int, float) and 0 <= width <= 1
                   for width in self.row_widths.values()):
            raise ValueError(f"{self.file.name}: \"row_widths\" must contain numbers from 0 to 1")
        self.hidden = words_in(data, "hidden", self.file)
        self.general_off = words_in(data, "general_off", self.file)
        self.take_over(entry(data, "suggested", {}, self.file))
        self.written = {digest: read_result(value, self.file)
                        for digest, value in entry(data, "written", {}, self.file).items()}

        known = {"input", "output", "terms", "lists", "with_value", "rows", "row_widths",
                 "hidden", "general_off", "suggested", "written"}
        # Of a newer version, for example.
        self.unknown = {key: value for key, value in data.items() if key not in known}

    def take_over(self, suggested: dict[str, str]) -> None:
        """Older versions kept one word per suggestion, or "" for a hidden one."""
        if not all(isinstance(word, str) for word in suggested.values()):
            raise ValueError(f"{self.file.name}: the values in \"suggested\" must be texts")
        known = {word.casefold() for word in self.other}
        placed = set()
        for label, word in suggested.items():
            if not word:
                self.hidden.append(label)
            elif word.casefold() in known:  # otherwise it was deleted later on
                self.lists.setdefault(label, []).append(word)
                placed.add(word.casefold())
        self.other = [word for word in self.other if word.casefold() not in placed]

    @property
    def terms(self) -> list[str]:
        """All own words, each once."""
        unique: dict[str, str] = {}
        for word in (*self.other, *(word for words in self.lists.values() for word in words)):
            unique.setdefault(word.casefold(), word)
        return list(unique.values())

    def save(self) -> None:
        data = {
            **self.unknown,
            "input": str(self.input),
            "output": str(self.output),
            "terms": self.other,
            "lists": self.lists,
            "with_value": self.with_value,
            "rows": self.rows,
            "row_widths": {word: width for word, width in self.row_widths.items()
                           if width and word in self.rows},
            "hidden": self.hidden,
            "general_off": self.general_off,
            "written": {digest: asdict(result) for digest, result in self.written.items()},
        }
        replace_file(self.file, json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8"))

    def row_terms(self) -> dict[str, float]:
        return {word: self.row_widths.get(word, 0) for word in self.rows}

    def active_general(self) -> list[str]:
        """The general words that are switched on and not among the own words."""
        own = {word.casefold() for word in self.terms}
        return [word for word in self.general
                if word not in self.general_off and word.casefold() not in own]

    def fingerprint(self) -> str:
        """Changes with every word that is added, removed or switched."""
        words = [sorted(self.terms), sorted(self.active_general())]
        if self.with_value:  # results from before this list existed stay valid
            words.append(sorted(self.with_value))
        if self.rows:
            words.append(["rows", *map(list, sorted(self.row_terms().items()))])
        return hashlib.sha256(json.dumps(words).encode()).hexdigest()

    def categories(self) -> list[str]:
        """Those with words first, then the suggestions that are still empty."""
        order = [*self.suggestions, *(label for label in self.lists if label not in self.suggestions)]
        return [*(label for label in order if self.lists.get(label)),
                *(label for label in self.suggestions
                  if not self.lists.get(label) and label not in self.hidden)]

    def previous(self, digest: str) -> Path | None:
        """The result of an earlier run, if it is still there and unchanged."""
        result = self.written.get(digest)
        if not result or not result.path:
            return None
        path = Path(result.path)
        if path.parent != self.output or not path.is_file():
            return None
        # Entries of older versions have no checksum.
        return path if result.checksum in ("", checksum(path.read_bytes())) else None

    def write(self, digest: str, stem: str, data: bytes, details: Result | None = None) -> Path:
        old = self.previous(digest)
        if old and re.fullmatch(re.escape(stem) + r"(?: \(\d+\))?", old.stem):
            path = old
        else:
            path = free_path(self.output, stem)
        self.output.mkdir(parents=True, exist_ok=True)
        before = path.read_bytes() if path == old else None
        replace_file(path, data)
        for other in self.written.values():
            if other.path == str(path):  # its file was removed, the name is taken now
                other.path = ""
        result = details or Result()
        result.path, result.checksum = str(path), checksum(data)
        known = self.written.get(digest)
        self.written[digest] = result
        try:
            self.save()
        except OSError:  # without the entry, the next run would add a "(2)"
            if before is None:
                path.unlink()
            else:
                replace_file(path, before)
            self.written.pop(digest)
            if known:
                known.path = str(old) if old else ""
                self.written[digest] = known
            raise
        if old and old != path:
            try:
                old.unlink()
            except OSError:  # open in another program
                result.notes.append(f"the earlier result {old.name} could not be deleted")
                self.save()
        return path


def checksum(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def entry(data: dict[str, Any], key: str, default: Any, path: Path) -> Any:
    value = data.get(key, default)
    if type(value) is not type(default):
        names = {str: "a text", list: "a list", dict: "an object", bool: "true or false",
                 int: "a number"}
        raise ValueError(f"{path.name}: \"{key}\" must be {names[type(default)]}")
    return value


def folder_in(data: dict[str, Any], key: str, default: Path, path: Path) -> Path:
    folder = Path(entry(data, key, str(default), path))
    if not folder.is_absolute():
        raise ValueError(f"{path.name}: \"{key}\" must be a full path")
    return folder


def words_in(data: dict[str, Any], key: str, path: Path) -> list[str]:
    words = entry(data, key, [], path)
    if not all(isinstance(word, str) for word in words):
        raise ValueError(f"{path.name}: \"{key}\" must contain texts only")
    return list(words)


def read_result(value: Any, path: Path) -> Result:
    if isinstance(value, str):  # older versions only saved the path
        return Result(value)
    if not isinstance(value, dict):
        raise ValueError(f"{path.name}: the values in \"written\" must be objects")
    if isinstance(value.get("edited"), bool):  # older versions did not know which
        value = value | {"edited": list(FIELDS) if value["edited"] else []}
    empty = Result()
    found = {f.name: entry(value, f.name, getattr(empty, f.name), path) for f in fields(Result)}
    for key in ("isins", "notes", "edited"):
        words_in(found, key, path)
    return Result(**found)


def read_json(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text("utf-8-sig"))
    except ValueError as exc:
        raise ValueError(f"{path.name} cannot be read: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"{path.name} cannot be read: it must be an object")
    return data


def list_pdfs(folder: Path, output: Path) -> list[Path]:
    if not folder.is_dir():
        return []
    unique: dict[Path, Path] = {}
    # A link to a folder may list the same file many times; the shortest path counts.
    for path in sorted(folder.rglob("*"), key=lambda p: len(p.parts)):
        if path.suffix.lower() == ".pdf" and path.is_file() and not inside(path, output):
            unique.setdefault(path.resolve(), path)
    return sorted(unique.values(), key=lambda p: str(p).casefold())


def inside(path: Path, folder: Path) -> bool:
    return path.resolve().is_relative_to(folder.resolve())


def free_path(folder: Path, stem: str) -> Path:
    path, number = folder / f"{stem}.pdf", 2
    while path.exists():
        path, number = folder / f"{stem} ({number}).pdf", number + 1
    return path


def replace_file(path: Path, data: bytes) -> None:
    temp = path.with_name(f"{uuid.uuid4().hex[:12]}.tmp")
    try:
        temp.write_bytes(data)
        os.replace(temp, path)
    finally:
        with contextlib.suppress(OSError):
            temp.unlink(missing_ok=True)
