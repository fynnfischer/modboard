"""Get the words out of one stored file, whatever its format.

The harvest stores files verbatim. Two readers need their text: the model
passes, which want a capped excerpt plus images and scans as attachments, and
the search index, which wants every word. Both route a file the same way, so
the routing lives here once:

1. **Which format is it?** :func:`file_suffix` asks, in order, the original
   filename the manifest kept, the stored name, Moodle's ``mimetype`` and the
   file's first bytes. A name cut to length or a localised mimetype
   ("Unformatierte Textdatei") then still lands on the right reader.
2. **What does it say?** One function per family: plain text and markup,
   notebooks, PDFs with a text layer, Office/OpenDocument files (ZIPs of XML,
   read with the standard library) and ZIP archives.

Images and scanned PDFs have no words to extract here; pass 1 transcribes
them and the index takes the transcript from its report.
"""

from __future__ import annotations

import fnmatch
import html
import json
import re
import zipfile
from pathlib import Path
from typing import Any
from xml.etree import ElementTree

from ..config import (
    ARCHIVE_MAX_MEMBER_BYTES,
    ARCHIVE_MAX_MEMBERS,
    ARCHIVE_SUFFIXES,
    IMAGE_SUFFIXES,
    INERT_SUFFIXES,
    MIMETYPE_SUFFIXES,
    NEEDS_CONVERSION_SUFFIXES,
    OFFICE_SUFFIXES,
    TEXT_SUFFIXES,
    TRUNCATED_SUFFIXES,
)

#: Every suffix some reader handles. A guess outside this set is no answer.
KNOWN_SUFFIXES = (
    TEXT_SUFFIXES | set(IMAGE_SUFFIXES) | INERT_SUFFIXES | set(OFFICE_SUFFIXES)
    | ARCHIVE_SUFFIXES | NEEDS_CONVERSION_SUFFIXES | {".pdf"}
)

#: Bytes read to recognise a file with no usable name.
_SNIFF_BYTES = 8192


# ----------------------------------------------------------------------
# Which format
# ----------------------------------------------------------------------


def _suffix_of(name: Any) -> str:
    """Lower-cased suffix of a name, mapped back if the harvest truncated it."""
    suffix = Path(str(name or "")).suffix.lower()
    return TRUNCATED_SUFFIXES.get(suffix, suffix)


def file_suffix(
    path: Path, *, filename: Any = None, mimetype: Any = None
) -> str:
    """Decide which format a stored file is, as a suffix such as ``.pdf``.

    Returns ``""`` when nothing recognises it.
    """
    for guess in (_suffix_of(filename), _suffix_of(path.name)):
        if guess in KNOWN_SUFFIXES:
            return guess
    guess = MIMETYPE_SUFFIXES.get(str(mimetype or "").split(";")[0].strip().lower())
    if guess:
        return guess
    return sniff_suffix(path)


def sniff_suffix(path: Path) -> str:
    """Recognise a file by its first bytes; ``""`` when they say nothing."""
    try:
        with path.open("rb") as handle:
            head = handle.read(_SNIFF_BYTES)
    except OSError:
        return ""
    if head.startswith(b"%PDF"):
        return ".pdf"
    if head.startswith(b"\x89PNG"):
        return ".png"
    if head.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if head.startswith(b"GIF8"):
        return ".gif"
    if head.startswith(b"PK\x03\x04"):
        return _zip_kind(path)
    if head and b"\x00" not in head:
        stripped = head.lstrip()
        if stripped.startswith(b"{") and b'"cells"' in head:
            return ".ipynb"
        if stripped[:15].lower().startswith((b"<!doctype html", b"<html")):
            return ".html"
        return ".txt"
    return ""


def _zip_kind(path: Path) -> str:
    """Tell an Office file from a plain ZIP by the members it holds."""
    try:
        with zipfile.ZipFile(path) as archive:
            names = set(archive.namelist())
    except (OSError, zipfile.BadZipFile):
        return ""
    if "word/document.xml" in names:
        return ".docx"
    if "ppt/presentation.xml" in names:
        return ".pptx"
    if "xl/workbook.xml" in names:
        return ".xlsx"
    return ".zip"


# ----------------------------------------------------------------------
# Plain text, markup and notebooks
# ----------------------------------------------------------------------

_SCRIPT_RE = re.compile(r"<(script|style)\b.*?</\1>", re.S | re.I)
_TAG_RE = re.compile(r"<[^>]+>")
_BLANKS_RE = re.compile(r"\n{3,}")


def visible_text(markup: str) -> str:
    """Strip HTML to the words a reader would see, preserving block structure.

    Tags become whitespace rather than nothing, so adjacent table cells do not
    run together and a tabular layout stays legible as rows.
    """
    text = _SCRIPT_RE.sub(" ", markup)
    text = re.sub(r"<(br|/p|/div|/tr|/li|/h[1-6])\s*/?>", "\n", text, flags=re.I)
    text = re.sub(r"</t[dh]>", "\t", text, flags=re.I)
    text = _TAG_RE.sub(" ", text)
    text = html.unescape(text)
    text = "\n".join(re.sub(r"[ \t]+", " ", line).strip() for line in text.splitlines())
    return _BLANKS_RE.sub("\n\n", text).strip()


def notebook_text(raw: str) -> str:
    """Extract the source and markdown cells from a notebook's JSON."""
    try:
        payload = json.loads(raw)
    except ValueError:
        return raw
    if not isinstance(payload, dict):
        return raw
    chunks = []
    for cell in payload.get("cells") or []:
        source = cell.get("source")
        body = "".join(source) if isinstance(source, list) else str(source or "")
        if body.strip():
            chunks.append(f"[{cell.get('cell_type', 'cell')}]\n{body}")
    return "\n\n".join(chunks)


def decode_text(raw: str, suffix: str) -> str:
    """Turn the raw contents of a text-format file into readable text."""
    if suffix == ".ipynb":
        return notebook_text(raw)
    if suffix in {".html", ".htm", ".xml"}:
        return visible_text(raw)
    return raw


def plain_text(path: Path, suffix: str) -> str:
    """Read a text-format file from disk; see :func:`decode_text`."""
    return decode_text(path.read_text(encoding="utf-8", errors="replace"), suffix)


# ----------------------------------------------------------------------
# PDF
# ----------------------------------------------------------------------


def pdf_text(path: Path) -> tuple[str, int]:
    """Return a PDF's text layer and its page count.

    Pages are separated by form feeds, so a caller can still tell where one
    ends. A scan returns little or no text; deciding what that means is the
    caller's business.
    """
    import pymupdf  # imported lazily: only the PDF path needs it

    with pymupdf.open(path) as pdf:
        return "\f".join(page.get_text() for page in pdf), pdf.page_count


# ----------------------------------------------------------------------
# Office and OpenDocument
# ----------------------------------------------------------------------


def _local(tag: str) -> str:
    """An XML tag without its namespace."""
    return tag.rsplit("}", 1)[-1]


def _paragraphs(xml: bytes) -> list[str]:
    """Text of every paragraph in a Word, PowerPoint or OpenDocument part.

    OOXML keeps a paragraph's words in ``t`` runs, with tabs and breaks as
    their own elements; OpenDocument puts them straight into ``p``/``h``.
    """
    root = ElementTree.fromstring(xml)
    out = []
    for element in root.iter():
        if _local(element.tag) not in {"p", "h"}:
            continue
        runs = []
        has_runs = False
        for child in element.iter():
            name = _local(child.tag)
            if name == "t":
                has_runs = True
                runs.append(child.text or "")
            elif name == "tab":
                runs.append("\t")
            elif name in {"br", "line-break"}:
                runs.append("\n")
        text = "".join(runs) if has_runs else "".join(element.itertext())
        if text.strip():
            out.append(text.strip())
    return out


def _sheet_rows(xml: bytes, shared: list[str]) -> list[str]:
    """One tab-separated line per row of an Excel worksheet."""
    root = ElementTree.fromstring(xml)
    rows = []
    for row in root.iter():
        if _local(row.tag) != "row":
            continue
        cells = []
        for cell in row:
            if _local(cell.tag) != "c":
                continue
            kind = cell.get("t")
            value = next((c.text for c in cell if _local(c.tag) == "v"), None)
            if kind == "s" and value is not None:
                try:
                    value = shared[int(value)]
                except (ValueError, IndexError):
                    pass
            elif kind == "inlineStr":
                value = "".join(t.text or "" for t in cell.iter() if _local(t.tag) == "t")
            cells.append(str(value or ""))
        if any(cells):
            rows.append("\t".join(cells).rstrip())
    return rows


def _natural(name: str) -> list[Any]:
    """Sort key putting ``slide10`` after ``slide9``."""
    return [int(part) if part.isdigit() else part for part in re.split(r"(\d+)", name)]


def office_text(path: Path, suffix: str) -> str:
    """Read the text of a ``.docx``/``.pptx``/``.xlsx`` or OpenDocument file."""
    patterns = OFFICE_SUFFIXES[suffix]
    with zipfile.ZipFile(path) as archive:
        names = archive.namelist()
        if suffix == ".xlsx":
            shared = (
                _shared_strings(archive.read("xl/sharedStrings.xml"))
                if "xl/sharedStrings.xml" in names
                else []
            )
            sheets = sorted(fnmatch.filter(names, patterns[1]), key=_natural)
            blocks = []
            for sheet in sheets:
                rows = _sheet_rows(archive.read(sheet), shared)
                if rows:
                    blocks.append(f"[{Path(sheet).stem}]\n" + "\n".join(rows))
            return "\n\n".join(blocks)

        blocks = []
        for pattern in patterns:
            for member in sorted(fnmatch.filter(names, pattern), key=_natural):
                paragraphs = _paragraphs(archive.read(member))
                if not paragraphs:
                    continue
                # Slides and notes are labelled so a quote can be placed.
                label = f"[{Path(member).stem}]\n" if "*" in pattern else ""
                blocks.append(label + "\n".join(paragraphs))
        return "\n\n".join(blocks)


def _shared_strings(xml: bytes) -> list[str]:
    """The shared-string table of a workbook, in index order."""
    root = ElementTree.fromstring(xml)
    return [
        "".join(t.text or "" for t in item.iter() if _local(t.tag) == "t")
        for item in root
        if _local(item.tag) == "si"
    ]


# ----------------------------------------------------------------------
# Archives
# ----------------------------------------------------------------------


def archive_text(path: Path) -> str:
    """List an archive's members and read the ones in a text format.

    The listing comes first, so an archive of data files is still findable by
    what it holds. Members are capped in number and size: an archive is the
    one input whose unpacked size the harvest never checked.
    """
    with zipfile.ZipFile(path) as archive:
        members = [
            info for info in archive.infolist()
            if not info.is_dir() and not info.filename.startswith("__MACOSX/")
        ]
        listing = "\n".join(f"- {info.filename}" for info in members[:ARCHIVE_MAX_MEMBERS])
        more = len(members) - ARCHIVE_MAX_MEMBERS
        blocks = [f"Archive contents ({len(members)} files):\n{listing}"
                  + (f"\n- ... and {more} more" if more > 0 else "")]
        for info in members[:ARCHIVE_MAX_MEMBERS]:
            suffix = _suffix_of(info.filename)
            if suffix not in TEXT_SUFFIXES or info.file_size > ARCHIVE_MAX_MEMBER_BYTES:
                continue
            raw = archive.read(info).decode("utf-8", errors="replace")
            text = decode_text(raw, suffix).strip()
            if text:
                blocks.append(f"=== {info.filename} ===\n{text}")
    return "\n\n".join(blocks)
