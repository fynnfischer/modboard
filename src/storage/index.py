"""Full-text search over everything the harvest pulled.

One row per manifest item -- every text, every file, every link -- whether or
not it has words to search. An item without text is still listed, with the
reason, so a question about it gets "there is a file ``data.RData`` in week 3
that holds no text" rather than silence.

Words come from three places:

* the item itself, read by :mod:`src.extraction.text` -- HTML, PDFs with a
  text layer, notebooks, Office files, archives, plain text and code;
* pass 1's ``transcript`` for images and scanned PDFs, which have no words of
  their own;
* for a link, its title, URL and description (the page it points to is never
  fetched).

The index lives in the corpus as ``index.sqlite``, not in the course
database: that one is dropped on every sync, while this one is updated in
place. :meth:`SourceIndex.refresh` re-reads an item only when what its text is
made from changed -- its ``sha256``, or the transcript -- so a sync that
changed two files re-reads two files.

Rows are keyed by ``source_id``, the same id pass 2 cites, so a citation in a
course document resolves to a row here.

::

    index = SourceIndex.for_corpus(root)
    index.refresh()
    index.search("Prüfung Hilfsmittel", course_ids=[31803])
    index.get("f31803-230cffb178")
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Iterable

from ..config import (
    ARCHIVE_SUFFIXES,
    IMAGE_SUFFIXES,
    INDEX_FILENAME,
    INERT_SUFFIXES,
    MANIFEST_FILENAME,
    MIN_CHARS_PER_PAGE,
    NEEDS_CONVERSION_SUFFIXES,
    OFFICE_SUFFIXES,
    SCREENING_FILENAME,
    TEXT_SUFFIXES,
)
from ..data_retention.corpus import ensure_source_ids
from ..extraction.text import (
    archive_text,
    file_suffix,
    office_text,
    pdf_text,
    plain_text,
    visible_text,
)
from ..logs import get_logger

log = get_logger("index")

#: Bumped when the tables change shape; a mismatch rebuilds the index.
INDEX_SCHEMA_VERSION = 2

SCHEMA = """
CREATE TABLE IF NOT EXISTS source (
    source_id    TEXT PRIMARY KEY,
    course_id    INTEGER NOT NULL,
    course       TEXT,
    origin       TEXT NOT NULL,     -- text | file | link
    kind         TEXT,              -- page, label, forum ... for a text; the
                                    -- harvest source for a file; "link"
    name         TEXT NOT NULL,
    section      TEXT,
    module_name  TEXT,
    modname      TEXT,
    cmid         INTEGER,
    stored_path  TEXT,
    url          TEXT,
    format       TEXT,              -- the suffix the file was read as
    medium       TEXT NOT NULL,     -- text | pdf | scan | image | link | none
    pages        INTEGER,
    bytes        INTEGER,
    sha256       TEXT,
    retrieved_at INTEGER,
    chars        INTEGER NOT NULL DEFAULT 0,
    text_from    TEXT,              -- content | transcript | metadata
    unreadable   TEXT,              -- why there is no text, if there is none
    relevant     INTEGER,           -- pass 1's verdict: 1, 0 or NULL
    categories   TEXT,              -- pass 1's categories, JSON
    content_key  TEXT NOT NULL,     -- what the text was made from
    indexed_at   INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS source_course ON source (course_id);
CREATE INDEX IF NOT EXISTS source_path ON source (stored_path);

CREATE VIRTUAL TABLE IF NOT EXISTS source_text USING fts5(
    source_id UNINDEXED,
    label,
    body,
    tokenize = 'unicode61 remove_diacritics 2'
);

CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
"""

#: Columns of ``source`` a caller sees; the bookkeeping ones stay inside.
PUBLIC_COLUMNS = (
    "source_id", "course_id", "course", "origin", "kind", "name", "section",
    "module_name", "modname", "cmid", "stored_path", "url", "format", "medium",
    "pages", "bytes", "sha256", "retrieved_at", "chars", "text_from",
    "unreadable", "relevant", "categories",
)

#: The harvest's name for where a file was found -> the word an answer uses.
FILE_KINDS = {
    "contents": "file",
    "assign-intro": "assignment attachment",
    "forum": "forum attachment",
    "lesson": "lesson file",
}

#: Search weights per FTS column (source_id, label, body): a hit in a title or
#: section name says more about a document than one in its body.
_BM25 = "bm25(source_text, 0.0, 4.0, 1.0)"

#: Words shorter than this are matched exactly; longer ones also as a prefix,
#: so "Prüfung" finds "Prüfungen" and "exam" finds "exams".
_PREFIX_MIN = 4

_WORD = re.compile(r"\w+", re.UNICODE)
_PHRASE = re.compile(r'"([^"]+)"')


class SourceIndex:
    """Read and maintain one corpus's search index."""

    def __init__(self, path: str | Path, *, corpus_root: str | Path | None = None) -> None:
        """Open the index at ``path``, creating it if needed.

        ``corpus_root`` is where :meth:`refresh` reads the manifest from; it
        defaults to the directory the index sits in.
        """
        self.path = Path(path)
        self.corpus_root = Path(corpus_root) if corpus_root else self.path.parent
        self.path.parent.mkdir(parents=True, exist_ok=True)
        #: One refresh at a time per process; SQLite's own lock covers others.
        self._refresh_lock = threading.Lock()
        self._init_schema()

    @classmethod
    def for_corpus(cls, root: str | Path) -> "SourceIndex":
        """Open the index that belongs to the corpus at ``root``."""
        root = Path(root).expanduser().resolve()
        return cls(root / INDEX_FILENAME, corpus_root=root)

    def __repr__(self) -> str:
        """Describe the index and its file."""
        return f"SourceIndex(path={str(self.path)!r})"

    # -- connection --------------------------------------------------------

    def connect(self) -> sqlite3.Connection:
        """Return a row-factory connection in WAL mode.

        A generous timeout, because the sync may be refreshing while an AI app
        reads, or the other way round.
        """
        conn = sqlite3.connect(self.path, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

    def _init_schema(self) -> None:
        """Create the tables, or rebuild them when their version is stale."""
        with self.connect() as conn:
            conn.executescript(SCHEMA)
            version = conn.execute(
                "SELECT value FROM meta WHERE key = 'schema_version'"
            ).fetchone()
            if version and int(version["value"]) == INDEX_SCHEMA_VERSION:
                return
            if version:
                log.info("index schema %s is stale -- rebuilding", version["value"])
                conn.executescript(
                    "DROP TABLE source; DROP TABLE source_text; DELETE FROM meta;"
                )
                conn.executescript(SCHEMA)
            conn.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES ('schema_version', ?)",
                (str(INDEX_SCHEMA_VERSION),),
            )

    def _meta(self, conn: sqlite3.Connection, key: str) -> str | None:
        """Read one bookkeeping value."""
        row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else None

    # -- keeping it current --------------------------------------------------

    def _inputs(self) -> dict[str, float | None]:
        """Modification times of the reports the index is built from."""
        out: dict[str, float | None] = {}
        for name in (MANIFEST_FILENAME, SCREENING_FILENAME):
            try:
                out[name] = (self.corpus_root / name).stat().st_mtime
            except OSError:
                out[name] = None
        return out

    def is_stale(self) -> bool:
        """True when the manifest or the screening report changed since the
        last refresh, or there never was one."""
        inputs = self._inputs()
        if inputs[MANIFEST_FILENAME] is None:
            return False  # nothing harvested: nothing to index
        with self.connect() as conn:
            seen = self._meta(conn, "inputs")
        return seen != json.dumps(inputs, sort_keys=True)

    def refresh(self) -> dict[str, int]:
        """Bring the index in line with the corpus. Returns what changed.

        An item is re-read only when the key its text was made from changed;
        everything else only has its metadata rewritten. Items the manifest no
        longer lists are removed.
        """
        with self._refresh_lock:
            return self._refresh()

    def _refresh(self) -> dict[str, int]:
        """The body of :meth:`refresh`, under its lock."""
        started = time.monotonic()
        inputs = self._inputs()
        manifest_path = self.corpus_root / MANIFEST_FILENAME
        try:
            manifest = ensure_source_ids(json.loads(manifest_path.read_text(encoding="utf-8")))
        except (OSError, ValueError) as exc:
            log.warning("no index refresh: cannot read %s (%s)", manifest_path, exc)
            return {"indexed": 0, "updated": 0, "removed": 0, "total": 0}
        verdicts = self._verdicts()

        with self.connect() as conn:
            known = {
                row["source_id"]: row["content_key"]
                for row in conn.execute("SELECT source_id, content_key FROM source")
            }
            present: set[str] = set()
            indexed = updated = 0
            for course_id, course, origin, item in _items(manifest):
                verdict = verdicts.get(item["source_id"]) or verdicts.get(
                    str(item.get("stored_path") or "")
                ) or {}
                key = _content_key(origin, item, verdict)
                present.add(item["source_id"])
                row = self._row(course_id, course, origin, item, verdict, key)
                if known.get(item["source_id"]) == key:
                    self._write_metadata(conn, row)
                    updated += 1
                    continue
                text, extra = self._text(origin, item, verdict)
                row.update(extra, chars=len(text))
                self._write(conn, row, text)
                indexed += 1

            removed = [sid for sid in known if sid not in present]
            for sid in removed:
                conn.execute("DELETE FROM source WHERE source_id = ?", (sid,))
                conn.execute("DELETE FROM source_text WHERE source_id = ?", (sid,))
            conn.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES ('inputs', ?)",
                (json.dumps(inputs, sort_keys=True),),
            )
            conn.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES ('refreshed_at', ?)",
                (str(int(time.time())),),
            )

        stats = {
            "indexed": indexed,
            "updated": updated,
            "removed": len(removed),
            "total": len(present),
        }
        log.info(
            "index refreshed in %.1fs: %d read, %d unchanged, %d removed, %d total",
            time.monotonic() - started, indexed, updated, len(removed), len(present),
        )
        return stats

    def _verdicts(self) -> dict[str, dict[str, Any]]:
        """Pass 1's verdicts, by source id and by stored path."""
        try:
            report = json.loads(
                (self.corpus_root / SCREENING_FILENAME).read_text(encoding="utf-8")
            )
        except (OSError, ValueError):
            return {}
        out: dict[str, dict[str, Any]] = {}
        for verdict in report.get("verdicts") or []:
            for key in (verdict.get("source_id"), verdict.get("stored_path")):
                if key:
                    out[str(key)] = verdict
        return out

    @staticmethod
    def _row(
        course_id: int,
        course: str,
        origin: str,
        item: dict[str, Any],
        verdict: dict[str, Any],
        key: str,
    ) -> dict[str, Any]:
        """The metadata columns of one item; text-derived ones are filled later."""
        name = item.get("name") or item.get("filename") or item.get("module_name") or ""
        relevant = verdict.get("relevant")
        return {
            "source_id": item["source_id"],
            "course_id": course_id,
            "course": course,
            "origin": origin,
            "kind": item.get("kind") if origin == "text" else (
                "link" if origin == "link"
                else FILE_KINDS.get(str(item.get("source")), "file")
            ),
            "name": str(name).strip() or "(unnamed)",
            "section": item.get("section"),
            "module_name": item.get("module_name"),
            "modname": item.get("modname"),
            "cmid": item.get("cmid"),
            "stored_path": item.get("stored_path"),
            "url": item.get("url") or item.get("module_url") or item.get("fileurl"),
            "bytes": item.get("bytes"),
            "sha256": item.get("sha256"),
            "retrieved_at": item.get("retrieved_at"),
            "relevant": None if relevant is None else int(bool(relevant)),
            "categories": json.dumps(verdict.get("categories") or []),
            "content_key": key,
            "indexed_at": int(time.time()),
        }

    def _text(
        self, origin: str, item: dict[str, Any], verdict: dict[str, Any]
    ) -> tuple[str, dict[str, Any]]:
        """Read an item's words. Returns the text and the columns it decides."""
        if origin == "link":
            parts = [item.get("name"), item.get("url"), visible_text(str(item.get("intro") or ""))]
            text = "\n".join(str(p) for p in parts if p)
            return text, {"medium": "link", "text_from": "metadata", "unreadable": None,
                          "format": None, "pages": None}
        stored = item.get("stored_path")
        if not stored:
            return "", {"medium": "none", "text_from": None, "format": None, "pages": None,
                        "unreadable": item.get("skipped") or "not downloaded"}
        path = self.corpus_root / stored
        if not path.is_file():
            return "", {"medium": "none", "text_from": None, "format": None, "pages": None,
                        "unreadable": "file missing from corpus"}
        if origin == "text":
            text = visible_text(path.read_text(encoding="utf-8", errors="replace"))
            return text, {"medium": "text", "text_from": "content", "unreadable": None,
                          "format": ".html", "pages": None}

        suffix = file_suffix(path, filename=item.get("filename"), mimetype=item.get("mimetype"))
        base = {"format": suffix or None, "pages": None}
        transcript = str(verdict.get("transcript") or "").strip()
        try:
            if suffix == ".pdf":
                text, pages = pdf_text(path)
                base["pages"] = pages
                if pages and len(text.strip()) / pages >= MIN_CHARS_PER_PAGE:
                    return text, {**base, "medium": "pdf", "text_from": "content",
                                  "unreadable": None}
                if transcript:
                    return transcript, {**base, "medium": "scan", "text_from": "transcript",
                                        "unreadable": None}
                return text, {**base, "medium": "scan", "text_from": "content",
                              "unreadable": None if text.strip()
                              else "scanned PDF, not transcribed yet"}
            if suffix in IMAGE_SUFFIXES:
                if transcript:
                    return transcript, {**base, "medium": "image", "text_from": "transcript",
                                        "unreadable": None}
                return "", {**base, "medium": "image", "text_from": None,
                            "unreadable": "image, not transcribed yet"}
            if suffix in INERT_SUFFIXES:
                return "", {**base, "medium": "none", "text_from": None,
                            "unreadable": f"no text in this format ({suffix})"}
            if suffix in NEEDS_CONVERSION_SUFFIXES:
                return "", {**base, "medium": "none", "text_from": None,
                            "unreadable": f"cannot open this format yet ({suffix})"}
            if suffix in TEXT_SUFFIXES:
                text = plain_text(path, suffix)
            elif suffix in OFFICE_SUFFIXES:
                text = office_text(path, suffix)
            elif suffix in ARCHIVE_SUFFIXES:
                text = archive_text(path)
            else:
                return "", {**base, "medium": "none", "text_from": None,
                            "unreadable": f"unknown format ({suffix or 'no extension'})"}
        except Exception as exc:  # broken PDF, bad zip, odd XML: record, never stop
            log.warning("could not read %s: %s", stored, exc)
            return "", {**base, "medium": "none", "text_from": None,
                        "unreadable": f"could not read: {exc}"}
        return text, {**base, "medium": "text", "text_from": "content",
                      "unreadable": None if text.strip() else "no text in it"}

    @staticmethod
    def _label(row: dict[str, Any]) -> str:
        """What the ``label`` column searches: everything that names the item."""
        parts = (row.get("name"), row.get("module_name"), row.get("section"), row.get("kind"))
        return " | ".join(str(p) for p in parts if p)

    def _write(self, conn: sqlite3.Connection, row: dict[str, Any], text: str) -> None:
        """Insert or replace one item and its text."""
        columns = ", ".join(row)
        conn.execute(
            f"INSERT OR REPLACE INTO source ({columns}) VALUES "
            f"({', '.join('?' for _ in row)})",
            tuple(row.values()),
        )
        conn.execute("DELETE FROM source_text WHERE source_id = ?", (row["source_id"],))
        conn.execute(
            "INSERT INTO source_text (source_id, label, body) VALUES (?, ?, ?)",
            (row["source_id"], self._label(row), text),
        )

    def _write_metadata(self, conn: sqlite3.Connection, row: dict[str, Any]) -> None:
        """Update an unchanged item's metadata; its text stays as it is.

        A renamed module or a new screening verdict changes these without
        changing a byte of the document.
        """
        keep = {k: v for k, v in row.items() if k not in {"content_key", "indexed_at"}}
        assignments = ", ".join(f"{k} = ?" for k in keep if k != "source_id")
        conn.execute(
            f"UPDATE source SET {assignments} WHERE source_id = ?",
            (*[v for k, v in keep.items() if k != "source_id"], row["source_id"]),
        )
        conn.execute(
            "UPDATE source_text SET label = ? WHERE source_id = ?",
            (self._label(row), row["source_id"]),
        )

    # -- reading -----------------------------------------------------------

    def search(
        self,
        query: str,
        *,
        course_ids: Iterable[int] | None = None,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        """Find the items that best match ``query``, best first.

        Results come in tiers, each filling what the one before left: every
        word exactly, then every word or a longer form of it ("exam" finding
        "exams", "Prüfung" finding "Prüfungen"), then any of the words.
        Accents are ignored, and a ``"quoted phrase"`` must appear as written.
        """
        tiers = _fts_queries(query)
        if not tiers:
            return []
        courses = [int(c) for c in course_ids] if course_ids else None
        results: list[dict[str, Any]] = []
        seen: set[str] = set()
        for fts, label in tiers:
            if len(results) >= limit:
                break
            for row in self._match(fts, courses, limit - len(results), exclude=seen):
                seen.add(row["source_id"])
                row["matched"] = label
                results.append(row)
        return results

    def _match(
        self,
        fts: str,
        courses: list[int] | None,
        limit: int,
        *,
        exclude: set[str],
    ) -> list[dict[str, Any]]:
        """Run one FTS query and return rows with a snippet and match offset."""
        where = ["source_text MATCH ?"]
        args: list[Any] = [fts]
        if courses:
            where.append(f"s.course_id IN ({', '.join('?' for _ in courses)})")
            args.extend(courses)
        if exclude:
            where.append(f"s.source_id NOT IN ({', '.join('?' for _ in exclude)})")
            args.extend(exclude)
        columns = ", ".join(f"s.{c}" for c in PUBLIC_COLUMNS)
        sql = (
            f"SELECT {columns}, {_BM25} AS score, "
            "snippet(source_text, 2, '**', '**', ' … ', 40) AS snippet, "
            "source_text.body AS body "
            "FROM source_text JOIN source s ON s.source_id = source_text.source_id "
            f"WHERE {' AND '.join(where)} ORDER BY score LIMIT ?"
        )
        args.append(limit)
        with self.connect() as conn:
            try:
                rows = conn.execute(sql, args).fetchall()
            except sqlite3.OperationalError as exc:  # a query FTS cannot parse
                log.warning("search %r failed: %s", fts, exc)
                return []
        out = []
        for row in rows:
            item = _public(row)
            item["score"] = round(-row["score"], 3)
            item["snippet"] = row["snippet"]
            item["match_offset"] = _first_hit(row["body"] or "", row["snippet"] or "")
            out.append(item)
        return out

    def get(self, source_id: str, *, with_text: bool = True) -> dict[str, Any] | None:
        """Return one item, by source id or -- for older citations -- stored path."""
        columns = ", ".join(f"s.{c}" for c in PUBLIC_COLUMNS)
        body = ", t.body AS body" if with_text else ""
        with self.connect() as conn:
            row = conn.execute(
                f"SELECT {columns}{body} FROM source s "
                "LEFT JOIN source_text t ON t.source_id = s.source_id "
                "WHERE s.source_id = ? OR s.stored_path = ? LIMIT 1",
                (source_id, source_id),
            ).fetchone()
        if row is None:
            return None
        item = _public(row)
        if with_text:
            item["text"] = row["body"] or ""
        return item

    def sources(
        self,
        *,
        course_ids: Iterable[int] | None = None,
        relevant_only: bool = False,
    ) -> list[dict[str, Any]]:
        """List items without their text, in course and section order."""
        where, args = [], []
        courses = [int(c) for c in course_ids] if course_ids else None
        if courses:
            where.append(f"course_id IN ({', '.join('?' for _ in courses)})")
            args.extend(courses)
        if relevant_only:
            where.append("relevant = 1")
        clause = f"WHERE {' AND '.join(where)}" if where else ""
        with self.connect() as conn:
            rows = conn.execute(
                f"SELECT {', '.join(PUBLIC_COLUMNS)} FROM source {clause} "
                "ORDER BY course_id, origin DESC, section, stored_path, name",
                args,
            ).fetchall()
        return [_public(row) for row in rows]

    def stats(self) -> dict[str, Any]:
        """Counts per medium and per reason for having no text."""
        with self.connect() as conn:
            media = {
                r["medium"]: r["n"]
                for r in conn.execute("SELECT medium, COUNT(*) n FROM source GROUP BY medium")
            }
            searchable = conn.execute(
                "SELECT COUNT(*) n FROM source WHERE chars > 0"
            ).fetchone()["n"]
            gaps = {
                r["unreadable"]: r["n"]
                for r in conn.execute(
                    "SELECT unreadable, COUNT(*) n FROM source "
                    "WHERE unreadable IS NOT NULL GROUP BY unreadable"
                )
            }
            refreshed = self._meta(conn, "refreshed_at")
        return {
            "items": sum(media.values()),
            "searchable": searchable,
            "by_medium": media,
            "without_text": gaps,
            "refreshed_at": int(refreshed) if refreshed else None,
        }


# ----------------------------------------------------------------------
# Helpers
# ----------------------------------------------------------------------


def _items(manifest: dict[str, Any]):
    """Yield ``(course_id, shortname, origin, item)`` for every manifest item."""
    for course in manifest.get("courses") or []:
        course_id = int(course.get("course_id") or 0)
        shortname = str(course.get("shortname") or "")
        for key, origin in (("texts", "text"), ("files", "file"), ("links", "link")):
            for item in course.get(key) or []:
                yield course_id, shortname, origin, item


def _content_key(origin: str, item: dict[str, Any], verdict: dict[str, Any]) -> str:
    """What an item's text is made from. Equal keys mean equal text."""
    if origin == "link":
        raw = f"{item.get('name')}|{item.get('url')}|{item.get('intro')}"
    else:
        transcript = str(verdict.get("transcript") or "")
        raw = (
            f"{item.get('sha256')}|{item.get('stored_path')}|{item.get('skipped')}|"
            f"{hashlib.sha1(transcript.encode('utf-8')).hexdigest() if transcript else ''}"
        )
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def _public(row: sqlite3.Row) -> dict[str, Any]:
    """A row as a dict of its public columns, categories decoded."""
    item = {key: row[key] for key in PUBLIC_COLUMNS}
    try:
        item["categories"] = json.loads(item["categories"] or "[]")
    except ValueError:
        item["categories"] = []
    if item["relevant"] is not None:
        item["relevant"] = bool(item["relevant"])
    return item


def _fts_queries(query: str) -> list[tuple[str, str]]:
    """Turn free text into the FTS5 queries :meth:`SourceIndex.search` tries.

    Returns ``(query, label)`` pairs, strictest first, without repeats. Every
    term is quoted, so punctuation and FTS operators in the input are words,
    not syntax.
    """
    phrases = ['"' + p.strip().replace('"', "") + '"'
               for p in _PHRASE.findall(query) if p.strip()]
    words = _WORD.findall(_PHRASE.sub(" ", query))
    exact = phrases + ['"' + w + '"' for w in words]
    prefixed = phrases + [
        '"' + w + '"' + ("*" if len(w) >= _PREFIX_MIN else "") for w in words
    ]
    if not exact:
        return []
    tiers = [
        (" AND ".join(exact), "all words"),
        (" AND ".join(prefixed), "all words, some as part of a longer word"),
        (" OR ".join(prefixed), "some of the words"),
    ]
    out, seen = [], set()
    for fts, label in tiers:
        if fts not in seen:
            seen.add(fts)
            out.append((fts, label))
    return out


def _first_hit(body: str, snippet: str) -> int:
    """Character offset of the snippet's first highlighted word in ``body``.

    Lets a caller open the document where the match is rather than at the
    start. Falls back to 0 when the word cannot be placed.
    """
    match = re.search(r"\*\*(.+?)\*\*", snippet)
    if not match:
        return 0
    position = body.casefold().find(match.group(1).casefold())
    return max(position, 0)
