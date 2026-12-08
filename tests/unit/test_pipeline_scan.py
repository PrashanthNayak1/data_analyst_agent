"""Pass 1 / pass 2 logic of the ingestion pipeline, without a database."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from insight_engine.core.errors import DataQualityError, InsightError, ProviderError
from insight_engine.ingestion.file_checks import FileFormat
from insight_engine.ingestion.pipeline import IngestLimits, converted_rows, fit_row, scan
from insight_engine.ingestion.readers import ReadDetails
from insight_engine.ingestion.service import warehouse_view_base
from insight_engine.ingestion.type_detection import PhysicalType
from insight_engine.jobs.queue import backoff_seconds
from insight_engine.jobs.worker import is_retryable

LIMITS = IngestLimits(max_rows=1000, max_columns=10, max_malformed_ratio=0.2)


class FakeReader:
    def __init__(self, header: list[str], rows: list[list[str]]) -> None:
        self.header = header
        self.details = ReadDetails(format="csv")
        self._rows = rows

    def rows(self) -> Iterator[tuple[int, list[str]]]:
        yield from enumerate(self._rows, start=2)


@pytest.mark.parametrize(
    ("cells", "pad", "expected"),
    [
        (["a", "b"], False, ["a", "b"]),
        (["a", "b", "", " "], False, ["a", "b"]),
        (["a", "b", "c"], False, None),
        (["a"], False, None),
        (["a"], True, ["a", ""]),
    ],
)
def test_fit_row(cells: list[str], pad: bool, expected: list[str] | None) -> None:
    assert fit_row(cells, 2, pad_short=pad) == expected


def test_scan_detects_types_and_counts_malformed_rows() -> None:
    reader = FakeReader(
        ["Region", "Amount", "When", ""],
        [["N", "1", "2026-01-01"]] * 9 + [["S", "2"]] + [["E", "3.5", "2026-01-02"]],
    )
    result = scan(reader, FileFormat.CSV, LIMITS)
    assert result.names == ["region", "amount", "when"]
    assert [t.physical_type for t in result.types] == [
        PhysicalType.TEXT,
        PhysicalType.DECIMAL,
        PhysicalType.DATE,
    ]
    assert (result.row_count, result.malformed_count) == (10, 1)
    assert result.malformed_samples == [{"line": 11, "fields": 2, "expected": 3}]


def test_scan_pads_short_spreadsheet_rows() -> None:
    reader = FakeReader(["a", "b"], [["1"], ["2", "x"]])
    result = scan(reader, FileFormat.XLSX, LIMITS)
    assert (result.row_count, result.malformed_count) == (2, 0)


@pytest.mark.parametrize(
    ("header", "rows", "message"),
    [
        (["", ""], [["1"]], "header row is empty"),
        ([f"c{i}" for i in range(11)], [], "11 columns"),
        (["a"], [], "no valid data rows"),
        (["a", "b"], [["1", "2"], ["1"], ["1"]], "wrong number of fields"),
        (["a"], [["1"]] * 1001, "more than 1,000"),
    ],
)
def test_scan_rejects_bad_files(header: list[str], rows: list[list[str]], message: str) -> None:
    with pytest.raises(DataQualityError, match=message):
        scan(FakeReader(header, rows), FileFormat.CSV, LIMITS)


def test_converted_rows_skip_malformed_and_convert_values() -> None:
    reader = FakeReader(["amt", "day"], [["$1,000", "31/01/2026"], ["bad"], ["$5", "01/02/2026"]])
    result = scan(
        reader, FileFormat.CSV, IngestLimits(max_rows=10, max_columns=5, max_malformed_ratio=0.5)
    )
    assert list(converted_rows(reader, FileFormat.CSV, result.types)) == [
        (2, "1000", "2026-01-31"),
        (4, "5", "2026-02-01"),
    ]


def test_warehouse_view_never_shadows_version_tables() -> None:
    assert warehouse_view_base("Sales 2026") == "sales_2026"
    assert warehouse_view_base("ds_0123456789ab_v1") == "dataset_ds_0123456789ab_v1"
    assert warehouse_view_base("!!!") == "dataset"


def test_retry_policy() -> None:
    assert is_retryable(RuntimeError("connection lost"))
    assert is_retryable(ProviderError())
    assert not is_retryable(DataQualityError())
    assert not is_retryable(InsightError())


def test_backoff_grows_and_is_capped() -> None:
    assert [backoff_seconds(n) for n in (0, 1, 2, 3)] == [10, 10, 20, 40]
    assert backoff_seconds(30) == 600
