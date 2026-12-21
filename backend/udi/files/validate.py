"""Upload validation: what is allowed in, decided from the NAME and the CONTENT (never the client's Content-Type), before anything is stored.

Allowlist, not blocklist: csv/tsv/txt, json/jsonl/ndjson, xml, xlsx. Everything else (legacy .xls, macro workbooks, archives, scripts, html, svg,
executables, images, pdf) is refused. Uploads are only ever PARSED as data: never executed, never rendered, never unpacked to disk."""
from __future__ import annotations

import re
import unicodedata
import zipfile

MAX_NAME = 200
EXT = {"csv": "csv", "tsv": "csv", "txt": "csv", "json": "json", "jsonl": "jsonl", "ndjson": "jsonl", "xml": "xml", "xlsx": "xlsx"}
_RESERVED = {"con", "prn", "aux", "nul", *{f"com{i}" for i in range(1, 10)}, *{f"lpt{i}" for i in range(1, 10)}}
_MAGIC = [(b"MZ", "an executable"), (b"\x7fELF", "an executable"), (b"%PDF", "a PDF"), (b"\x89PNG", "an image"), (b"\xff\xd8\xff", "an image"), (b"GIF8", "an image"),
          (b"\x1f\x8b", "a compressed archive"), (b"Rar!", "an archive"), (b"7z\xbc\xaf", "an archive"), (b"\xd0\xcf\x11\xe0", "a legacy Office file (.xls/.doc): save it as .xlsx or .csv")]
ZIP_MAX_UNCOMPRESSED = 1 << 30
ZIP_MAX_RATIO = 200
ZIP_MAX_MEMBERS = 10_000


class FileRejected(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code, self.message = code, message


def clean_name(raw: str | None) -> str:
    """The display name: no directories, no control characters, normalised, bounded. It is NEVER used to build a storage path."""
    n = unicodedata.normalize("NFC", str(raw or "").replace("\\", "/").rsplit("/", 1)[-1])
    n = re.sub(r"[\x00-\x1f\x7f<>:\"|?*]", "", n).strip(" .")
    if not n:
        raise FileRejected("BAD_NAME", "the file needs a name")
    if n.split(".")[0].lower() in _RESERVED:
        raise FileRejected("BAD_NAME", "that file name is reserved by the operating system")
    return n[:MAX_NAME]


def type_from_name(name: str) -> str:
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    if ext not in EXT:
        raise FileRejected("UNSUPPORTED_TYPE", f"files of type '.{ext or '?'}' are not accepted. Allowed: .csv .tsv .txt .json .jsonl .ndjson .xml .xlsx"
                                              + (" (save legacy .xls as .xlsx or .csv)" if ext == "xls" else "") + (" (macro-enabled workbooks are not accepted)" if ext == "xlsm" else ""))
    return EXT[ext]


def _check_xlsx(path: str) -> None:
    if not zipfile.is_zipfile(path):
        raise FileRejected("BAD_CONTENT", "the file is named .xlsx but is not a valid workbook")
    with zipfile.ZipFile(path) as z:
        infos = z.infolist()
        names = [i.filename for i in infos]
        if len(infos) > ZIP_MAX_MEMBERS:
            raise FileRejected("ARCHIVE_BOMB", "the workbook contains an unreasonable number of parts")
        if "[Content_Types].xml" not in names or "xl/workbook.xml" not in names:
            raise FileRejected("BAD_CONTENT", "the file is not an Excel workbook")
        if any(n.lower().endswith("vbaproject.bin") for n in names):
            raise FileRejected("MACROS", "workbooks containing macros are not accepted: save a macro-free .xlsx")
        if any(n.startswith("/") or ".." in n.split("/") for n in names):
            raise FileRejected("BAD_CONTENT", "the workbook contains unsafe part names")
        if any(n.lower().endswith((".exe", ".dll", ".js", ".vbs", ".bat", ".ps1")) for n in names):
            raise FileRejected("BAD_CONTENT", "the workbook embeds executable content")
        total = sum(i.file_size for i in infos)
        packed = sum(i.compress_size for i in infos) or 1
        if total > ZIP_MAX_UNCOMPRESSED or total / packed > ZIP_MAX_RATIO:
            raise FileRejected("ARCHIVE_BOMB", "the workbook expands to an unreasonable size (compression bomb)")


def validate_upload(path: str, display_name: str, size: int, max_bytes: int) -> str:
    """-> the file type. Raises FileRejected with a stable code and a message safe to show."""
    if size == 0:
        raise FileRejected("EMPTY", "the file is empty")
    if size > max_bytes:
        raise FileRejected("TOO_LARGE", f"the file is {size / 1048576:.1f} MB; the limit is {max_bytes / 1048576:.0f} MB")
    ft = type_from_name(display_name)
    with open(path, "rb") as f:
        head = f.read(4096)
    if ft == "xlsx":
        _check_xlsx(path)
        return ft
    for magic, what in _MAGIC:
        if head.startswith(magic):
            raise FileRejected("BAD_CONTENT", f"the content looks like {what}, not a data file")
    if head.startswith(b"PK\x03\x04"):
        raise FileRejected("BAD_CONTENT", "the content is a zip archive: upload the data file itself (archives are not accepted)")
    low = head.lstrip(b"\xef\xbb\xbf \t\r\n").lower()
    if low.startswith((b"<!doctype html", b"<html", b"<script", b"<svg", b"<?php", b"#!/")):
        raise FileRejected("BAD_CONTENT", "the content looks like a web page or script, not a data file")
    return ft
