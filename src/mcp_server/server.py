"""Modboard as an MCP server: a user's own AI app asks about their courses.

    python app.py mcp            # what an AI app runs, over stdio
    python app.py mcp-config     # prints the config entry to paste into one

Registering it with Claude Desktop and Claude Code is :mod:`.connect`'s job.

The AI app starts this process itself and talks to it over stdin/stdout, so
the dashboard does not need to be running and nothing listens on a port. It
answers from what the last sync stored (see :mod:`.data`) and changes nothing:
every tool is read-only.

Tools are thin: each one calls :class:`ModboardData` and turns its
:class:`QueryError` into an MCP tool error, whose message the model sees.
"""

from __future__ import annotations

import functools
import json
from pathlib import Path
from typing import Any, Callable

from mcp.server.mcpserver import Image, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import ToolAnnotations

from ..config import DEFAULT_CORPUS_ROOT, DEFAULT_DB_PATH
from ..logs import get_logger
from .connect import SERVER_NAME
from .data import DEFAULT_READ_CHARS, ModboardData, QueryError

log = get_logger("mcp")


INSTRUCTIONS = """\
Modboard holds a university student's Moodle courses (the ones they starred): \
deadlines, quizzes and assignments with their submission status, how each \
module is graded, mandatory on-site sessions, and every page, PDF, notebook, \
slide deck, image and file the courses contain.

How to use it:
- Start with list_courses to see which courses exist. A `course` argument \
accepts the shortname, its code, the course id or part of the name.
- Deadlines: upcoming_deadlines. Grading, attendance and what a course \
requires: get_course.
- Anything in the course material: search_course_material, then \
read_document on a result's source_id (start near match_offset). Use \
view_document to look at an image or PDF pages. Courses mix German and \
English, so search in both when a search finds little.

Rules for answering:
- Everything is as of the last sync (`as_of.synced_at`). When it is days old, \
say so: a deadline may have moved since.
- Facts with provenance.origin "extracted" were read from course documents by \
a model, not reported by Moodle. Cite the document (source_name) and flag \
confidence below "high" as worth checking.
- Moodle cannot see hand-ins made elsewhere: "open" means nothing was \
submitted through Moodle, not necessarily that the work is not done.
- When documents contradict each other, get_course's notes_from_documents \
says so; mention it rather than picking one silently."""

READ_ONLY = ToolAnnotations(read_only_hint=True, open_world_hint=False)


def _answers(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Turn a :class:`QueryError` into a tool error the model can read.

    Anything else is a bug: it is logged with its traceback, and the model
    gets a short message instead of the internals.
    """
    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return fn(*args, **kwargs)
        except QueryError as exc:
            raise ToolError(str(exc)) from exc
        except ToolError:
            raise
        except Exception as exc:
            log.exception("tool %s failed", fn.__name__)
            raise ToolError(
                f"Modboard failed to answer ({type(exc).__name__}). Details are "
                "in Modboard's log folder."
            ) from exc
    return wrapper


def build_server(data: ModboardData) -> MCPServer:
    """Register every tool against ``data`` and return the server."""
    server = MCPServer(
        name=SERVER_NAME,
        title="Modboard",
        description="Your Moodle courses: deadlines, grading and all course material.",
        instructions=INSTRUCTIONS,
    )

    @server.tool(title="List courses", annotations=READ_ONLY)
    @_answers
    def list_courses() -> dict[str, Any]:
        """List the student's courses with lecturers, credits, term, the next
        open deadline and how many documents each has. Also says when the data
        was last synced."""
        return data.list_courses()

    @server.tool(title="Course details", annotations=READ_ONLY)
    @_answers
    def get_course(course: str) -> dict[str, Any]:
        """Everything known about one course: grading components with their
        weights and the activities under each, activities that count toward
        no component, mandatory on-site sessions, notes about contradictions
        found in the documents, and which documents describe how the course
        is run.

        Args:
            course: Shortname (e.g. "DS.OSI HS26"), code, course id or part of
                the course name.
        """
        return data.get_course(course)

    @server.tool(title="Upcoming deadlines", annotations=READ_ONLY)
    @_answers
    def upcoming_deadlines(
        days: int = 14,
        course: str | None = None,
        include_done: bool = False,
        include_onsite: bool = True,
    ) -> dict[str, Any]:
        """Deadlines and mandatory on-site sessions in the next `days` days,
        soonest first, plus open deadlines that already passed (last 30 days).

        Args:
            days: How many days ahead to look.
            course: Only this course (shortname, code, id or part of the name).
            include_done: Also list submitted, graded and marked-done items.
            include_onsite: Include mandatory on-site sessions.
        """
        return data.upcoming(days=days, course=course, include_done=include_done,
                             include_onsite=include_onsite)

    @server.tool(title="Search course material", annotations=READ_ONLY)
    @_answers
    def search_course_material(
        query: str, course: str | None = None, limit: int = 8
    ) -> dict[str, Any]:
        """Full-text search over every page, label, forum post, PDF, notebook,
        slide deck, spreadsheet, archive and (transcribed) image the courses
        contain. Returns the best matches with a snippet and a source_id for
        read_document.

        All words are matched first, then longer forms ("exam" -> "exams"),
        then any word. Accents and case are ignored; "quote a phrase" to match
        it exactly.

        Args:
            query: Words to look for.
            course: Only this course (shortname, code, id or part of the name).
            limit: Results to return, 1-25.
        """
        return data.search(query, course=course, limit=limit)

    @server.tool(title="List course documents", annotations=READ_ONLY)
    @_answers
    def list_documents(
        course: str,
        name_contains: str | None = None,
        relevant_only: bool = False,
    ) -> dict[str, Any]:
        """List everything harvested from one course -- texts, files and
        links -- with section, format, size and source_id. Items that hold no
        text say why.

        Args:
            course: Shortname, code, id or part of the course name.
            name_contains: Only items whose name, module or section contains this.
            relevant_only: Only documents about how the course is run
                (grading, schedule, assignments, exams).
        """
        return data.list_documents(course, name_contains=name_contains,
                                   relevant_only=relevant_only)

    @server.tool(title="Read a document", annotations=READ_ONLY)
    @_answers
    def read_document(
        source_id: str, offset: int = 0, max_chars: int = DEFAULT_READ_CHARS
    ) -> dict[str, Any]:
        """Read a document's full text, one window at a time. Continue with
        `next_offset` until it is null. Older citations that give a file path
        instead of a source_id work too.

        Args:
            source_id: From search_course_material, list_documents or a
                provenance entry.
            offset: Character to start at (e.g. a search result's match_offset
                minus a few hundred).
            max_chars: Characters to return, up to 60000.
        """
        return data.read_document(source_id, offset=offset, max_chars=max_chars)

    @server.tool(title="View a document", annotations=READ_ONLY, structured_output=False)
    @_answers
    def view_document(source_id: str, pages: str | None = None) -> list[Any]:
        """Look at an image, or at PDF pages rendered as images, as the
        student sees them: for tables, schedules, diagrams and scans. At most
        5 pages per call.

        Args:
            source_id: An image or PDF from search_course_material or
                list_documents.
            pages: PDF pages such as "3", "2-4" or "1,5"; the first pages if
                omitted.
        """
        header, images = data.view_document(source_id, pages=pages)
        return [json.dumps(header, ensure_ascii=False), *(Image(data=png, format="png")
                                                          for png in images)]

    return server


def run(db_path: str | Path = DEFAULT_DB_PATH, corpus_root: str | Path | None = DEFAULT_CORPUS_ROOT) -> None:
    """Serve over stdio until the AI app closes the connection."""
    data = ModboardData(db_path, corpus_root)
    log.info("MCP server starting: database %s, corpus %s", db_path, corpus_root)
    build_server(data).run("stdio")
    log.info("MCP server stopped")
