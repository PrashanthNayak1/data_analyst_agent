"""File type checks, content verification and local storage safety."""

from __future__ import annotations

import io
import uuid
import zipfile
from pathlib import Path

import pytest

from insight_engine.core.errors import ValidationFailedError
from insight_engine.ingestion.file_checks import FileFormat, format_from_filename, verify_content
from insight_engine.ingestion.naming import (
    column_names,
    dataset_table_name,
    normalize_identifier,
    reader_role_for,
)
from insight_engine.ingestion.storage import LocalFileStorage, sha256_of

# ----------------------------------------------------------------------------- formats


@pytest.mark.parametrize(
    ("filename", "expected"),
    [
        ("sales.csv", (FileFormat.CSV, "csv")),
        ("SALES.TSV", (FileFormat.CSV, "tsv")),
        ("export.txt", (FileFormat.CSV, "txt")),
        ("book.xlsx", (FileFormat.XLSX, "xlsx")),
    ],
)
def test_supported_formats(filename: str, expected: tuple[FileFormat, str]) -> None:
    assert format_from_filename(filename) == expected


@pytest.mark.parametrize("filename", ["macro.xlsm", "old.xls", "binary.xlsb"])
def test_macro_and_legacy_workbooks_rejected(filename: str) -> None:
    with pytest.raises(ValidationFailedError, match="not accepted"):
        format_from_filename(filename)


@pytest.mark.parametrize("filename", ["run.exe", "noext", "data.json"])
def test_unsupported_extensions_rejected(filename: str) -> None:
    with pytest.raises(ValidationFailedError, match="Unsupported"):
        format_from_filename(filename)


# ----------------------------------------------------------------------------- content


def make_zip(path: Path, members: dict[str, bytes]) -> Path:
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in members.items():
            archive.writestr(name, data)
    return path


def test_csv_with_binary_content_rejected(tmp_path: Path) -> None:
    path = tmp_path / "x.csv"
    path.write_bytes(b"MZ\x00\x00binary")
    with pytest.raises(ValidationFailedError, match="text"):
        verify_content(path, FileFormat.CSV)


def test_utf16_csv_with_bom_accepted(tmp_path: Path) -> None:
    path = tmp_path / "x.csv"
    path.write_bytes("a,b\n".encode("utf-16"))
    verify_content(path, FileFormat.CSV)


def test_renamed_file_is_not_an_xlsx(tmp_path: Path) -> None:
    path = tmp_path / "x.xlsx"
    path.write_bytes(b"a,b\n1,2\n")
    with pytest.raises(ValidationFailedError, match="not a valid"):
        verify_content(path, FileFormat.XLSX)


def test_zip_without_content_types_rejected(tmp_path: Path) -> None:
    path = make_zip(tmp_path / "x.xlsx", {"hello.txt": b"hi"})
    with pytest.raises(ValidationFailedError, match="not a valid"):
        verify_content(path, FileFormat.XLSX)


def test_workbook_with_macros_rejected(tmp_path: Path) -> None:
    path = make_zip(
        tmp_path / "x.xlsx", {"[Content_Types].xml": b"<x/>", "xl/vbaProject.bin": b"\x00"}
    )
    with pytest.raises(ValidationFailedError, match="macros"):
        verify_content(path, FileFormat.XLSX)


def test_zip_bomb_ratio_rejected(tmp_path: Path) -> None:
    path = make_zip(
        tmp_path / "x.xlsx", {"[Content_Types].xml": b"<x/>", "xl/big.xml": b"0" * 5_000_000}
    )
    with pytest.raises(ValidationFailedError, match="compression ratio"):
        verify_content(path, FileFormat.XLSX)


def test_corrupt_zip_rejected(tmp_path: Path) -> None:
    path = tmp_path / "x.xlsx"
    path.write_bytes(b"PK\x03\x04garbage")
    with pytest.raises(ValidationFailedError, match="corrupt"):
        verify_content(path, FileFormat.XLSX)


# ----------------------------------------------------------------------------- storage


def test_storage_is_content_addressed_and_deduplicated(tmp_path: Path) -> None:
    storage = LocalFileStorage(tmp_path)
    org = uuid.uuid4()
    first = storage.save(io.BytesIO(b"a,b\n1,2\n"), org_id=org, extension="csv", max_bytes=1000)
    second = storage.save(io.BytesIO(b"a,b\n1,2\n"), org_id=org, extension="csv", max_bytes=1000)
    assert first == second
    assert first.key == f"uploads/{org}/{first.sha256}.csv"
    assert sha256_of(storage.path_for(first.key)) == first.sha256
    assert [p.name for p in (tmp_path / "uploads" / str(org)).iterdir()] == [f"{first.sha256}.csv"]
    storage.delete(first.key)
    assert not storage.path_for(first.key).exists()


def test_storage_enforces_size_limit_and_cleans_up(tmp_path: Path) -> None:
    storage = LocalFileStorage(tmp_path)
    org = uuid.uuid4()
    with pytest.raises(ValidationFailedError, match="larger"):
        storage.save(io.BytesIO(b"x" * 2048), org_id=org, extension="csv", max_bytes=1024)
    with pytest.raises(ValidationFailedError, match="empty"):
        storage.save(io.BytesIO(b""), org_id=org, extension="csv", max_bytes=1024)
    assert list((tmp_path / "uploads" / str(org)).iterdir()) == []


def test_storage_rejects_traversal_and_bad_extensions(tmp_path: Path) -> None:
    storage = LocalFileStorage(tmp_path / "root")
    with pytest.raises(ValueError, match="escapes"):
        storage.path_for("../../etc/passwd")
    with pytest.raises(ValueError, match="extension"):
        storage.save(io.BytesIO(b"x"), org_id=uuid.uuid4(), extension="../csv", max_bytes=10)


# ----------------------------------------------------------------------------- naming


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Unit Price (€)", "unit_price"),
        ("2026 Sales", "c_2026_sales"),
        ("  Customer-ID ", "customer_id"),
        ("Ünïcödé", "unicode"),
        ("€€€", "fallback"),
        ("x" * 100, "x" * 55),
    ],
)
def test_normalize_identifier(raw: str, expected: str) -> None:
    assert normalize_identifier(raw, fallback="fallback") == expected


def test_column_names_deduplicate_and_fill_blanks() -> None:
    assert column_names(["Region", "region", "", "Region", "region_2"]) == [
        "region",
        "region_2",
        "column_3",
        "region_3",
        "region_2_2",
    ]


def test_table_and_role_names() -> None:
    dataset_id = uuid.UUID("0190c4e2-7a1b-7c3d-8e4f-123456789abc")
    assert dataset_table_name(dataset_id, 3) == "ds_123456789abc_v3"
    assert reader_role_for("wh_acme_co") == "ie_reader_acme_co"
