"""What the MCP tools answer, without anything MCP in it.

Reads the two stores a sync leaves behind and nothing else: the course
database for deadlines, grading and attendance, and the corpus search index
for the documents themselves. Never calls Moodle or a model, so an answer
costs nothing and works offline -- and is only as fresh as the last sync,
which is why every answer says when that was.

The dashboard's own view model does the reshaping (activity status, matching
activities to grading components), so the AI and the dashboard can never
disagree about whether something is open.

Errors a caller can act on are :class:`QueryError` with a message written for
the model reading it.
"""

from __future__ import annotations

import datetime as dt
import re
import time
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from ..app.view_model import _user as account_view
from ..app.view_model import course_view, short_code
from ..config import (
    DEFAULT_CORPUS_ROOT,
    DEFAULT_DB_PATH,
    DEFAULT_TIMEZONE,
    INDEX_FILENAME,
    MANIFEST_FILENAME,
)
from ..extraction.merge import due_timestamp
from ..logs import get_logger
from ..storage.index import SourceIndex
from ..storage.sqlite import CourseStore

log = get_logger("mcp.data")

#: Characters ``read_document`` returns per call unless asked otherwise: about
#: 4k tokens, enough for a syllabus section without flooding the context.
DEFAULT_READ_CHARS = 16_000
MAX_READ_CHARS = 60_000

#: Pages ``view_document`` renders per call. Each one is an image the model
#: pays for.
MAX_VIEW_PAGES = 5

#: Longest side of a rendered page or image, in pixels.
VIEW_MAX_PIXELS = 1600

#: How far back an open, unsubmitted deadline still counts as "overdue".
OVERDUE_DAYS = 30

#: Activity type -> the word an answer uses for it.
TYPE_WORDS = {"quiz": "quiz", "assign": "assignment", "workshop": "workshop",
              "lesson": "lesson"}


class QueryError(ValueError):
    """A request that cannot be answered as asked, and why."""


class ModboardData:
    """Answer questions about the stored courses and their documents."""

    def __init__(
        self,
        db_path: str | Path = DEFAULT_DB_PATH,
        corpus_root: str | Path | None = DEFAULT_CORPUS_ROOT,
        *,
        timezone: str = DEFAULT_TIMEZONE,
    ) -> None:
        """Bind to a database and a corpus. Neither has to exist yet."""
        self.db_path = Path(db_path)
        self.corpus_root = Path(corpus_root).expanduser().resolve() if corpus_root else None
        self.tz = ZoneInfo(timezone)
        self._index: SourceIndex | None = None
        #: Source id *and* stored path -> (source id, name), built once per
        #: index refresh; see :meth:`_provenance`.
        self._names: dict[str, tuple[str, str]] | None = None

    # -- the stores ----------------------------------------------------------

    def _store(self) -> CourseStore:
        """The course database, opened for reading; never dropped from here."""
        if not self.db_path.exists():
            raise QueryError(
                "Modboard has no data yet. Open Modboard and run a sync first; "
                "it pulls the starred Moodle courses."
            )
        return CourseStore(self.db_path, fresh=False)

    def index(self) -> SourceIndex:
        """The search index, brought up to date first if the corpus changed.

        The sync refreshes it; this covers a corpus harvested by an older
        version or from the command line, which never had one.
        """
        if self.corpus_root is None or not (self.corpus_root / MANIFEST_FILENAME).exists():
            raise QueryError(
                "No course documents have been downloaded yet. Run a sync in "
                "Modboard; it downloads every page and file of the starred courses."
            )
        if self._index is None:
            self._index = SourceIndex(
                self.corpus_root / INDEX_FILENAME, corpus_root=self.corpus_root
            )
        if self._index.is_stale():
            log.info("search index is stale -- refreshing before answering")
            self._index.refresh()
            self._names = None
        return self._index

    def _source_names(self) -> dict[str, tuple[str, str]]:
        """Every citation key the index can resolve, to ``(source_id, name)``."""
        if self._names is None:
            names: dict[str, tuple[str, str]] = {}
            try:
                for row in self.index().sources():
                    names[row["source_id"]] = (row["source_id"], row["name"])
                    if row.get("stored_path"):
                        names[row["stored_path"]] = (row["source_id"], row["name"])
            except QueryError:
                pass
            self._names = names
        return self._names

    def _provenance(self, entry: dict[str, Any]) -> dict[str, Any]:
        """Where a fact came from: Moodle itself, or a document a model read.

        A record from before source ids cites a stored path; it is answered
        with the id and name the index knows that path by, so the model can
        open it with ``read_document`` either way.
        """
        origin = entry.get("origin") or "moodle"
        if origin == "moodle" and not entry.get("source"):
            return {"origin": "moodle"}
        cited = str(entry.get("source") or "")
        source_id, name = self._source_names().get(cited, (cited or None, None))
        return {
            "origin": origin,
            "confidence": entry.get("confidence"),
            "source_id": source_id,
            "source_name": entry.get("source_name") or name,
        }

    def _activity(self, item: dict[str, Any]) -> dict[str, Any]:
        """One activity, for an answer."""
        return {
            "name": item["name"],
            "what": TYPE_WORDS.get(item["activity_type"], item["activity_type"]),
            "due_date": item.get("due"),
            "due_time": item.get("due_time"),
            "status": item["status"],
            "points": item.get("points"),
            "grade_max": item.get("grade_max"),
            "description": item.get("description") or None,
            "url": item.get("url"),
            "provenance": self._provenance(item),
        }

    def _documents(self) -> list[dict[str, Any]]:
        """Every stored course document, by course name."""
        store = self._store()
        documents = [store.load(row["course_id"]) for row in store.courses()]
        if not any(documents):
            raise QueryError(
                "Modboard's database holds no courses. Either no sync has "
                "finished yet, or no course is starred in Moodle."
            )
        return [d for d in documents if d]

    def _views(self, documents: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """The dashboard's view of each course, manual marks included."""
        store = self._store()
        return [course_view(d, store.manual_status(d["course_id"])) for d in documents]

    # -- naming courses ----------------------------------------------------

    def match_courses(self, query: Any) -> list[dict[str, Any]]:
        """Every stored course ``query`` names: an id, a shortname, a code or
        part of the full name. ``None`` or empty names them all."""
        documents = self._documents()
        text = str(query or "").strip()
        if not text:
            return documents
        if text.isdigit():
            found = [d for d in documents if int(d["course_id"]) == int(text)]
            if found:
                return found
        needle = _fold(text)

        def names(doc: dict[str, Any]) -> list[str]:
            general = doc.get("general") or {}
            shortname = str(general.get("shortname") or "")
            return [shortname, short_code(shortname), str(general.get("name") or "")]

        exact = [d for d in documents if any(_fold(n) == needle for n in names(d))]
        if exact:
            return exact
        # Where a word starts first, so "DS" means the DS courses and not
        # every course with "Methods" in its name.
        starts = re.compile(r"(?<![^\W_])" + re.escape(needle))
        found = [d for d in documents if any(starts.search(_fold(n)) for n in names(d))]
        return found or [d for d in documents if any(needle in _fold(n) for n in names(d))]

    def one_course(self, query: Any) -> dict[str, Any]:
        """The single course ``query`` names, or a :class:`QueryError` saying
        which ones it could have meant."""
        found = self.match_courses(query)
        if len(found) == 1:
            return found[0]
        available = ", ".join(_label(d) for d in self._documents())
        if not found:
            raise QueryError(f"No course matches {query!r}. Courses: {available}.")
        raise QueryError(
            f"{query!r} matches {len(found)} courses: "
            + ", ".join(_label(d) for d in found)
            + ". Name one of them."
        )

    def _course_ids(self, query: Any) -> list[int] | None:
        """Course ids for a filter; ``None`` when no filter was given."""
        if not str(query or "").strip():
            return None
        found = self.match_courses(query)
        if not found:
            available = ", ".join(_label(d) for d in self._documents())
            raise QueryError(f"No course matches {query!r}. Courses: {available}.")
        return [int(d["course_id"]) for d in found]

    # -- freshness ---------------------------------------------------------

    def _when(self, timestamp: Any) -> str | None:
        """A unix time as local ISO date and time."""
        if not isinstance(timestamp, (int, float)) or not timestamp:
            return None
        return dt.datetime.fromtimestamp(timestamp, self.tz).isoformat(timespec="minutes")

    def as_of(self, documents: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        """When the data was synced, so an answer can say how old it is."""
        documents = documents if documents is not None else self._documents()
        fetched = [d.get("fetched_at") for d in documents if d.get("fetched_at")]
        extracted = [
            (d.get("sync") or {}).get("extracted_at") for d in documents
            if (d.get("sync") or {}).get("extracted_at")
        ]
        latest = max(fetched) if fetched else None
        return {
            "synced_at": self._when(latest),
            "synced_days_ago": round((time.time() - latest) / 86_400, 1) if latest else None,
            "documents_read_at": self._when(max(extracted)) if extracted else None,
            "today": dt.datetime.now(self.tz).date().isoformat(),
            "timezone": str(self.tz),
        }

    # -- courses -----------------------------------------------------------

    def list_courses(self) -> dict[str, Any]:
        """Every starred course with its headline facts."""
        documents = self._documents()
        views = self._views(documents)
        counts = self._document_counts()
        student = account_view(self._store())
        today = dt.datetime.now(self.tz).date().isoformat()
        courses = []
        for view in sorted(views, key=lambda v: v["name"]):
            activities = _all_activities(view)
            open_items = [a for a in activities if a["status"] == "open"]
            upcoming = sorted(
                (a for a in open_items if a.get("due") and a["due"] >= today),
                key=lambda a: (a["due"], a.get("due_time") or ""),
            )
            courses.append({
                "course_id": view["course_id"],
                "shortname": view["id"],
                "name": view["name"],
                "lecturers": view["lecturers"],
                "credits": view["ects"],
                "term": view["term"],
                "start_date": view["start_date"],
                "end_date": view["end_date"],
                "url": view["url"],
                "activities": len(activities),
                "open_activities": len(open_items),
                "next_deadline": (
                    {"name": upcoming[0]["name"], "date": upcoming[0]["due"],
                     "time": upcoming[0].get("due_time")}
                    if upcoming else None
                ),
                "grading_known": bool(view["grading"]),
                "has_notes": bool(view.get("notes")),
                "documents": counts.get(int(view["course_id"])),
            })
        return {
            "as_of": self.as_of(documents),
            "student": {"name": student["name"], "site": student["organisation"]},
            "courses": courses,
        }

    def _document_counts(self) -> dict[int, int]:
        """Harvested items per course, or nothing when there is no corpus."""
        try:
            rows = self.index().sources()
        except QueryError:
            return {}
        counts: dict[int, int] = {}
        for row in rows:
            counts[int(row["course_id"])] = counts.get(int(row["course_id"]), 0) + 1
        return counts

    def get_course(self, course: Any) -> dict[str, Any]:
        """One course in full: grading, activities, attendance, notes."""
        document = self.one_course(course)
        view = self._views([document])[0]
        grading = [
            {
                "component": c["name"],
                "type": c["type"],
                "weight_percent": c["weight"],
                "rule": c["rule"] or None,
                "provenance": self._provenance(c),
                "activities": [self._activity(a) for a in c["items"]],
                "progress": {
                    "activities": c["items_total"],
                    "graded": c["items_graded"],
                    "submitted_or_done": c["items_submitted"],
                },
            }
            for c in view["grading"]
        ]
        relevant = []
        try:
            relevant = [
                {"source_id": s["source_id"], "name": s["name"], "section": s["section"],
                 "categories": s["categories"]}
                for s in self.index().sources(course_ids=[document["course_id"]],
                                              relevant_only=True)
            ]
        except QueryError:
            pass
        return {
            "as_of": self.as_of([document]),
            "course_id": view["course_id"],
            "shortname": view["id"],
            "name": view["name"],
            "lecturers": view["lecturers"],
            "credits": view["ects"],
            "category": view["category"],
            "term": view["term"],
            "start_date": view["start_date"],
            "end_date": view["end_date"],
            "url": view["url"],
            "grading": grading,
            "grading_weights_total": view["weighted_total"],
            "share_of_grade_handed_in_percent": view["handed_in_percent"],
            "activities_not_in_grading": [self._activity(a) for a in view["unmatched"]],
            "mandatory_onsite": [
                {"date": o["date"], "time": o["time"], "name": o["name"],
                 "description": o["description"] or None, "provenance": self._provenance(o)}
                for o in view["onsite"]
            ],
            "notes_from_documents": view.get("notes"),
            "documents_about_course_organisation": relevant,
        }

    # -- deadlines ---------------------------------------------------------

    def upcoming(
        self,
        *,
        days: int = 14,
        course: Any = None,
        include_done: bool = False,
        include_onsite: bool = True,
    ) -> dict[str, Any]:
        """Deadlines and on-site dates in the next ``days``, plus what is
        overdue and still open."""
        if days < 0:
            raise QueryError("days must be 0 or more.")
        wanted = self._course_ids(course)
        documents = [d for d in self._documents()
                     if wanted is None or int(d["course_id"]) in wanted]
        now = time.time()
        horizon = now + days * 86_400
        overdue_from = now - OVERDUE_DAYS * 86_400
        upcoming, overdue = [], []

        for view in self._views(documents):
            components = {
                id(item): component
                for component in view["grading"] for item in component["items"]
            }
            for item in _all_activities(view):
                due_at = item.get("due_at") or due_timestamp(item.get("due"), item.get("due_time"))
                if not due_at:
                    continue
                component = components.get(id(item))
                entry = {
                    **self._dated(due_at, item.get("due_time")),
                    "course": view["id"],
                    "course_name": view["name"],
                    "what": TYPE_WORDS.get(item["activity_type"], item["activity_type"]),
                    "name": item["name"],
                    "status": item["status"],
                    "counts_toward": (
                        {"component": component["name"], "weight_percent": component["weight"]}
                        if component else None
                    ),
                    "url": item.get("url"),
                    "provenance": self._provenance(item),
                }
                if now <= due_at <= horizon and (include_done or item["status"] == "open"):
                    upcoming.append((due_at, entry))
                elif overdue_from <= due_at < now and item["status"] == "open":
                    overdue.append((due_at, entry))

            if include_onsite:
                for onsite in view["onsite"]:
                    starts = due_timestamp(onsite["date"], onsite["time"] or "00:00")
                    if starts is None or not (now - 86_400 < starts <= horizon):
                        continue
                    upcoming.append((starts, {
                        **self._dated(starts, onsite["time"]),
                        "course": view["id"],
                        "course_name": view["name"],
                        "what": "mandatory on-site session",
                        "name": onsite["name"],
                        "status": None,
                        "description": onsite["description"] or None,
                        "provenance": self._provenance(onsite),
                    }))

        return {
            "as_of": self.as_of(documents),
            "window_days": days,
            "upcoming": [e for _, e in sorted(upcoming, key=lambda p: p[0])],
            "overdue_and_open": [e for _, e in sorted(overdue, key=lambda p: p[0])],
            "note": (
                "Status: open = nothing handed in through Moodle; submitted; graded; "
                "done = the student marked it done in Modboard. Items with "
                "provenance.origin 'extracted' were read from course documents and "
                "Moodle cannot know whether they were handed in."
            ),
        }

    def _dated(self, timestamp: float, time_of_day: Any) -> dict[str, Any]:
        """Date fields for one dated entry."""
        moment = dt.datetime.fromtimestamp(timestamp, self.tz)
        today = dt.datetime.now(self.tz).date()
        return {
            "date": moment.date().isoformat(),
            "weekday": moment.strftime("%A"),
            "time": time_of_day or None,
            "days_left": (moment.date() - today).days,
        }

    # -- documents ---------------------------------------------------------

    def search(self, query: str, *, course: Any = None, limit: int = 8) -> dict[str, Any]:
        """Search every harvested text, file and link."""
        if not str(query or "").strip():
            raise QueryError("Give some words to search for.")
        limit = max(1, min(int(limit), 25))
        course_ids = self._course_ids(course)
        index = self.index()
        hits = index.search(query, course_ids=course_ids, limit=limit)
        return {
            "query": query,
            "results": [
                {
                    "source_id": h["source_id"],
                    "course": h["course"],
                    "name": h["name"],
                    "section": h["section"],
                    "kind": h["kind"],
                    "format": h["format"] or h["medium"],
                    "pages": h["pages"],
                    "snippet": h["snippet"],
                    "match_offset": h["match_offset"],
                    "matched": h["matched"],
                    "about_course_organisation": h["relevant"],
                    "text_from": h["text_from"],
                }
                for h in hits
            ],
            "hint": (
                "Open a result with read_document(source_id, offset=match_offset - 500) "
                "to read around the match, or view_document for images and PDF pages."
                if hits else
                "Nothing matched. Try other words, the other language (courses mix "
                "German and English), or list_documents to browse a course."
            ),
        }

    def list_documents(
        self,
        course: Any,
        *,
        name_contains: str | None = None,
        relevant_only: bool = False,
    ) -> dict[str, Any]:
        """Everything harvested from one course, without the text."""
        document = self.one_course(course)
        rows = self.index().sources(
            course_ids=[document["course_id"]], relevant_only=relevant_only
        )
        if name_contains:
            needle = _fold(name_contains)
            rows = [r for r in rows if needle in _fold(
                " ".join(str(r.get(k) or "") for k in ("name", "module_name", "section"))
            )]
        return {
            "course": _label(document),
            "count": len(rows),
            "documents": [
                {
                    "source_id": r["source_id"],
                    "name": r["name"],
                    "section": r["section"],
                    "module": r["module_name"],
                    "kind": r["kind"],
                    "format": r["format"] or r["medium"],
                    "pages": r["pages"],
                    "chars": r["chars"],
                    "about_course_organisation": r["relevant"],
                    "no_text_because": r["unreadable"],
                    "url": r["url"] if r["origin"] == "link" else None,
                }
                for r in rows
            ],
        }

    def read_document(
        self, source_id: str, *, offset: int = 0, max_chars: int = DEFAULT_READ_CHARS
    ) -> dict[str, Any]:
        """One window of a document's text."""
        row = self._source(source_id)
        text = row.pop("text", "") or ""
        offset = max(0, int(offset))
        max_chars = max(500, min(int(max_chars), MAX_READ_CHARS))
        chunk = text[offset:offset + max_chars]
        end = offset + len(chunk)
        answer: dict[str, Any] = {
            "source_id": row["source_id"],
            "course": row["course"],
            "name": row["name"],
            "section": row["section"],
            "module": row["module_name"],
            "format": row["format"] or row["medium"],
            "pages": row["pages"],
            "moodle_url": row["url"],
            "text_from": row["text_from"],
            "total_chars": len(text),
            "offset": offset,
            "next_offset": end if end < len(text) else None,
            "text": chunk,
        }
        if not text:
            answer["no_text_because"] = row["unreadable"]
            if row["medium"] in {"image", "scan"}:
                answer["hint"] = "Use view_document to look at it."
        elif row["text_from"] == "transcript":
            answer["hint"] = (
                "This text is a model's transcription of an image or scan; "
                "view_document shows the original."
            )
        if row["format"] == ".pdf" or row["medium"] in {"pdf", "scan"}:
            answer["page_breaks"] = "Pages are separated by form feeds (\\f)."
        return answer

    def view_document(self, source_id: str, *, pages: str | None = None) -> tuple[dict[str, Any], list[bytes]]:
        """Render an image or PDF pages as PNGs. Returns a header and images."""
        row = self._source(source_id, with_text=False)
        path = self._path(row)
        is_pdf = row["format"] == ".pdf" or row["medium"] in {"pdf", "scan"}
        if row["medium"] != "image" and not is_pdf:
            raise QueryError(
                f"{row['name']} is not an image or PDF ({row['format'] or row['medium']}); "
                "use read_document for its text."
            )
        import pymupdf  # only this tool renders

        images: list[bytes] = []
        with pymupdf.open(path) as doc:
            count = doc.page_count
            wanted = _page_numbers(pages, count) if is_pdf else [1]
            for number in wanted:
                page = doc[number - 1]
                longest = max(page.rect.width, page.rect.height) or 1
                zoom = min(VIEW_MAX_PIXELS / longest, 2.0 if is_pdf else 1.0)
                images.append(page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom)).tobytes("png"))
        header = {
            "source_id": row["source_id"],
            "course": row["course"],
            "name": row["name"],
            "pages_shown": wanted if is_pdf else None,
            "page_count": count if is_pdf else None,
        }
        return header, images

    def _source(self, source_id: str, *, with_text: bool = True) -> dict[str, Any]:
        """One index row, or a :class:`QueryError` saying how to find one."""
        row = self.index().get(str(source_id or "").strip(), with_text=with_text)
        if row is None:
            raise QueryError(
                f"No document with id {source_id!r}. Ids come from "
                "search_course_material, list_documents or a provenance.source_id."
            )
        return row

    def _path(self, row: dict[str, Any]) -> Path:
        """Where a document's bytes are, checked to be inside the corpus."""
        if not row.get("stored_path") or self.corpus_root is None:
            raise QueryError(f"{row['name']} was not downloaded: {row.get('unreadable')}.")
        path = (self.corpus_root / row["stored_path"]).resolve()
        if self.corpus_root not in path.parents or not path.is_file():
            raise QueryError(f"{row['name']} is missing from the download folder.")
        return path


# ----------------------------------------------------------------------
# Helpers
# ----------------------------------------------------------------------


def _fold(text: Any) -> str:
    """Compare names without case or spacing."""
    return re.sub(r"\s+", " ", str(text or "")).strip().casefold()


def _label(document: dict[str, Any]) -> str:
    """``SHORTNAME (Full name)`` for messages."""
    general = document.get("general") or {}
    return f"{general.get('shortname') or document.get('course_id')} ({general.get('name') or '?'})"


def _all_activities(view: dict[str, Any]) -> list[dict[str, Any]]:
    """Every activity in a course view, matched to a component or not."""
    return [item for c in view["grading"] for item in c["items"]] + list(view["unmatched"])


def _page_numbers(spec: str | None, count: int) -> list[int]:
    """Parse ``"3"``, ``"2-4"`` or ``"1,5,7"`` into 1-based page numbers."""
    if count < 1:
        raise QueryError("The PDF has no pages.")
    if not spec or not str(spec).strip():
        return list(range(1, min(count, MAX_VIEW_PAGES) + 1))
    numbers: list[int] = []
    for part in str(spec).replace(" ", "").split(","):
        if not part:
            continue
        match = re.fullmatch(r"(\d+)(?:-(\d+))?", part)
        if not match:
            raise QueryError(f"Cannot read the page range {spec!r}; use e.g. '3', '2-4' or '1,5'.")
        start, end = int(match.group(1)), int(match.group(2) or match.group(1))
        numbers.extend(range(min(start, end), max(start, end) + 1))
    numbers = [n for n in dict.fromkeys(numbers) if 1 <= n <= count]
    if not numbers:
        raise QueryError(f"The PDF has {count} pages; none of {spec!r} exist.")
    if len(numbers) > MAX_VIEW_PAGES:
        raise QueryError(
            f"At most {MAX_VIEW_PAGES} pages per call; ask for e.g. "
            f"'{numbers[0]}-{numbers[0] + MAX_VIEW_PAGES - 1}'."
        )
    return numbers
