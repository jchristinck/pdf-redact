"""Removes personal details from PDF statements.

The text is deleted from the file, not just covered. The remaining text stays
readable. Everything runs on this computer.
"""

from __future__ import annotations

import itertools
import re
import unicodedata
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field, replace
from functools import lru_cache
from pathlib import Path
from typing import NamedTuple

import pymupdf

# Shorter terms ("Max", a postal code) only count as a whole word, otherwise
# they would also remove parts of amounts and of other words.
LONG = 8
TEXT_FLAGS = pymupdf.TEXT_PRESERVE_WHITESPACE | pymupdf.TEXT_PRESERVE_LIGATURES
# The usual spelling counts with any check digits; other separators, also a line
# break, only if the check digits are right, because they may join other numbers.
IBAN = re.compile(r"\bDE\d{2}(?: ?\d){18}\b")
LOOSE_IBAN = re.compile(
    r"(?:(?<![^\W_])|(?<=IBAN))D\s*E(?:[\s\-\u00ad\u200b\u2010-\u2015|/]{0,6}\d){20}(?!\d)",
    re.IGNORECASE)
# Letters that Unicode does not split into a base letter and an accent.
PLAIN = str.maketrans(
    {"ø": "o", "ł": "l", "đ": "d", "ı": "i", "æ": "ae", "œ": "oe", "ð": "d", "þ": "th"})
UMLAUTS = {"ä": ("a", "ae"), "ö": ("o", "oe"), "ü": ("u", "ue"),
           "ae": ("ae", "a"), "oe": ("oe", "o"), "ue": ("ue", "u")}
# What may stand between a word and its value: "-Nr.", "(Kunde)", a colon, also ".:"
# after a word that ends with an abbreviation.
SIGNS = r"[\s.#*/|\-\u2010-\u2015]*"
BEFORE_VALUE = re.compile(rf"(?:\s*-?\s*(?:nrn?|nummern?|no|numbers?)\b)?{SIGNS}(?:\([^)\d]*\))?"
                          rf"{SIGNS}(?P<colon>[:=]?){SIGNS}", re.IGNORECASE)
# A value with a digit, also in groups ("AB 1234 5678", "4711 ABC 0815"), but without
# the number of shares or the amount that follows.
UNIT = (r" ?(?:St(?:(?:ü|ue)ck|c?k)?(?:e|en)?\b|Anteile?n?\b|EUR\b|Euro\b|USD\b|CHF\b|GBP\b|Uhr\b"
        r"|Prozent\b|€|%|x\b)")
OTHER_NUMBER = r"(?:ISIN|WKN|BIC|BLZ|EUR|USD|CHF|GBP|AM|UM|VOM|VON|BIS|ZU|ZUM|DER|DIE|DAS|TAG)\b"
CODE = re.compile(rf"(?<!\S)(?:[A-Z]{{1,5}} )?[^\s,;:]*\d(?:[^\s,;]|,\d)*"
                  rf"(?:(?: ?[/-] ?| )(?:(?!{OTHER_NUMBER})[A-Z]{{1,3}} )?"
                  rf"[A-Za-z]{{0,3}}\d[\dA-Za-z/-]*(?=[,;.)]?(?:\s|$))(?!{UNIT}))*")
# Between several values of a word.
JOINT = re.compile(r"(?:\s*(?:[,;+&/|\u2010-\u2015-]|\b(?:und|u\.|sowie|oder|bis|and|or|to)(?!\w)))+\s*",
                   re.IGNORECASE)
# "WKN 123456" is another word with its value, "AB 1234" is not.
PREFIX = re.compile(r"[A-Z]{3,5} ")
CURRENCY = re.compile(r"(?:EUR|USD|CHF|GBP|€) ?")
YEAR = re.compile(r"(?:19|20)\d\d")
ISIN = re.compile(r"[A-Z]{2}[A-Z0-9]{9}\d")
# Any other value, up to the next word with a colon.
FREE = re.compile(r"[^:]+?(?=\s+[^\s:]+:|\s*$)")
DAY_OR_AMOUNT = re.compile(r"\d{1,2}\.\d{1,2}\.(?:\d{2,4})?|\d{4}-\d\d-\d\d|[\d.]+,\d+")
# A string in brackets, which may contain one more pair of brackets.
LITERAL = rb"\(((?:\\.|[^\\()]|\((?:\\.|[^\\()])*\))*)\)"
# Everything else in these objects is not needed to show the pages.
CATALOG_KEYS = {"Type", "Version", "Pages"}
PAGE_KEYS = {"Type", "Parent", "Kids", "Count", "Resources", "MediaBox", "CropBox", "Rotate",
             "UserUnit", "Contents", "Group"}
ACTUAL_TEXT = re.compile(
    rb"/(?:ActualText|Alt|E)\s*(?:\((?:\\.|[^\\()])*\)|<[0-9A-Fa-f\s]*>)", re.DOTALL
)


# Goes up with every change to what is removed: results of an earlier version are then
# marked as out of date.
VERSION = 2


class NotSafe(Exception):
    """The file could not be redacted reliably; nothing is written."""


class NeedsPassword(NotSafe):
    """The file is encrypted and the given password does not open it."""


@dataclass(frozen=True)
class Term:
    label: str
    folded: str
    # From the public list: only whole words, and not worth a note.
    general: bool = False
    # Such as "Order number": the value that stands behind it is removed as well.
    value: bool = False
    # The first column of a table: all of the row is removed, but only where it starts so.
    row: bool = False
    # How far the row goes, as a share of the width of the page; 0 is up to its end.
    width: float = 0


@lru_cache(maxsize=10000)
def fold_char(char: str) -> str:
    return fold(char)


def fold(text: str) -> str:
    """Letters and digits only, without case and accents."""
    flat = unicodedata.normalize("NFKD", text).casefold().translate(PLAIN)
    return "".join(char for char in flat if char.isalnum())


def number_spellings(value: str) -> set[str]:
    """"Kundennummer" is also written "Kundennr." and the other way round."""
    return {value, re.sub(r"nummer(?![^\W\d_])", "nr", value, flags=re.IGNORECASE),
            re.sub(r"nr(?![^\W\d_])", "nummer", value, flags=re.IGNORECASE)}


def variants(value: str) -> set[str]:
    """The word as it may be spelled: ä, ae or a, "straße" or "str", "Nummer" or "Nr."."""
    return set().union(*(letter_variants(spelling) for spelling in number_spellings(value)))


def letter_variants(value: str) -> set[str]:
    parts = re.split(r"([äöü]|[aou]e)", unicodedata.normalize("NFC", value).casefold())
    if len(parts) > 13:  # more than six of them: only all one way or all the other
        spellings = {"".join(UMLAUTS.get(part, (part,) * 2)[way] for part in parts)
                     for way in (0, 1)} | {value}
    else:
        choices = [UMLAUTS.get(part, (part,)) for part in parts]
        spellings = {"".join(choice) for choice in itertools.product(*choices)}
    found = {fold(text) for text in spellings}
    for text in tuple(found):
        if "strasse" in text:
            found.add(text.replace("strasse", "str"))
        elif re.search(r"str(?=\d|$)", text):
            found.add(re.sub(r"str(?=\d|$)", "strasse", text))
    return {text for text in found if len(text) >= 2}


def usable(value: str) -> bool:
    return bool(variants(value))


def build_terms(values: Iterable[str], general: Iterable[str] = (),
                with_value: Iterable[str] = (), rows: dict[str, float] | None = None) -> list[Term]:
    kinds = ((values, False, False), (general, True, False), (with_value, True, True))
    return [Term(word, text, is_general, has_value) for words, is_general, has_value in kinds
            for word in words for text in sorted(plurals(variants(word)) if has_value
                                                 else variants(word))
            ] + [Term(label, text, True, row=True, width=width)
                 for label, width in (rows or {}).items() for text in sorted(variants(label))]


def plurals(texts: set[str]) -> set[str]:
    """"Vorgangsnummern: 1234567, 1234568" as well."""
    return texts | {text + "n" for text in texts if text.endswith(("nummer", "nr"))}


Box = tuple[float, float, float, float]


@dataclass(frozen=True)
class Glyph:
    char: str
    page: int
    bbox: Box
    # Corners along the line of text, if it does not run straight across the page.
    quad: pymupdf.Quad | None = None
    line: int = 0


def between(start: pymupdf.Point, end: pymupdf.Point, share: float) -> pymupdf.Point:
    return start + (end - start) * share


def smaller(quad: pymupdf.Quad, along: float, across: float) -> pymupdf.Quad:
    """Without these shares of its length and height on each side."""
    left_top, left_bottom = between(quad.ul, quad.ll, across), between(quad.ll, quad.ul, across)
    right_top, right_bottom = between(quad.ur, quad.lr, across), between(quad.lr, quad.ur, across)
    return pymupdf.Quad(
        between(left_top, right_top, along), between(right_top, left_top, along),
        between(left_bottom, right_bottom, along), between(right_bottom, left_bottom, along))


class Area(NamedTuple):
    quad: pymupdf.Quad
    edge: float  # width of its narrower outer letter


def areas(glyphs: list[Glyph], gone: set[int]) -> list[Area]:
    """One area per word where possible; one per letter takes very long."""
    found: list[Area] = []
    last: Glyph | None = None
    first = 0.0
    for index in sorted(gone):
        glyph = glyphs[index]
        if glyph.char.isspace():
            continue
        width = glyph.bbox[2] - glyph.bbox[0]
        together = (last and index - 1 in gone and last.line == glyph.line
                    and not last.quad and not glyph.quad and glyph.bbox[0] >= last.bbox[0]
                    and abs(last.bbox[1] - glyph.bbox[1]) < 0.5
                    and abs(last.bbox[3] - glyph.bbox[3]) < 0.5)
        if together:
            box = found[-1].quad.rect | pymupdf.Rect(glyph.bbox)
            found[-1] = Area(box.quad, min(first, width))
        else:
            first = width
            found.append(Area(glyph.quad or pymupdf.Rect(glyph.bbox).quad, width))
        last = glyph
    return found


def page_glyphs(page: pymupdf.Page, *, flags: int) -> list[Glyph]:
    raw = page.get_text("rawdict", flags=flags, clip=pymupdf.INFINITE_RECT())
    glyphs: list[Glyph] = []
    lines = (line for block in raw["blocks"] for line in block.get("lines", []))
    for number, line in enumerate(lines):
        level = abs(line["dir"][1]) < 0.01 and line["dir"][0] > 0
        chars = [(c["c"], tuple(c["bbox"]), span["size"],
                  None if level else pymupdf.recover_char_quad(line["dir"], span, c))
                 for span in line["spans"] for c in span["chars"]]
        gaps = [b[1][0] - a[1][2] for a, b in itertools.pairwise(chars)]
        usual = sorted(gaps)[len(gaps) // 2] if gaps else 0
        for index, (char, bbox, size, quad) in enumerate(chars):
            # Text set right next to a label ("Name" "Max") is a word of its
            # own. Digits stay together, they may be an amount.
            if (index and level and gaps[index - 1] > usual + size * 0.08
                    and not (char.isdigit() and chars[index - 1][0].isdigit())):
                glyphs.append(Glyph(" ", page.number, (0, 0, 0, 0)))
            glyphs.append(Glyph(char, page.number, bbox, quad, number))
        glyphs.append(Glyph("\n", page.number, (0, 0, 0, 0)))
    return glyphs


def pieces(glyphs: list[Glyph]) -> tuple[list[list[int]], list[list[int]]]:
    """(level pieces, others) as positions in the list. A wide gap in a line starts a
    new piece, it may lead to another column."""
    level: list[list[int]] = []
    others: list[list[int]] = []
    piece: list[int] = []

    def close() -> None:
        nonlocal piece
        if any(not glyphs[index].char.isspace() for index in piece):
            (others if glyphs[piece[0]].quad else level).append(piece)
        piece = []

    for index, glyph in enumerate(glyphs):
        if glyph.char == "\n":
            close()
        elif glyph.bbox != (0, 0, 0, 0):
            height = glyph.bbox[3] - glyph.bbox[1]
            # Turned text has its gaps in another direction and stays together.
            wide = (glyph.char.isspace() and not glyph.quad
                    and glyph.bbox[2] - glyph.bbox[0] > height)
            far = piece and not glyph.quad and glyph.bbox[0] - glyphs[piece[-1]].bbox[2] > height
            if piece and (wide or far):
                close()
            if not wide:
                piece.append(index)
    close()
    return level, others


def piece_boxes(glyphs: list[Glyph], level: list[list[int]]) -> dict[int, Box]:
    return {id(piece): (glyphs[piece[0]].bbox[0], glyphs[piece[0]].bbox[1],
                        glyphs[piece[-1]].bbox[2], glyphs[piece[0]].bbox[3]) for piece in level}


def piece_rows(level: list[list[int]], boxes: dict[int, Box]) -> list[list[list[int]]]:
    """The pieces side by side, from top to bottom and from left to right"""
    rows: list[list[list[int]]] = []
    for piece in sorted(level, key=lambda piece: boxes[id(piece)][1]):
        box = boxes[id(piece)]
        if rows and box[1] - boxes[id(rows[-1][0])][1] < (box[3] - box[1]) * 0.4:
            rows[-1].append(piece)
        else:
            rows.append([piece])
    for row in rows:
        row.sort(key=lambda piece: boxes[id(piece)][0])
    return rows


def readings(glyphs: list[Glyph]) -> list[list[int | None]]:
    """Orders in which the page can be read, None is a line break: as in the file, row by
    row, and column by column. The file may continue with the next column where the
    reader goes on to the next line."""
    level, others = pieces(glyphs)
    boxes = piece_boxes(glyphs, level)
    rows = piece_rows(level, boxes)
    by_row: list[int | None] = []
    for row in rows:
        for number, piece in enumerate(row):
            if number:
                box = boxes[id(piece)]
                gap = box[0] - boxes[id(row[number - 1])][2]
                if gap > (box[3] - box[1]) * 0.08:
                    by_row.append(None)
            by_row += piece
        by_row.append(None)

    columns: list[list[list[int]]] = []
    for piece in sorted(level, key=lambda piece: (boxes[id(piece)][1], boxes[id(piece)][0])):
        box = boxes[id(piece)]
        for column in columns:
            above = boxes[id(column[-1])]
            if abs(above[0] - box[0]) < 3 and 0 < box[1] - above[1] < (box[3] - box[1]) * 2.5:
                column.append(piece)
                break
        else:
            columns.append([piece])
    by_column = [index for column in columns for piece in column for index in (*piece, None)]
    rest = [index for piece in others for index in (*piece, None)]
    return [list(range(len(glyphs))), by_row + rest, by_column + rest]


def page_matches(glyphs: list[Glyph], terms: list[Term]) -> dict[tuple[str, int], set[int]]:
    """(word, first position) -> positions of the letters, in any order of reading"""
    found: dict[tuple[str, int], set[int]] = {}
    for order in readings(glyphs):
        text = "".join("\n" if index is None else glyphs[index].char for index in order)
        for term, start, end in matches(text, terms):
            place = {index for index in order[start : end + 1] if index is not None}
            found.setdefault((term.label, order[start]), set()).update(place)
    return found


def page_cells(glyphs: list[Glyph]) -> list[list[list[int | None]]]:
    """Rows of cells; a wide gap separates two cells, None is a space."""
    level, others = pieces(glyphs)
    boxes = piece_boxes(glyphs, level)
    rows: list[list[list[int | None]]] = []
    for row in piece_rows(level, boxes):
        cells: list[list[int | None]] = []
        end = 0.0
        for piece in row:
            left, top, right, bottom = boxes[id(piece)]
            if not cells or left - end > bottom - top:
                cells.append([])
            elif left - end > (bottom - top) * 0.08:
                cells[-1].append(None)
            cells[-1] += piece
            end = right
        rows.append(cells)
    return rows + [[list(piece)] for piece in others]


class Spot(NamedTuple):
    """A part of the text of a cell"""

    row: int
    column: int
    start: int
    end: int


class Grid:
    """The page as rows of cells"""

    def __init__(self, glyphs: list[Glyph]) -> None:
        self.glyphs = glyphs
        self.rows = page_cells(glyphs)
        self.texts = [["".join(" " if i is None else glyphs[i].char for i in cell) for cell in row]
                      for row in self.rows]
        self.boxes: dict[Spot, Box] = {}  # of whole cells, which are needed often

    def text(self, spot: Spot) -> str:
        return self.texts[spot.row][spot.column][spot.start : spot.end]

    def places(self, spot: Spot) -> set[int]:
        cell = self.rows[spot.row][spot.column][spot.start : spot.end]
        return {index for index in cell if index is not None}

    def cell(self, row: int, column: int) -> Spot:
        return Spot(row, column, 0, len(self.texts[row][column]))

    def cell_box(self, row: int, column: int) -> Box:
        cell = self.cell(row, column)
        if cell not in self.boxes:
            self.boxes[cell] = self.box(cell)
        return self.boxes[cell]

    def box(self, *spots: Spot) -> Box:
        inside = [self.glyphs[index].bbox for spot in spots for index in self.places(spot)]
        return (min(b[0] for b in inside), min(b[1] for b in inside),
                max(b[2] for b in inside), max(b[3] for b in inside))

    def start_of(self, row: int) -> Box:
        return self.glyphs[next(i for i in self.rows[row][0] if i is not None)].bbox

    def turned(self, row: int) -> bool:
        return self.glyphs[self.rows[row][0][0]].quad is not None

    def codes(self, row: int, column: int) -> list[Spot]:
        return [Spot(row, column, *code.span()) for code in CODE.finditer(self.texts[row][column])]


@dataclass
class Values:
    """What stands behind the words that have a value"""

    # (word, first position) -> positions of its values
    places: dict[tuple[str, int], set[int]] = field(default_factory=dict)
    numbers: set[str] = field(default_factory=set)
    # Numbers that may belong to a word as well, but stay: (word, number)
    unsure: set[tuple[str, str]] = field(default_factory=set)
    # Longer words with a number behind them, "Kundenvorgangsnummer: 1234567"
    longer: set[tuple[str, str]] = field(default_factory=set)


def is_number(text: str) -> bool:
    """Not a day, an amount or a security, which belong to another heading."""
    bare = text.strip(" .,;:()")
    return not DAY_OR_AMOUNT.fullmatch(bare) and not ISIN.search(bare)


def telling(text: str) -> bool:
    """Whether it is worth a note"""
    bare = text.strip(" .,;:()")
    return len(fold(bare)) >= 4 and is_number(bare) and not YEAR.fullmatch(bare)


def shape(text: str) -> str:
    return re.sub(r"[^\W\d_]", "A", re.sub(r"\d", "0", text.strip(" .,;:()-/")))


def values_behind(glyphs: list[Glyph], terms: list[Term]) -> Values:
    found = Values()
    labels = [term for term in terms if term.value]
    if not labels:
        return found
    grid = Grid(glyphs)

    def add(term: Term, parts: list[Spot], options: list[Option]) -> None:
        key = term.label, grid.rows[parts[0].row][parts[0].column][parts[0].start]
        for option in options:
            spots, unsure = all_values(grid, parts, option)
            if option.number and is_number(grid.text(option.spot)):
                found.numbers |= {grid.text(spot).strip(" .,;:()-/") for spot in spots}
            found.unsure |= {(term.label, code) for code in unsure}
            found.places.setdefault(key, set()).update(*map(grid.places, (*parts, *spots)))

    for row, texts in enumerate(grid.texts):
        for column, text in enumerate(texts):
            hits = [(term, start, end) for term, start, end in matches(text, labels) if term.value]
            exact = {(start, end) for _term, start, end in hits}
            for term, start, end in hits:
                label = Spot(row, column, start, end + 1)
                option = first_value(grid, [label])
                while option is None and (joined := next(
                        (b + 1 for a, b in sorted(exact)
                         if a == BEFORE_VALUE.match(text, label.end).end()), None)):
                    label = label._replace(end=joined)  # two words of the list in a row
                    option = first_value(grid, [label])
                if option:
                    add(term, [label], [option])
                else:
                    found.unsure |= {(term.label, code) for code in numbers_after(grid, label)}
            for _term, start, end in text_places(text, labels):
                while start and text[start - 1].isalnum():
                    start -= 1
                while end + 1 < len(text) and text[end + 1].isalpha():
                    end += 1
                inside = any(start <= a and b <= end for a, b in exact)
                if not inside and not any(char.isspace() for char in text[start : end + 1]):
                    option = first_value(grid, [Spot(row, column, start, end + 1)])
                    if option and option.number and telling(grid.text(option.spot)):
                        found.longer.add((text[start : end + 1], grid.text(option.spot)))
    for term, parts in split_labels(grid, labels):
        if options := values_of_parts(grid, parts):
            add(term, parts, options)
    return found


def rows_of(glyphs: list[Glyph], terms: list[Term], page_width: float) -> Values:
    """The rows of tables that start with one of the words, whatever stands in them"""
    found = Values()
    labels = [replace(term, row=False, value=True) for term in terms if term.row]
    if not labels:
        return found
    grid = Grid(glyphs)
    starts = [(term, [Spot(row, column, start, end + 1)])
              for row, texts in enumerate(grid.texts) for column, text in enumerate(texts)
              for term, start, end in matches(text, labels) if term.value]
    for term, parts in (*starts, *split_labels(grid, labels)):
        text, end = grid.texts[parts[-1].row][parts[-1].column], parts[-1].end
        gap = BEFORE_VALUE.match(text, end)
        rest = text[gap.end() :]
        # "Kunde werden Sie ..." is a sentence and not the start of a row.
        sentence = not gap["colon"] and re.match(r"[a-zäöüß]", rest) and not CODE.match(rest)
        if sentence or fold(grid.texts[parts[0].row][parts[0].column][: parts[0].start]):
            continue
        cells = row_cells(grid, parts, term.width * page_width)
        behind = [parts[-1]._replace(start=end, end=len(text)), *cells]
        found.numbers |= {code[0].strip(" .,;:()-/") for spot in behind
                          for code in CODE.finditer(grid.text(spot))}
        key = term.label, grid.rows[parts[0].row][parts[0].column][parts[0].start]
        whole = [grid.cell(part.row, part.column) for part in parts]
        found.places.setdefault(key, set()).update(*map(grid.places, (*whole, *cells)))
    return found


def row_cells(grid: Grid, parts: list[Spot], width: float) -> list[Spot]:
    """Everything to the right of the first column, also if it has several lines"""
    if grid.turned(parts[0].row):
        return []
    left, top, right, bottom = grid.box(*parts)
    own = {part[:2] for part in parts}
    limit = left + width if width else float("inf")
    found: list[Spot] = []
    boxes: list[Box] = []
    for row in range(len(grid.rows)):
        if grid.turned(row):
            break  # these come last
        for column in range(len(grid.rows[row])):
            box = grid.cell_box(row, column)
            shared = min(bottom, box[3]) - max(top, box[1])
            if ((row, column) not in own and right - 1 <= box[0] < limit
                    and shared > min(bottom - top, box[3] - box[1]) * 0.3):
                found.append(grid.cell(row, column))
                boxes.append(box)
    if not found:
        return []
    lowest, height = max(box[3] for box in boxes), boxes[0][3] - boxes[0][1]
    for row in range(max(spot.row for spot in (*found, *parts)) + 1, len(grid.rows)):
        if grid.turned(row) or grid.start_of(row)[1] - lowest > height * 0.5:
            break
        line = [(grid.cell(row, column), grid.cell_box(row, column))
                for column in range(len(grid.rows[row]))]
        if any(box[0] < right and box[2] > left for _cell, box in line):
            break  # the next row of the table
        more = [(cell, box) for cell, box in line if right - 1 <= box[0] < limit
                and any(box[0] < other[2] and box[2] > other[0] for other in boxes)]
        if not more:
            break
        found += [cell for cell, _box in more]
        lowest = max(box[3] for _cell, box in more)
    return found


def rows_at(page: pymupdf.Page, area: pymupdf.Rect) -> list[tuple[str, float]]:
    """(text of the first column, share of the page width up to which it was marked) for
    the rows in this part of the page"""
    page.remove_rotation()
    grid = Grid(page_glyphs(page, flags=TEXT_FLAGS | pymupdf.TEXT_IGNORE_ACTUALTEXT))
    found: list[tuple[str, float]] = []
    last: Spot | None = None
    for row in range(len(grid.rows)):
        if grid.turned(row):
            break
        boxes = [grid.cell_box(row, column) for column in range(len(grid.rows[row]))]
        marked = [column for column, box in enumerate(boxes)
                  if min(box[2], area.x1) - max(box[0], area.x0) > 0
                  and min(box[3], area.y1) - max(box[1], area.y0) > (box[3] - box[1]) * 0.4]
        if not marked:
            continue
        # If only values are marked, the row starts with the next text on their left.
        front = next((column for column in (*marked, *range(marked[0] - 1, -1, -1))
                      if row_start(grid.texts[row][column])), None)
        if front is None:
            continue
        label, cell = row_start(grid.texts[row][front]), grid.cell(row, front)
        beside = last and grid.cell_box(last.row, last.column)
        # The value may stand between the two lines of a text on its left.
        if beside and not (beside[2] < boxes[front][0] and beside[3] - boxes[front][1]
                           > (beside[3] - beside[1]) * 0.3):
            beside = None
        width = 0.0
        if marked[-1] + 1 < len(boxes) and (beside or marked[-1] > front):
            width = round((boxes[marked[-1]][2] - (beside or boxes[front])[0]) / page.rect.width, 3)
        if beside:
            found[-1] = found[-1][0], width
            continue
        if last and len(boxes) == 1 and cell_below(grid, last) == cell:
            found[-1] = f"{found[-1][0]} {label}", found[-1][1]  # the second line of the text
        else:
            found.append((label, width))
        last = cell
    return found


def row_start(text: str) -> str:
    """The text of a first column without a value behind it, or nothing"""
    label = re.match(r"\s*(.*?)\s*(?:[:=]|(?<!\S)\S*\d|$)", text)[1]
    return label if len(re.findall(r"[^\W\d_]", label)) >= 2 else ""


def split_labels(grid: Grid, labels: list[Term]) -> Iterator[tuple[Term, list[Spot]]]:
    """Words such as "Internal number" whose parts stand in different cells or lines"""
    chains = [[grid.cell(row, column) for column in range(len(texts))]
              for row, texts in enumerate(grid.texts)]
    for row, texts in enumerate(grid.texts):
        for column in range(len(texts)) if not grid.turned(row) else ():
            chain = [grid.cell(row, column)]
            while len(chain) < 4 and (below := cell_below(grid, chain[-1])):
                chain.append(below)
            chains.append(chain)
    for chain in chains:
        if len(chain) < 2:
            continue
        starts = list(itertools.accumulate((cell.end + 1 for cell in chain), initial=0))
        text = "\n".join(map(grid.text, chain))
        for term, start, end in matches(text, labels):
            parts = [cell._replace(start=max(0, start - at), end=min(cell.end, end + 1 - at))
                     for at, cell in zip(starts, chain) if start < at + cell.end and end >= at]
            # The chain of the next line finds those that start further down.
            if term.value and len(parts) > 1 and (
                    parts[0].row == parts[1].row or parts[0][:2] == chain[0][:2]):
                yield term, parts


def cell_below(grid: Grid, cell: Spot) -> Spot | None:
    """The next line of the same cell of a table"""
    left, top, right, bottom = grid.cell_box(cell.row, cell.column)
    for row in range(cell.row + 1, len(grid.rows)):
        if grid.turned(row) or grid.start_of(row)[1] - top > (bottom - top) * 1.8:
            break
        for column in range(len(grid.rows[row])):
            other = grid.cell_box(row, column)
            shared = min(right, other[2]) - max(left, other[0])
            if shared > min(right - left, other[2] - other[0]) * 0.5:
                return grid.cell(row, column)
    return None


class Option(NamedTuple):
    """What may be the value of a word"""

    spot: Spot
    number: bool
    below: bool  # the word is a heading above it
    colon: bool


def values_of_parts(grid: Grid, parts: list[Spot]) -> list[Option]:
    """The first value of each line, because the value may stand beside any of them"""
    last = first_value(grid, parts)
    if last and not last.below and last.spot.column == parts[-1].column:
        return [last]
    right = grid.box(*parts)[2]
    found = []
    for row in range(parts[0].row, parts[-1].row):
        beside = next((column for column in range(len(grid.rows[row]))
                       if grid.cell_box(row, column)[0] >= right), None)
        if beside is not None and (option := value_at(
                grid, row, beside, 0, bool(last and last.colon and not last.below))):
            found.append(option)
    if last and not (last.below and found):
        found.append(last)
    return found


def value_at(grid: Grid, row: int, column: int, at: int, colon: bool) -> Option | None:
    text = grid.texts[row][column]
    gap = BEFORE_VALUE.match(text, at)
    colon = colon or bool(gap["colon"])
    # Cut off, because the value may follow the colon without a space.
    if code := CODE.match(text[gap.end() :]):
        return Option(Spot(row, column, gap.end(), gap.end() + code.end()), True, False, colon)
    if colon and (free := FREE.match(text, gap.end())):
        return Option(Spot(row, column, *free.span()), False, False, colon)
    return None


def first_value(grid: Grid, parts: list[Spot]) -> Option | None:
    """parts: where the word stands, more than one if it is spread over cells or lines"""
    row, column, _start, end = parts[-1]
    text = grid.texts[row][column]
    gap = BEFORE_VALUE.match(text, end)
    colon, rest = bool(gap["colon"]), text[gap.end() :]
    beside = None
    if rest.strip():
        beside = value_at(grid, row, column, end, False)
    elif column + 1 < len(grid.texts[row]):
        colon = colon or bool(BEFORE_VALUE.match(grid.texts[row][column + 1])["colon"])
        beside = value_at(grid, row, column + 1, 0, colon)
    options = [beside] if beside else []
    heading = not re.search(r"(?<!\S)[a-zäöüß]", rest)
    if not (beside and (colon or rest.strip())) and heading and not grid.turned(row):
        left, _top, right, _bottom = grid.box(*parts)
        _left, top, _right, bottom = grid.box(parts[-1])
        for below in range(row + 1, len(grid.rows)):
            if grid.turned(below) or grid.start_of(below)[1] - top > (bottom - top) * 2.5:
                break
            before = len(options)
            for other, words in enumerate(grid.texts[below]):
                spots = [Option(spot, True, True, colon) for spot in grid.codes(below, other)]
                if colon and not spots and ":" not in words:
                    spots = [Option(grid.cell(below, other), False, True, colon)]
                for option in spots:
                    area = grid.box(option.spot)
                    if area[0] < right and area[2] > left:
                        options.append(option)
            if len(options) > before:
                break
    # A date or an amount rather belongs to another heading.
    return min(options, default=None,
               key=lambda option: DAY_OR_AMOUNT.fullmatch(grid.text(option.spot)) is not None)


def numbers_after(grid: Grid, label: Spot) -> set[str]:
    """Numbers in the rest of the line of a word without a value"""
    texts = grid.texts[label.row][label.column : label.column + 2]
    rest = [texts[0][label.end :], *texts[1:]]
    return {code for text in rest for code in CODE.findall(text) if telling(code)}


def all_values(grid: Grid, parts: list[Spot], option: Option) -> tuple[list[Spot], set[str]]:
    """(the first value and those that follow it in a list, a row or a column, numbers
    that may belong to them)"""
    first, below = option.spot, option.below
    beside = [] if below else rest_of_row(grid, parts, option)
    if not (option.number and is_number(grid.text(first))):
        return [first, *beside], set()
    spots, unfinished, unsure = listed(grid, first)
    if below and len(grid.rows[parts[-1].row]) == 1:  # no other heading for these numbers
        for spot in rest_of_row(grid, parts, option):
            if shape(grid.text(spot)) == shape(grid.text(first)):
                beside.append(spot)
            elif telling(grid.text(spot)):
                unsure.add(grid.text(spot))
    spots += beside
    if grid.turned(first.row):
        return spots, unsure
    kinds = {shape(grid.text(spot)) for spot in (first, *beside)}
    columns = [grid.box(spot) for spot in (first, *beside)]

    def in_column(area: Box) -> bool:
        return any(area[0] < right and area[2] > left for left, _t, right, _b in columns)

    bottom, border = columns[0][3], grid.box(*parts)[2]
    height = bottom - columns[0][1]
    direct = True  # nothing else in these columns since the last value
    for row in range(first.row + 1, len(grid.rows)):
        if grid.turned(row):
            break
        line = grid.start_of(row)
        near = line[1] - bottom < height * 2.5
        # Beside a word, only lines without a word of their own go on with its values.
        if not (unfinished and near) and not below and line[0] < border:
            break
        taken = other = goes_on_again = False
        lowest = bottom
        for column, words in enumerate(grid.texts[row]):
            other |= in_column(grid.cell_box(row, column))
            for spot in grid.codes(row, column):
                code, area = grid.text(spot), grid.box(spot)
                goes_on = unfinished and near and column == 0 and spot.start == 0
                if not is_number(code) or not (goes_on or in_column(area)):
                    continue
                same = shape(code) in kinds
                whole = len(code) == len(words.strip())
                if goes_on or near and (same or whole and direct):
                    more, open_end, doubts = listed(grid, spot)
                    spots += more
                    unsure |= doubts
                    goes_on_again |= open_end
                    taken, lowest = True, max(lowest, area[3])
                    break
                if telling(code) and (same and any(len(kind) >= 5 for kind in kinds)
                                      or near and direct):
                    unsure.add(code)
            if taken and len(columns) == 1:
                break
        bottom = lowest
        direct = taken or direct and not other
        unfinished = goes_on_again
    return spots, unsure


def rest_of_row(grid: Grid, parts: list[Spot], option: Option) -> list[Spot]:
    """The values in the cells to the right: a word may have one in every column."""
    first, texts = option.spot, grid.texts[option.spot.row]
    value, spots = grid.text(first), []
    if not option.number:
        # Names in columns, "Advisor: | A | B", but not what stands right of a whole line
        if first.end < len(texts[first.column].rstrip()) or first[:2] == parts[-1][:2]:
            return []
        for column in range(first.column + 1, len(texts)):
            if ":" in texts[column]:
                break
            if not DAY_OR_AMOUNT.search(texts[column]) and not ISIN.search(texts[column]):
                spots.append(grid.cell(first.row, column))
        return spots
    plain = is_number(value)
    for column in range(first.column + 1, len(texts)):
        words = texts[column]
        if re.match(r"\s*[:=]", words):
            break  # the value of another word
        start = currency.end() if (currency := CURRENCY.match(words)) else 0
        codes = [Spot(first.row, column, start + code.start(), start + code.end())
                 for code in CODE.finditer(words[start:])]
        others = re.sub(UNIT, "", CODE.sub("", words[start:]))
        if codes and not fold(others) and (not PREFIX.match(words[start:]) or PREFIX.match(value)):
            for spot in codes:
                code = grid.text(spot)
                amount = start or re.match(UNIT, words[spot.end :])
                if is_number(code) and not (plain and amount) or not plain and (
                        ISIN.search(value) is not None) == (ISIN.search(code) is not None):
                    spots.append(spot)
        elif fold(words) and (":" in words or not option.colon):
            break  # another word
    return spots


def listed(grid: Grid, first: Spot) -> tuple[list[Spot], bool, set[str]]:
    """(the value and those behind it as in "4711, 4712 und 4713", whether the list goes
    on in the next line, similar numbers that follow later)"""
    words, spots = grid.texts[first.row][first.column], [first]
    kind = shape(grid.text(first))
    prefix = re.match(r"[A-Z]{1,5} ", grid.text(first))
    while joint := JOINT.match(words, spots[-1].end):
        code = CODE.match(words[joint.end() :])
        if not code or not is_number(code[0]) or re.match(UNIT, words[joint.end() + code.end() :]):
            break
        if re.match(r"[A-Z]{1,5} ", code[0]) and not prefix:
            break  # "WKN 123456"
        if len(fold(code[0])) < 4 and shape(code[0]) != kind:
            break
        spots.append(first._replace(start=joint.end(), end=joint.end() + code.end()))
    rest = words[spots[-1].end :]
    joint = JOINT.match(rest)
    unfinished = bool(joint and joint.end() == len(rest)
                      or not rest.strip() and grid.text(spots[-1]).endswith(("-", "/")))
    unsure = set()
    for code in CODE.finditer(rest):
        if re.search(r"[^\W\d_]", rest[: code.start()]):
            break  # belongs to that word
        if telling(code[0]) and shape(code[0]) == kind:
            unsure.add(code[0])
    return spots, unfinished, unsure


@dataclass
class Findings:
    """What the words with a value lead to in the whole document"""

    numbers: list[Term] = field(default_factory=list)  # removed everywhere
    missing: list[str] = field(default_factory=list)  # words without any value
    unsure: list[str] = field(default_factory=list)  # words with more numbers near them
    longer: set[str] = field(default_factory=set)


def values_in(doc: pymupdf.Document, terms: list[Term]) -> Findings:
    labels = [term for term in terms if term.value]
    if not labels and not any(term.row for term in terms):
        return Findings()
    names = {term.label for term in labels}
    values: set[str] = set()
    present: set[str] = set()
    complete: set[str] = set()
    unsure: dict[tuple[str, int], set[str]] = {}
    longer: set[tuple[str, str]] = set()
    for page in doc:
        page.remove_rotation()
        glyphs = page_glyphs(page, flags=TEXT_FLAGS | pymupdf.TEXT_IGNORE_ACTUALTEXT)
        present |= {label for label, _at in page_matches(glyphs, labels)} & names
        found = values_behind(glyphs, terms)
        complete |= {label for label, _at in found.places}
        values |= found.numbers | rows_of(glyphs, terms, page.rect.width).numbers
        longer |= found.longer
        for label, code in found.unsure:
            unsure.setdefault((label, page.number + 1), set()).add(code)
    # Also the parts of a value, because the text behind it may have been taken for one.
    # Shorter ones may mean something else in other places.
    parts = {part for value in values for part in (value, *re.split(r"[\s,;/]+", value))
             if len(fold(part)) >= 5 and re.search(r"\d", part) and is_number(part)}
    known = {fold(part) for part in parts}

    def stays(code: str) -> bool:
        return fold(code) not in known

    return Findings(
        [Term(part, fold(part)) for part in sorted(parts)], sorted(present - complete),
        [f"{label} (page {page})" for (label, page), codes in sorted(unsure.items())
         if label in complete and any(map(stays, codes))],
        {word for word, code in longer if stays(code)})


def text_places(text: str, terms: list[Term]) -> Iterator[tuple[Term, int, int]]:
    """(term, start, end) for every place, also inside longer words; end is inclusive."""
    folded: list[str] = []
    origin: list[int] = []
    for index, char in enumerate(text):
        for piece in fold_char(char):
            folded.append(piece)
            origin.append(index)
    flat = "".join(folded)
    for term in terms:
        at = flat.find(term.folded)
        while at >= 0:
            yield term, origin[at], origin[at + len(term.folded) - 1]
            at = flat.find(term.folded, at + 1)


def matches(text: str, terms: list[Term]) -> Iterator[tuple[Term, int, int]]:
    """The places that have to be removed. Rows need the page, see "rows_of"."""
    for term, start, end in text_places(text, [term for term in terms if not term.row]):
        if term.general:
            # The value may follow without a space: "Vorgangsnummer1234567"
            until = re.match(r"\d*", text[end + 1 :]).end() if term.value else 0
            wanted = (whole_word(text[: end + 1] + text[end + 1 + until :] if until else text,
                                 start, end, term.label) and same_case(text, start, end, term))
        else:
            wanted = (not between_amounts(text, start, end, term) if len(term.folded) >= LONG
                      else whole_word(text, start, end, term.label))
        if wanted:
            yield term, start, end
    for start, end in ibans(text):
        yield Term("IBAN (found automatically)", ""), start, end


def same_spelling(inside: str, label: str) -> bool:
    spelled = re.sub(r"^\W+|\W+$", "", label)
    return " ".join(inside.split()).casefold() == " ".join(spelled.split()).casefold()


def between_amounts(text: str, start: int, end: int, term: Term) -> bool:
    """A long number that is only part of an amount or of two, "12,34 56,78"."""
    inside = text[start : end + 1]
    if not term.folded.isdigit() or same_spelling(inside, term.label):
        return False
    before = re.search(r"[\d.,]*$", text[max(0, start - 20) : start])[0]
    after = re.match(r"[\d.,]*", text[end + 1 : end + 20])[0]
    amount = re.fullmatch(r"\d{1,3}(?:\.\d{3})+,\d+", before + inside + after)
    return amount is not None or re.search(r"\d,\d", inside) is not None


def ibans(text: str) -> set[tuple[int, int]]:
    found = {(hit.start(), hit.end() - 1) for hit in IBAN.finditer(text)}
    at = 0
    while hit := LOOSE_IBAN.search(text, at):
        digits = re.sub(r"\D", "", hit.group())
        if int(digits[2:] + "1314" + digits[:2]) % 97 == 1:
            found.add((hit.start(), hit.end() - 1))
        at = hit.start() + 1
    return found


def same_case(text: str, start: int, end: int, term: Term) -> bool:
    """"Dr." must not remove the "DR" in the name of a security."""
    def letters(value: str) -> str:
        return "".join(char for char in value if char.isalnum())

    if len(term.folded) > 3:
        return True
    found = letters(text[start : end + 1])
    return found == letters(term.label) or found in ("Nr", "NR") and term.folded != fold(term.label)


def whole_word(text: str, start: int, end: int, label: str = "") -> bool:
    inside = text[start : end + 1]
    if any(char.isspace() or char in ".," for char in inside) and inside[0].isdigit():
        # "12 345" may be an amount, unless the word was entered just like that.
        if not same_spelling(inside, label):
            return False
    before, after = text[max(0, start - 2) : start], text[end + 1 : end + 3]
    if before[-1:].isalnum() or after[:1].isalnum():
        return False
    in_number_before = re.fullmatch(r"\d[.,]", before) and inside[0].isdigit()
    in_number_after = re.fullmatch(r"[.,]\d", after) and inside[-1].isdigit()
    return not (in_number_before or in_number_after)


def longer_words(text: str, terms: list[Term]) -> set[str]:
    """Longer words that still contain a short own word, such as "MaxMeier"."""
    found = set()
    for term, start, end in text_places(text, [t for t in terms if not t.general]):
        inside = text[start : end + 1]
        if term.folded.isdigit() and (len(term.folded) < 5 or not inside.isdigit()):
            continue  # part of too many other numbers
        if any(char.isspace() for char in inside):
            continue
        while start and text[start - 1].isalnum():
            start -= 1
        while end + 1 < len(text) and text[end + 1].isalnum():
            end += 1
        if text[start : end + 1] != inside:
            found.add(text[start : end + 1])
    return found


def strip_hidden_places(doc: pymupdf.Document) -> None:
    """Everything outside the visible text that may repeat a name."""
    catalog = doc.pdf_catalog()
    # Layers that are switched off would escape the search.
    for key in ("OCProperties", "StructTreeRoot", "MarkInfo", "AcroForm/XFA", "PieceInfo"):
        doc.xref_set_key(catalog, key, "null")
    doc.bake()  # comments and form fields become ordinary page content
    if doc.get_toc():
        doc.set_toc([])
    doc.scrub(hidden_text=False, redactions=False)
    doc.set_metadata({})
    for xref in range(1, doc.xref_length()):
        if doc.xref_get_key(xref, "PieceInfo")[0] != "null":
            doc.xref_set_key(xref, "PieceInfo", "null")
        if doc.xref_is_stream(xref) and not doc.xref_is_image(xref):
            stream = doc.xref_stream(xref)
            if stream and (b"/ActualText" in stream or b"/Alt" in stream):
                doc.update_stream(xref, ACTUAL_TEXT.sub(b"", stream))
    strip_keys(doc)


def strip_keys(doc: pymupdf.Document) -> None:
    pages = {doc.page_xref(number) for number in range(len(doc))}
    for xref in range(1, doc.xref_length()):
        kind = doc.xref_get_key(xref, "Type")[1]
        if xref == doc.pdf_catalog():
            unwanted = set(doc.xref_get_keys(xref)) - CATALOG_KEYS
        elif xref in pages or kind == "/Pages":
            unwanted = set(doc.xref_get_keys(xref)) - PAGE_KEYS
        elif kind != "null" or doc.xref_get_key(xref, "Subtype")[0] != "null":
            unwanted = {"AF", "Metadata", "CharSet", "Lang"} & set(doc.xref_get_keys(xref))
            if kind == "/OCG":  # a layer; its name is free text
                doc.xref_set_key(xref, "Name", "()")
        else:
            continue  # may be a list of fonts or pictures, where any key is a name
        for key in unwanted:
            doc.xref_set_key(xref, key, "null")


def unmapped_codes(doc: pymupdf.Document, font: int) -> list[int] | None:
    """Codes of a font for which the file does not say which letter they show.

    The letters are then readable on the page, but PyMuPDF returns other ones.
    """
    mapped = mapped_codes(doc, font)
    composite = doc.xref_get_key(font, "Subtype")[1] == "/Type0"
    if composite and mapped is not None:
        return []  # PyMuPDF itself marks the letters that are missing in the list
    if composite:
        inner = re.search(r"(\d+) 0 R", doc.xref_get_key(font, "DescendantFonts")[1])
        ordering = doc.xref_get_key(int(inner[1]), "CIDSystemInfo/Ordering")[1] if inner else ""
        return [] if re.search("Japan|Korea|GB1|CNS|KR", ordering) else None  # None: all
    embedded = any(
        doc.xref_get_key(font, f"FontDescriptor/{key}")[0] != "null"
        for key in ("FontFile", "FontFile2", "FontFile3"))
    if embedded and doc.xref_get_key(font, "Encoding")[0] == "null":
        # Only the font itself knows, in its own table.
        return [code for code in range(256) if code not in (mapped or ())]
    codes, code = [], 0
    names = doc.xref_get_key(font, "Encoding/Differences")[1]
    for number, name in re.findall(r"(?<![^\s\[])(\d+)|/([^\s/\[\]]+)", names):
        if number:
            code = int(number)
            continue
        # PyMuPDF does not know the names of single letters here, but reads them well.
        unknown = len(name) > 1 and pymupdf.glyph_name_to_unicode(name) in (0, 0xFFFD)
        if name != ".notdef" and unknown:
            codes.append(code)
        code += 1
    return [code for code in codes if code not in (mapped or ())]


def mapped_codes(doc: pymupdf.Document, font: int) -> set[int] | None:
    """Codes for which the list in the font names a letter, None without such a list"""
    kind, where = doc.xref_get_key(font, "ToUnicode")
    if kind != "xref" or not doc.xref_is_stream(int(where.split()[0])):
        return None
    stream, codes = doc.xref_stream(int(where.split()[0])) or b"", set()
    for part in re.findall(rb"beginbfchar(.*?)endbfchar", stream, re.DOTALL):
        for code, letter in re.findall(rb"<([\dA-Fa-f\s]+)>\s*<([\dA-Fa-f\s]*)>", part):
            if names_a_letter(letter):
                codes.add(hex_number(code))
    for part in re.findall(rb"beginbfrange(.*?)endbfrange", stream, re.DOTALL):
        for first, last, letter, several in re.findall(
                rb"<([\dA-Fa-f\s]+)>\s*<([\dA-Fa-f\s]+)>\s*(?:<([\dA-Fa-f\s]*)>|\[(.*?)\])",
                part, re.DOTALL):
            letters = re.findall(rb"<([\dA-Fa-f\s]*)>", several)
            for number, code in enumerate(range(hex_number(first), min(hex_number(last), 255) + 1)):
                if names_a_letter(letter or b"".join(letters[number : number + 1])):
                    codes.add(code)
    return codes


def hex_number(digits: bytes) -> int:
    return int(re.sub(rb"\s", b"", digits) or b"0", 16)


def names_a_letter(digits: bytes) -> bool:
    return hex_number(digits) not in (0, 0xFFFD)


def unreadable_text(doc: pymupdf.Document) -> tuple[list[str], list[str]]:
    """(pages with unreadable words, pages with single unreadable characters)"""
    words, characters = [], []
    # In a copy, such codes are mapped to characters that cannot be mistaken.
    with pymupdf.open(stream=doc.tobytes(), filetype="pdf") as copy:
        for font in range(1, copy.xref_length()):
            if copy.xref_get_key(font, "Type")[1] != "/Font":
                continue
            codes = unmapped_codes(copy, font)
            if codes == []:
                continue
            old = copy.xref_get_key(font, "ToUnicode")
            known = mapped_codes(copy, font)
            stream = copy.xref_stream(int(old[1].split()[0])) if known else b""
            xref = copy.get_new_xref()
            copy.update_object(xref, "<<>>")
            copy.update_stream(xref, unreadable_map(codes, stream), new=True)
            copy.xref_set_key(font, "ToUnicode", f"{xref} 0 R")
        # Opened again, because fonts may already have been loaded.
        with pymupdf.open(stream=copy.tobytes(), filetype="pdf") as marked:
            for page in marked:
                glyphs = page_glyphs(page, flags=TEXT_FLAGS | pymupdf.TEXT_IGNORE_ACTUALTEXT)
                marks = "".join(
                    "#" if g.char == "\ufffd" or unicodedata.category(g.char) in ("Cc", "Cn", "Co")
                    and not g.char.isspace() else " " for g in glyphs)
                if "###" in marks:
                    words.append(str(page.number + 1))
                elif "#" in marks:
                    characters.append(str(page.number + 1))
    return words, characters


def unreadable_map(codes: list[int] | None, known: bytes = b"") -> bytes:
    """known: the list of the font, which is only completed"""
    if codes is None:
        space = "<0000> <FFFF>"
        ranges = [f"<{high:02X}00> <{high:02X}FF> <F000>" for high in range(256)]
    else:
        space = "<00> <FF>"
        ranges = [f"<{code:02X}> <{code:02X}> <F000>" for code in codes if code < 256]
    blocks = "".join(f"{len(part)} beginbfrange\n" + "\n".join(part) + "\nendbfrange\n"
                     for part in itertools.batched(ranges, 100))
    if b"endcmap" in known:
        start, _end, rest = known.rpartition(b"endcmap")
        return start + b"\n" + blocks.encode() + b"endcmap" + rest
    return ("/CIDInit /ProcSet findresource begin\n12 dict begin\nbegincmap\n"
            "/CMapName /Unreadable def\n/CMapType 2 def\n"
            f"1 begincodespacerange\n{space}\nendcodespacerange\n{blocks}"
            "endcmap\nend\nend\n").encode()


def disturbed(before: list[Glyph], after: list[Glyph]) -> bool:
    """Whether a character that should stay has moved or is gone."""
    places = {
        (glyph.char, int(glyph.bbox[0]) + dx, int(glyph.bbox[1]) + dy)
        for glyph in after for dx in (-1, 0, 1) for dy in (-1, 0, 1)
    }
    return any((g.char, int(g.bbox[0]), int(g.bbox[1])) not in places
               for g in before if not g.char.isspace())


def redact(
    doc: pymupdf.Document, terms: list[Term]
) -> tuple[dict[str, int], list[str], set[str]]:
    """(places removed per word, pages on which other text was disturbed, longer
    words that still contain a short one)"""
    hits: dict[str, int] = {}
    disturbed_pages: list[str] = []
    longer: set[str] = set()
    for page in doc:
        page.remove_rotation()
        bars: list[pymupdf.Quad] = []
        # Again after each removal: "Max" in "MaxMustermann" is only a whole
        # word when "Mustermann" is gone.
        for _round in range(5):
            glyphs = page_glyphs(page, flags=TEXT_FLAGS | pymupdf.TEXT_IGNORE_ACTUALTEXT)
            places = page_matches(glyphs, terms)
            for found in (values_behind(glyphs, terms), rows_of(glyphs, terms, page.rect.width)):
                for key, value in found.places.items():
                    places.setdefault(key, set()).update(value)
            gone = set().union(*places.values())
            hidden = areas(glyphs, gone)
            if not hidden:
                break
            for label, _start in places:
                hits[label] = hits.get(label, 0) + 1
            remove(page, hidden)
            bars += [area.quad for area in hidden]
            kept = [glyph for i, glyph in enumerate(glyphs) if i not in gone]
            after = page_glyphs(page, flags=TEXT_FLAGS | pymupdf.TEXT_IGNORE_ACTUALTEXT)
            number = str(page.number + 1)
            if disturbed(kept, after) and number not in disturbed_pages:
                disturbed_pages.append(number)
            if still_there([glyphs[i] for i in gone], after):
                raise NotSafe(f"Page {number}: a letter could not be removed.")
        longer |= longer_words("".join(glyph.char for glyph in glyphs), terms)
        if bars:
            shape = page.new_shape()
            for quad in bars:
                shape.draw_quad(smaller(quad, 0, 0.15))
            shape.finish(color=None, fill=(0, 0, 0), even_odd=False)
            shape.commit()
    return hits, disturbed_pages, longer


def still_there(gone: list[Glyph], after: list[Glyph]) -> bool:
    """Whether a letter is still in its place; a single one is not found as a word."""
    places: dict[str, list[Box]] = {}
    for glyph in after:
        places.setdefault(glyph.char, []).append(glyph.bbox)
    return any(max(abs(a - b) for a, b in zip(glyph.bbox, box)) < 0.05
               for glyph in gone if not glyph.char.isspace()
               for box in places.get(glyph.char, []))


def remove(page: pymupdf.Page, hidden: list[Area]) -> None:
    for quad, edge in hidden:
        # A narrow band through the middle: full boxes reach into the
        # neighbouring lines and would delete text there as well.
        level = quad.is_rectangular and abs(quad.ul.y - quad.ur.y) < 0.01
        inset = min(1, edge * 0.2) / max(quad.width, 0.01) if level else 0.45
        page.add_redact_annot(smaller(quad, inset, 0.45), fill=False, cross_out=False)
    page.apply_redactions(
        images=pymupdf.PDF_REDACT_IMAGE_PIXELS,
        graphics=pymupdf.PDF_REDACT_LINE_ART_NONE,
        text=pymupdf.PDF_REDACT_TEXT_REMOVE,
    )
    # The narrow bands leave the upper and lower edge of letters in
    # pictures (scans with a text layer), so pictures get full boxes.
    if page.get_image_info():  # unlike "get_images" also those within the page content
        for quad, _edge in hidden:
            page.add_redact_annot(quad, fill=False, cross_out=False)
        page.apply_redactions(
            images=pymupdf.PDF_REDACT_IMAGE_PIXELS,
            graphics=pymupdf.PDF_REDACT_LINE_ART_NONE,
            text=pymupdf.PDF_REDACT_TEXT_NONE,
        )


def leftovers(data: bytes, terms: list[Term]) -> list[str]:
    """Labels still found in the finished file: page text and raw content."""
    found: set[str] = set()
    # General words may stay inside longer words, so the raw content says nothing.
    own = [term for term in terms if not term.general]
    long_terms = [term for term in own if len(term.folded) >= LONG]
    numbers = [term for term in long_terms if term.folded.isdigit()]
    long_words = [term for term in long_terms if not term.folded.isdigit()]
    with pymupdf.open(stream=data, filetype="pdf") as doc:
        for page in doc:
            for flags in (TEXT_FLAGS, TEXT_FLAGS | pymupdf.TEXT_IGNORE_ACTUALTEXT):
                glyphs = page_glyphs(page, flags=flags)
                found |= {label for label, _at in (
                    *page_matches(glyphs, terms), *rows_of(glyphs, terms, page.rect.width).places)}
        pages = {xref for page in doc for xref in page.get_contents()}
        fonts = font_streams(doc)
        for xref in range(1, doc.xref_length()):
            is_file = doc.xref_get_key(xref, "Type")[1] == "/EmbeddedFile"
            if is_file or doc.xref_get_key(xref, "EF")[0] in ("dict", "xref"):
                found.add("an attached file")
            source = doc.xref_object(xref).encode("utf-8", "replace")
            for text in pdf_strings(source):
                found |= {term.label for term, _start, _end in matches(text, own)}
            # Sizes and positions are numbers too, so only names and shown text
            # are searched for numbers.
            names = "\n".join(re.findall(r"/[^\s/<>\[\]()]+", source.decode("utf-8", "replace")))
            found |= {term.label for term, _start, _end in matches(names, numbers)}
            found |= in_raw(source, long_words)
            if doc.xref_is_stream(xref) and not doc.xref_is_image(xref):
                stream = doc.xref_stream(xref) or b""
                if xref in pages or doc.xref_get_key(xref, "Subtype")[1] == "/Form":
                    found |= in_raw(stream, long_words)
                    shown = shown_text(stream)
                    found |= {term.label for term, _start, _end in matches(shown, numbers)}
                else:  # fonts are full of numbers that mean nothing
                    found |= in_raw(stream, long_words if xref in fonts else long_terms)
            names = "\n".join(resource_names(doc, xref))
            found |= {term.label for term, _start, _end in matches(names, own)}
    return sorted(found)


def font_streams(doc: pymupdf.Document) -> set[int]:
    found = set()
    for xref in range(1, doc.xref_length()):
        for key in ("FontFile", "FontFile2", "FontFile3", "ToUnicode", "CIDToGIDMap"):
            kind, where = doc.xref_get_key(xref, key)
            if kind == "xref":
                found.add(int(where.split()[0]))
    return found


def resource_names(doc: pymupdf.Document, xref: int) -> list[str]:
    """Names the producer gave to fonts, pictures and the like."""
    names = []
    for group in ("XObject", "Font", "ExtGState", "Pattern", "Shading", "ColorSpace", "Properties"):
        kind, value = doc.xref_get_key(xref, f"Resources/{group}")
        if kind == "xref":
            value = doc.xref_object(int(value.split()[0]))
        names += re.findall(r"/([^\s/<>\[\]()]+)\s+(?:\d+ 0 R|\[|<<)", value)
    return names


def in_raw(part: bytes, terms: list[Term]) -> set[str]:
    found = set()
    for raw in (part, *(bytes.fromhex(h.decode()) for h in hex_strings(part))):
        bare = raw.replace(b"\x00", b"")
        for flat in {fold(bare.decode("latin-1")), fold(bare.decode("utf-8", "ignore"))}:
            found |= {term.label for term in terms if term.folded in flat}
    return found


def shown_text(stream: bytes) -> str:
    """The strings of a content stream. Pieces with only a shift in between are joined."""
    text, last = [], 0
    for piece in re.finditer(LITERAL + rb"|<([0-9A-Fa-f\s]+)>", stream, re.DOTALL):
        if not re.fullmatch(rb"[\s\d.+-]*", stream[last : piece.start()]):
            text.append("\n")
        last = piece.end()
        if piece[2] is None:
            value = literal_bytes(piece[1])
        else:
            digits = re.sub(rb"\s", b"", piece[2]).decode()
            value = bytes.fromhex(digits + "0" * (len(digits) % 2))
        text.append(value.replace(b"\x00", b"").decode("latin-1"))
    return "".join(text)


def pdf_strings(source: bytes) -> list[str]:
    """The readable strings of an object, not binary ones such as colour tables."""
    raw = [bytes.fromhex(h.decode()) for h in hex_strings(source, 4)]
    raw += [literal_bytes(literal) for literal in re.findall(LITERAL, source, re.DOTALL)]
    texts = []
    for value in raw:
        if value.startswith((b"\xfe\xff", b"\xff\xfe")):
            readings = {value.decode("utf-16", "ignore")}
        else:
            readings = {value.decode("latin-1"), value.decode("utf-8", "ignore")}
        texts += [text for text in readings if " ".join(text.split()).isprintable()]
    return texts


def literal_bytes(literal: bytes) -> bytes:
    return re.sub(rb"\\([0-7]{1,3}|.)", unescape, literal, flags=re.DOTALL)


def unescape(found: re.Match[bytes]) -> bytes:
    code = found[1]
    if code[:1] in b"01234567":
        return bytes([int(code, 8) & 255])
    return {b"n": b"\n", b"r": b"\r", b"t": b"\t", b"b": b"\b", b"f": b"\f"}.get(code, code)


def hex_strings(part: bytes, shortest: int = 8) -> list[bytes]:
    cleaned = (re.sub(rb"\s", b"", h) for h in re.findall(rb"<([0-9A-Fa-f\s]+)>", part))
    return [h for h in cleaned if len(h) >= shortest and len(h) % 2 == 0]


def plain_picture(doc: pymupdf.Document, xref: int) -> bool:
    """A background without anything on it that could be read."""
    if not xref:
        return False
    mask = re.match(r"(\d+) 0 R", doc.xref_get_key(xref, "SMask")[1])
    if mask and not plain_picture(doc, int(mask[1])):
        return False  # one colour, but the mask has the shape of the letters
    mask = re.match(r"(\d+) 0 R", doc.xref_get_key(xref, "Mask")[1])
    if mask and not plain_picture(doc, int(mask[1])):
        return False
    picture = pymupdf.Pixmap(doc, xref)
    if picture.colorspace:  # a mask has none, only its shape
        picture = pymupdf.Pixmap(pymupdf.csGRAY, picture)
    return max(picture.samples) - min(picture.samples) < 8


def scanned_pages(doc: pymupdf.Document) -> list[str]:
    """Pages that are a picture without its text: nothing can be found there."""
    pages = []
    for page in doc:
        text_length = len(fold(page.get_text()))
        # A scan may consist of several strips.
        areas = [pymupdf.Rect(i["bbox"]) & page.rect for i in page.get_image_info(xrefs=True)
                 if not plain_picture(doc, i["xref"])]
        covered = sum(abs(area) for area in areas if not area.is_empty) / abs(page.rect)
        if text_length < 20 and covered > 0.4:
            pages.append(str(page.number + 1))
        elif covered > 0.7:
            # A stamp such as "scanned on ..." does not make a scan searchable.
            above = [g for g in page_glyphs(page, flags=TEXT_FLAGS) if g.char.isalnum() and any(
                area.contains(pymupdf.Point((g.bbox[0] + g.bbox[2]) / 2,
                                            (g.bbox[1] + g.bbox[3]) / 2)) for area in areas)]
            if len(above) < 40 or len({round(g.bbox[3] / 5) for g in above}) < 3:
                pages.append(str(page.number + 1))
    return pages


def notes_on(data: bytes) -> list[str]:
    notes = []
    with pymupdf.open(stream=data, filetype="pdf") as doc:
        empty = [str(p.number + 1) for p in doc if len(fold(p.get_text())) < 20]
        pictures = [str(p.number + 1) for p in doc if p.get_images() or p.get_image_info()]
    if empty:
        notes.append(f"page {', '.join(empty)} has hardly any text")
    if pictures:
        notes.append(f"page {', '.join(pictures)} has pictures (logo, QR code?)")
    return notes


def open_pdf(source: Path, password: str = "") -> pymupdf.Document:
    # From memory, so that the original is never locked or written to.
    doc = pymupdf.open(stream=source.read_bytes(), filetype="pdf")
    if doc.needs_pass and not doc.authenticate(password):
        doc.close()
        raise NeedsPassword("The file is protected by a password.")
    return doc


def hidden_layers(source: Path, password: str) -> bool:
    # Opened separately: PyMuPDF keeps what it has read about layers.
    with open_pdf(source, password) as doc:
        return any(not layer["on"] for layer in doc.get_ocgs().values())


def clean_pdf(
    source: Path, terms: list[Term], password: str = ""
) -> tuple[bytes, dict[str, int], list[str]]:
    """(finished file, places removed per word, what the user should look at)"""
    with open_pdf(source, password) as doc:
        # Before any text is read: PyMuPDF remembers which layers are switched off.
        strip_hidden_places(doc)
        if scans := scanned_pages(doc):
            raise NotSafe(f"Page {', '.join(scans)} is a scan without text, so nothing can be"
                          " found in it.")
        unreadable, symbols = unreadable_text(doc)
        if unreadable:
            raise NotSafe(f"Page {', '.join(unreadable)} uses a font whose letters cannot be read,"
                          " so words may be missed.")
        values = values_in(doc, terms)
        terms = terms + values.numbers
        hits, moved, longer = redact(doc, terms)
        strip_keys(doc)  # making the copy above brings an empty metadata entry back
        data = doc.tobytes(
            garbage=4, clean=True, deflate=True, encryption=pymupdf.PDF_ENCRYPT_NONE, no_new_id=False
        )
    rest = leftovers(data, terms)
    if rest:
        raise NotSafe("Still found in the file: " + ", ".join(rest) + ".")
    notes = notes_on(data)
    if symbols:
        notes.append(f"page {', '.join(symbols)} has characters that cannot be read")
    if hidden_layers(source, password):
        notes.append("a layer that was switched off is visible now")
    if values.missing:
        notes.insert(0, "no value found behind: " + ", ".join(values.missing))
    if values.unsure:
        notes.insert(0, "more numbers near: " + ", ".join(values.unsure))
    longer |= values.longer
    if longer:
        notes.insert(0, "still part of a longer word: " + ", ".join(sorted(longer)))
    if moved:
        notes.insert(0, f"page {', '.join(moved)}: text next to a black bar moved or is missing")
    return data, hits, notes
