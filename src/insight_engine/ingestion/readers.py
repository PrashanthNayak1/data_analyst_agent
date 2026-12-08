"""Readers turn a CSV or XLSX file into rows of strings with source line numbers.

Every reader produces the same shape, so the rest of the pipeline (type
detection, loading) does not care where the data came from:

* ``header``: the raw header cells;
* ``rows()``: ``(line_number, cells)`` for each data row, cells as strings;
* ``details``: how the file was read (encoding, delimiter, sheet, header row),
  stored in the dataset version so the load is explainable later.

Values stay strings here. Interpreting them (numbers, dates) is the job of
``type_detection``: keeping parsing and interpretation separate makes both
easier to test.
"""

from __future__ import annotations

import codecs
import csv
import datetime as dt
from collections.abc import Generator, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

import charset_normalizer
from openpyxl import load_workbook

from insight_engine.core.errors import ValidationFailedError

CSV_DELIMITERS = ",;\t|"
SNIFF_BYTES = 64 * 1024
HEADER_SCAN_ROWS = 20
CHAOS_TOLERANCE = 0.1  # how much "messier" cp1252 may read than the best guess
# csv's default field limit (128 KB) is raised so long text fields do not
# abort the load; a hard cap still protects memory.
csv.field_size_limit(10 * 1024 * 1024)


@dataclass
class ReadDetails:
    format: str
    encoding: str | None = None
    delimiter: str | None = None
    sheet: str | None = None
    available_sheets: list[str] = field(default_factory=list)
    header_line: int = 1


class TabularReader(Protocol):
    header: list[str]
    details: ReadDetails

    def rows(self) -> Iterator[tuple[int, list[str]]]: ...


# ----------------------------------------------------------------------------- CSV


def detect_encoding(path: Path) -> str:
    """Pick a text encoding that decodes the *whole* file without errors.

    Order: byte-order mark -> UTF-8 (by far the most common, and strict, so a
    clean decode is strong evidence) -> cp1252 if it reads about as well as
    charset-normalizer's best guess -> that guess -> latin-1 (decodes any byte).

    Why prefer cp1252 (Excel's default on Western Windows): for short Western
    text, single-byte code pages are nearly indistinguishable statistically;
    charset-normalizer may rank e.g. Baltic cp775 first and turn "Café" into
    "Caķ". A clearly better guess (Cyrillic, Japanese, ...) still wins.
    """
    with path.open("rb") as handle:
        head = handle.read(4)
    if head.startswith(codecs.BOM_UTF8):
        return "utf-8-sig"
    if head.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return "utf-16"
    if _decodes_cleanly(path, "utf-8"):
        return "utf-8"

    candidates: list[str] = []
    guess = charset_normalizer.from_path(path, steps=5, chunk_size=SNIFF_BYTES).best()
    western = charset_normalizer.from_path(
        path, steps=5, chunk_size=SNIFF_BYTES, cp_isolation=["cp1252"]
    ).best()
    if western is not None and (guess is None or western.chaos <= guess.chaos + CHAOS_TOLERANCE):
        candidates.append("cp1252")
    if guess is not None:
        candidates.append(codecs.lookup(guess.encoding).name)
    candidates += [c for c in ("cp1252", "latin-1") if c not in candidates]

    for encoding in candidates:
        if _decodes_cleanly(path, encoding):
            return encoding
    return "latin-1"  # pragma: no cover - latin-1 always decodes


def _decodes_cleanly(path: Path, encoding: str) -> bool:
    decoder = codecs.getincrementaldecoder(encoding)(errors="strict")
    try:
        with path.open("rb") as handle:
            while chunk := handle.read(1024 * 1024):
                decoder.decode(chunk)
            decoder.decode(b"", final=True)
    except UnicodeDecodeError:
        return False
    return True


def detect_delimiter(sample: str, *, tab_hint: bool = False) -> str:
    if tab_hint:
        return "\t"
    try:
        return csv.Sniffer().sniff(sample, delimiters=CSV_DELIMITERS).delimiter
    except csv.Error:
        first_line = sample.splitlines()[0] if sample else ""
        counts = {d: first_line.count(d) for d in CSV_DELIMITERS}
        best = max(counts, key=lambda d: counts[d])
        return best if counts[best] > 0 else ","


class CsvReader:
    def __init__(self, path: Path, *, tab_hint: bool = False) -> None:
        self._path = path
        encoding = detect_encoding(path)
        with path.open(encoding=encoding, newline="") as handle:
            sample = handle.read(SNIFF_BYTES)
        delimiter = detect_delimiter(sample, tab_hint=tab_hint)
        self.details = ReadDetails(format="csv", encoding=encoding, delimiter=delimiter)

        header_rows = self._iter_records()
        try:
            line, header = next(header_rows)
        except StopIteration:
            raise ValidationFailedError("The file has no header row.") from None
        finally:
            header_rows.close()  # closes the underlying file handle now
        self.details.header_line = line
        self.header = [cell.strip() for cell in header]

    def _iter_records(self) -> Generator[tuple[int, list[str]]]:
        with self._path.open(encoding=self.details.encoding, newline="") as handle:
            reader = csv.reader(handle, delimiter=self.details.delimiter or ",", strict=False)
            start_line = 1
            try:
                for record in reader:
                    # line_num is the physical line where the record *ended*
                    # (quoted fields may span lines); report where it started.
                    if record and any(cell.strip() for cell in record):
                        yield start_line, record
                    start_line = reader.line_num + 1
            except csv.Error as exc:
                raise ValidationFailedError(
                    f"The CSV file could not be parsed near line {start_line}: {exc}."
                ) from exc

    def rows(self) -> Iterator[tuple[int, list[str]]]:
        records = self._iter_records()
        try:
            next(records, None)  # skip header
            yield from records
        finally:
            records.close()


# ----------------------------------------------------------------------------- XLSX


def _cell_to_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, dt.datetime):
        if value.time() == dt.time(0, 0):
            return value.date().isoformat()
        return value.isoformat(sep=" ")
    if isinstance(value, dt.date | dt.time):
        return value.isoformat()
    if isinstance(value, float):
        if value.is_integer() and abs(value) < 1e15:
            return str(int(value))
        return repr(value)
    return str(value).strip()


class XlsxReader:
    def __init__(self, path: Path, *, sheet: str | None = None) -> None:
        self._path = path
        workbook = load_workbook(path, read_only=True, data_only=True)
        try:
            visible = [ws.title for ws in workbook.worksheets if ws.sheet_state == "visible"]
            if not visible:
                raise ValidationFailedError("The workbook has no visible sheets.")
            if sheet is not None and sheet not in visible:
                raise ValidationFailedError(
                    f"Sheet {sheet!r} not found. Available sheets: {', '.join(visible)}."
                )
            chosen = sheet or visible[0]
            self.details = ReadDetails(format="xlsx", sheet=chosen, available_sheets=visible)
            head = [
                [_cell_to_text(v) for v in row]
                for row in workbook[chosen].iter_rows(max_row=HEADER_SCAN_ROWS, values_only=True)
            ]
        finally:
            workbook.close()

        header_index = detect_header_row(head)
        if header_index is None:
            raise ValidationFailedError(f"No header row found in sheet {chosen!r}.")
        self.details.header_line = header_index + 1
        self.header = _trim_trailing_empty(head[header_index])

    def rows(self) -> Iterator[tuple[int, list[str]]]:
        workbook = load_workbook(self._path, read_only=True, data_only=True)
        try:
            worksheet = workbook[self.details.sheet or ""]
            for row_number, row in enumerate(
                worksheet.iter_rows(min_row=self.details.header_line + 1, values_only=True),
                start=self.details.header_line + 1,
            ):
                cells = [_cell_to_text(v) for v in row]
                if any(cells):
                    yield row_number, cells
        finally:
            workbook.close()


def detect_header_row(rows: list[list[str]]) -> int | None:
    """Index of the first row that looks like a header.

    Spreadsheets often start with a title ("Sales report Q3") and blank lines.
    A header row is wide (at least half as wide as the widest early row) and
    mostly text, not numbers.
    """
    widths = [sum(1 for cell in row if cell) for row in rows]
    if not widths or max(widths) == 0:
        return None
    min_width = max(2, (max(widths) + 1) // 2) if max(widths) > 1 else 1
    for index, row in enumerate(rows):
        filled = [cell for cell in row if cell]
        if len(filled) < min_width:
            continue
        textual = sum(1 for cell in filled if not _looks_numeric(cell))
        if textual / len(filled) >= 0.7:
            return index
    return None


def _looks_numeric(cell: str) -> bool:
    try:
        float(cell.replace(",", ""))
    except ValueError:
        return False
    return True


def _trim_trailing_empty(cells: list[str]) -> list[str]:
    end = len(cells)
    while end > 0 and not cells[end - 1]:
        end -= 1
    return cells[:end]
