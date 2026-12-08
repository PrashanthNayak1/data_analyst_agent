"""Checks on uploaded files *before* parsing them.

Never trust a file extension: a ``.csv`` could be an executable and an
``.xlsx`` could be a "zip bomb" (a few KB that expands to many GB). We check:

* the extension is on an allowlist;
* the first bytes ("magic bytes") match the claimed format;
* for ``.xlsx`` (a zip archive): no macros, a bounded total uncompressed
  size and a bounded compression ratio.
"""

from __future__ import annotations

import zipfile
from enum import StrEnum
from pathlib import Path

from insight_engine.core.errors import ValidationFailedError

ZIP_MAGIC = b"PK\x03\x04"
MAX_XLSX_UNCOMPRESSED_BYTES = 1024 * 1024 * 1024  # 1 GB
MAX_XLSX_COMPRESSION_RATIO = 200


class FileFormat(StrEnum):
    CSV = "csv"
    XLSX = "xlsx"


EXTENSIONS: dict[str, FileFormat] = {
    "csv": FileFormat.CSV,
    "tsv": FileFormat.CSV,
    "txt": FileFormat.CSV,
    "xlsx": FileFormat.XLSX,
}


def format_from_filename(filename: str) -> tuple[FileFormat, str]:
    """Return (format, normalised extension) or raise for unsupported files."""
    extension = Path(filename).suffix.lower().lstrip(".")
    if extension in ("xlsm", "xls", "xlsb"):
        raise ValidationFailedError(
            f".{extension} files are not accepted (macros / legacy format). "
            "Save the workbook as .xlsx or export a CSV."
        )
    if extension not in EXTENSIONS:
        allowed = ", ".join(f".{e}" for e in EXTENSIONS)
        raise ValidationFailedError(f"Unsupported file type. Allowed: {allowed}.")
    return EXTENSIONS[extension], extension


def verify_content(path: Path, file_format: FileFormat) -> None:
    with path.open("rb") as handle:
        head = handle.read(8192)
    if file_format is FileFormat.XLSX:
        if not head.startswith(ZIP_MAGIC):
            raise ValidationFailedError("The file is not a valid .xlsx workbook.")
        _verify_xlsx_archive(path)
    elif b"\x00" in head and not head.startswith((b"\xff\xfe", b"\xfe\xff")):
        # NUL bytes mean binary content (UTF-16 with BOM is the exception).
        raise ValidationFailedError("The file does not look like a text (CSV) file.")


def _verify_xlsx_archive(path: Path) -> None:
    try:
        with zipfile.ZipFile(path) as archive:
            members = archive.infolist()
    except zipfile.BadZipFile as exc:
        raise ValidationFailedError("The .xlsx file is corrupt.") from exc

    names = {m.filename for m in members}
    if "[Content_Types].xml" not in names:
        raise ValidationFailedError("The file is not a valid .xlsx workbook.")
    if any(name.lower().endswith("vbaproject.bin") for name in names):
        raise ValidationFailedError("Workbooks containing macros are not accepted.")

    uncompressed = sum(m.file_size for m in members)
    compressed = max(sum(m.compress_size for m in members), 1)
    if uncompressed > MAX_XLSX_UNCOMPRESSED_BYTES:
        raise ValidationFailedError("The workbook expands to more than 1 GB.")
    if uncompressed / compressed > MAX_XLSX_COMPRESSION_RATIO:
        raise ValidationFailedError("The workbook has a suspicious compression ratio.")
