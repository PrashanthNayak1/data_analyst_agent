"""CSV and XLSX readers: encodings, delimiters, quoting, header detection, sheets."""

from __future__ import annotations

from pathlib import Path

import pytest
from openpyxl import Workbook

from insight_engine.core.errors import ValidationFailedError
from insight_engine.ingestion.readers import (
    CsvReader,
    XlsxReader,
    detect_delimiter,
    detect_encoding,
    detect_header_row,
)


def write(tmp_path: Path, content: bytes, name: str = "data.csv") -> Path:
    path = tmp_path / name
    path.write_bytes(content)
    return path


# ----------------------------------------------------------------------------- encodings


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("name,city\nJosé,Zürich\n".encode(), "utf-8"),
        (b"\xef\xbb\xbf" + "name\nJosé\n".encode(), "utf-8-sig"),
        ("name\nJosé\n".encode("utf-16"), "utf-16"),
    ],
)
def test_detect_encoding_known_cases(tmp_path: Path, raw: bytes, expected: str) -> None:
    assert detect_encoding(write(tmp_path, raw)) == expected


def test_windows_1252_file_is_decoded_correctly(tmp_path: Path) -> None:
    text = "name,price\nCafé crème,€5\nNaïve résumé,€7\n" * 20
    reader = CsvReader(write(tmp_path, text.encode("cp1252")))
    assert reader.details.encoding not in ("utf-8", "utf-8-sig")
    first = next(iter(reader.rows()))
    assert first == (2, ["Café crème", "€5"])


def test_utf16_csv_reads(tmp_path: Path) -> None:
    reader = CsvReader(write(tmp_path, "a,b\n1,2\n".encode("utf-16")))
    assert reader.header == ["a", "b"]
    assert list(reader.rows()) == [(2, ["1", "2"])]


# ----------------------------------------------------------------------------- delimiters


@pytest.mark.parametrize("delimiter", [",", ";", "\t", "|"])
def test_detect_delimiter(delimiter: str) -> None:
    sample = delimiter.join(["id", "name", "amount"]) + "\n" + delimiter.join(["1", "x", "2.5"])
    assert detect_delimiter(sample + "\n") == delimiter


def test_detect_delimiter_fallbacks() -> None:
    assert detect_delimiter("a,b", tab_hint=True) == "\t"
    assert detect_delimiter("single") == ","
    assert detect_delimiter("") == ","


def test_semicolon_csv_with_decimal_commas(tmp_path: Path) -> None:
    reader = CsvReader(write(tmp_path, b"name;amount\nA;1,5\nB;2,25\n"))
    assert reader.details.delimiter == ";"
    assert [cells for _, cells in reader.rows()] == [["A", "1,5"], ["B", "2,25"]]


# ----------------------------------------------------------------------------- structure


def test_quoted_newlines_report_starting_line(tmp_path: Path) -> None:
    content = b'id,comment\n1,"line one\nline two"\n2,plain\n'
    rows = list(CsvReader(write(tmp_path, content)).rows())
    assert rows == [(2, ["1", "line one\nline two"]), (4, ["2", "plain"])]


def test_blank_lines_are_skipped_and_header_found_after_them(tmp_path: Path) -> None:
    reader = CsvReader(write(tmp_path, b"\n\n id , name \n\n1,a\n,\n2,b\n"))
    assert reader.header == ["id", "name"]
    assert reader.details.header_line == 3
    assert list(reader.rows()) == [(5, ["1", "a"]), (7, ["2", "b"])]


def test_header_only_and_empty_files(tmp_path: Path) -> None:
    assert list(CsvReader(write(tmp_path, b"a,b\n")).rows()) == []
    with pytest.raises(ValidationFailedError, match="no header"):
        CsvReader(write(tmp_path, b"\n\n", "blank.csv"))


def test_ragged_rows_are_returned_for_the_pipeline_to_judge(tmp_path: Path) -> None:
    rows = list(CsvReader(write(tmp_path, b"a,b\n1,2,3\n4\n")).rows())
    assert rows == [(2, ["1", "2", "3"]), (3, ["4"])]


def test_tsv_hint(tmp_path: Path) -> None:
    reader = CsvReader(write(tmp_path, b"a\tb\n1\t2\n", "x.tsv"), tab_hint=True)
    assert reader.details.delimiter == "\t"


# ----------------------------------------------------------------------------- XLSX


def make_workbook(
    tmp_path: Path, sheets: dict[str, list[list[object]]], hidden: tuple[str, ...] = ()
) -> Path:
    workbook = Workbook()
    workbook.remove(workbook.active)  # type: ignore[arg-type]
    for title, rows in sheets.items():
        sheet = workbook.create_sheet(title)
        for row in rows:
            sheet.append(row)
        if title in hidden:
            sheet.sheet_state = "hidden"
    path = tmp_path / "book.xlsx"
    workbook.save(path)
    return path


def test_xlsx_header_detected_below_title_rows(tmp_path: Path) -> None:
    import datetime as dt

    path = make_workbook(
        tmp_path,
        {
            "Report": [
                ["Quarterly sales report"],
                [],
                ["Region", "Date", "Revenue", "Active"],
                ["North", dt.datetime(2026, 1, 31), 1200.5, True],
                [None, None, None, None],
                ["South", dt.datetime(2026, 2, 1, 9, 30), 800, False],
            ]
        },
    )
    reader = XlsxReader(path)
    assert reader.header == ["Region", "Date", "Revenue", "Active"]
    assert reader.details.header_line == 3
    assert list(reader.rows()) == [
        (4, ["North", "2026-01-31", "1200.5", "true"]),
        (6, ["South", "2026-02-01 09:30:00", "800", "false"]),
    ]


def test_xlsx_sheet_selection_and_hidden_sheets(tmp_path: Path) -> None:
    path = make_workbook(
        tmp_path,
        {"Secret": [["a", "b"], [1, 2]], "Data": [["x", "y"], [3, 4]], "Other": [["p", "q"]]},
        hidden=("Secret",),
    )
    reader = XlsxReader(path)
    assert reader.details.sheet == "Data"  # first *visible* sheet
    assert reader.details.available_sheets == ["Data", "Other"]
    assert XlsxReader(path, sheet="Other").header == ["p", "q"]
    with pytest.raises(ValidationFailedError, match="not found"):
        XlsxReader(path, sheet="Secret")


def test_xlsx_without_header(tmp_path: Path) -> None:
    path = make_workbook(tmp_path, {"S": [[1, 2, 3], [4, 5, 6]]})
    with pytest.raises(ValidationFailedError, match="No header row"):
        XlsxReader(path)


def test_detect_header_row_rules() -> None:
    assert detect_header_row([]) is None
    assert detect_header_row([["", ""]]) is None
    assert detect_header_row([["only"]]) == 0
    assert detect_header_row([["Title", "", ""], ["a", "b", "c"], ["1", "2", "3"]]) == 1
    assert detect_header_row([["1", "2"], ["3", "4"]]) is None
