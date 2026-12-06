from __future__ import annotations
import json
import socket
import threading
import time
import uuid
import pytest
import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response
from starlette.routing import Route
from gateway.reminders.store import now_after, now_utc
from gateway.calendar_server.store import now_after as cal_now_after, now_utc as cal_now_utc


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class _FakeRemindersServer:
    """Stands in for apple-reminders-server: implements the same wire contract
    (see apple_reminders_server/http.py) over a plain in-memory dict instead of
    EventKit. Gateway's store.py is just an HTTP client — these tests exercise
    that client against a generically-correct backend, the same role the ephemeral
    `radicale_server` above plays for the CardDAV-backed contacts store. Storage is
    keyed by bearer token so each test gets isolation via a fresh token, mirroring
    `radicale_user`, without restarting the server."""

    def __init__(self):
        self._by_token: dict[str, dict[str, dict]] = {}

    def _db(self, token: str) -> dict[str, dict]:
        return self._by_token.setdefault(token, {})

    def _authorized(self, request: Request) -> str | None:
        header = request.headers.get("authorization", "")
        if not header.startswith("Bearer "):
            return None
        return header[len("Bearer "):]

    async def list_reminders(self, request: Request) -> JSONResponse:
        token = self._authorized(request)
        if not token:
            return JSONResponse({"error": {"code": "unauthorized", "message": "missing bearer token"}}, status_code=401)
        db = self._db(token)
        since = request.query_params.get("since")
        list_name = request.query_params.get("list")
        results = list(db.values())
        if list_name:
            results = [r for r in results if r["list"] == list_name]
        if since:
            results = [r for r in results if r["updated_at"] > since]
        results.sort(key=lambda r: r["updated_at"])
        return JSONResponse({"server_time": now_utc(), "reminders": results})

    async def get_reminder(self, request: Request) -> JSONResponse:
        token = self._authorized(request)
        if not token:
            return JSONResponse({"error": {"code": "unauthorized", "message": "missing bearer token"}}, status_code=401)
        db = self._db(token)
        id = request.path_params["id"]
        if id not in db:
            return JSONResponse({"error": {"code": "not_found", "message": "no such reminder"}}, status_code=404)
        return JSONResponse(db[id])

    async def put_reminder(self, request: Request) -> JSONResponse:
        token = self._authorized(request)
        if not token:
            return JSONResponse({"error": {"code": "unauthorized", "message": "missing bearer token"}}, status_code=401)
        db = self._db(token)
        body = await request.json()
        body["id"] = request.path_params["id"]
        body["list"] = body.get("list") or "Reminders"  # server-side default, matching apple-reminders-server's own

        if not (body.get("title") or "").strip():
            return JSONResponse({"error": {"code": "validation_error", "message": "title is required and must be non-empty"}}, status_code=400)
        loc = body.get("location")
        if loc is not None and (loc.get("lat") is None or loc.get("lon") is None):
            return JSONResponse({"error": {"code": "validation_error", "message": "location requires lat and lon"}}, status_code=400)

        existing = db.get(body["id"])
        if existing is not None and body["updated_at"] <= existing["updated_at"]:
            return JSONResponse({"current": existing}, status_code=409)

        db[body["id"]] = body
        return JSONResponse(body)

    async def delete_reminder(self, request: Request) -> JSONResponse:
        token = self._authorized(request)
        if not token:
            return JSONResponse({"error": {"code": "unauthorized", "message": "missing bearer token"}}, status_code=401)
        db = self._db(token)
        id = request.path_params["id"]
        existing = db.get(id)
        if existing is None:
            return JSONResponse({"error": {"code": "not_found", "message": "no such reminder"}}, status_code=404)

        body = {}
        if await request.body():
            body = await request.json()
        updated_at = body.get("updated_at") or now_after(existing["updated_at"])
        if updated_at <= existing["updated_at"]:
            return JSONResponse({"current": existing}, status_code=409)

        tombstone = dict(existing)
        tombstone["deleted"] = True
        tombstone["updated_at"] = updated_at
        db[id] = tombstone
        return JSONResponse(tombstone)

    async def gc_tombstones(self, request: Request) -> JSONResponse:
        token = self._authorized(request)
        if not token:
            return JSONResponse({"error": {"code": "unauthorized", "message": "missing bearer token"}}, status_code=401)
        db = self._db(token)
        body = await request.json() if await request.body() else {}
        cutoff_days = int(body.get("older_than_days", 30))
        from datetime import datetime, timedelta, timezone
        cutoff = (datetime.now(timezone.utc) - timedelta(days=cutoff_days)).strftime("%Y-%m-%dT%H:%M:%SZ")
        to_remove = [id for id, r in db.items() if r.get("deleted") and r["updated_at"] < cutoff]
        for id in to_remove:
            del db[id]
        return JSONResponse({"removed": len(to_remove)})

    def app(self) -> Starlette:
        return Starlette(routes=[
            Route("/reminders", self.list_reminders, methods=["GET"]),
            Route("/reminders/{id}", self.get_reminder, methods=["GET"]),
            Route("/reminders/{id}", self.put_reminder, methods=["PUT"]),
            Route("/reminders/{id}", self.delete_reminder, methods=["DELETE"]),
            Route("/admin/gc_tombstones", self.gc_tombstones, methods=["POST"]),
        ])


class _FakeKarakeepServer:
    """Stands in for Karakeep's real API (gateway/tools/karakeep.py's only
    caller): one bookmark per id, keyed by bearer token so each test gets
    isolation without restarting the server."""

    def __init__(self):
        self._by_token: dict[str, dict[str, dict]] = {}

    def _db(self, token: str) -> dict[str, dict]:
        return self._by_token.setdefault(token, {})

    def seed(self, token: str, bookmark_id: str, bookmark: dict) -> None:
        self._db(token)[bookmark_id] = bookmark

    async def get_bookmark(self, request: Request) -> JSONResponse:
        token = request.headers.get("authorization", "")[len("Bearer "):]
        bookmark = self._db(token).get(request.path_params["id"])
        if bookmark is None:
            return JSONResponse({"error": "not found"}, status_code=404)
        return JSONResponse(bookmark)

    def app(self) -> Starlette:
        return Starlette(routes=[
            Route("/api/v1/bookmarks/{id}", self.get_bookmark, methods=["GET"]),
        ])


@pytest.fixture(scope="session")
def karakeep_server():
    """An in-process fake Karakeep for the whole test session — see
    `_FakeKarakeepServer` docstring. Per-test isolation comes from a fresh
    bearer token, not from restarting the server."""
    port = _free_port()
    fake = _FakeKarakeepServer()
    server = uvicorn.Server(uvicorn.Config(fake.app(), host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    base_url = f"http://127.0.0.1:{port}"
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)
    else:
        raise RuntimeError("fake karakeep server did not start in time")

    yield base_url, fake

    server.should_exit = True
    thread.join(timeout=5)


@pytest.fixture
def karakeep_server_token() -> str:
    return f"test-{uuid.uuid4().hex[:8]}"


class _FakeGitHubRepos:
    """The read-only slice of the GitHub REST API gateway/tools/repos.py
    calls: the owner's repo list (paginated), one repo's metadata, its
    README and CLAUDE.md as raw text, recent commits, and open issues
    (which, as on real GitHub, include pull requests). Keyed by bearer
    token so each test seeds its own repos without restarting the server.
    """

    def __init__(self):
        self._by_token: dict[str, dict[str, dict]] = {}

    def _db(self, request: Request) -> dict[str, dict]:
        token = request.headers.get("authorization", "")[len("Bearer "):]
        return self._by_token.setdefault(token, {})

    def seed(self, token: str, name: str, *, description: str = "", private: bool = False,
             fork: bool = False, archived: bool = False, pushed_at: str = "2026-10-01T00:00:00Z",
             topics: list[str] | None = None, readme: str | None = None, claude_md: str | None = None,
             commits: list[dict] | None = None, issues: list[dict] | None = None) -> None:
        self._by_token.setdefault(token, {})[name] = {
            "meta": {"name": name, "description": description, "private": private, "fork": fork,
                     "archived": archived, "pushed_at": pushed_at, "topics": topics or []},
            "readme": readme, "claude_md": claude_md,
            "commits": commits or [], "issues": issues or [],
        }

    async def list_repos(self, request: Request) -> JSONResponse:
        per_page = int(request.query_params.get("per_page", 30))
        page = int(request.query_params.get("page", 1))
        repos = [r["meta"] for r in self._db(request).values()]
        return JSONResponse(repos[(page - 1) * per_page: page * per_page])

    def _repo(self, request: Request) -> dict | None:
        return self._db(request).get(request.path_params["repo"])

    async def get_repo(self, request: Request) -> JSONResponse:
        repo = self._repo(request)
        return JSONResponse(repo["meta"]) if repo else JSONResponse({"message": "Not Found"}, status_code=404)

    async def readme(self, request: Request):
        repo = self._repo(request)
        if not repo or repo["readme"] is None:
            return JSONResponse({"message": "Not Found"}, status_code=404)
        return PlainTextResponse(repo["readme"])

    async def contents(self, request: Request):
        repo = self._repo(request)
        if not repo or request.path_params["path"] != "CLAUDE.md" or repo["claude_md"] is None:
            return JSONResponse({"message": "Not Found"}, status_code=404)
        return PlainTextResponse(repo["claude_md"])

    async def commits(self, request: Request) -> JSONResponse:
        repo = self._repo(request)
        per_page = int(request.query_params.get("per_page", 30))
        return JSONResponse((repo["commits"] if repo else [])[:per_page])

    async def issues(self, request: Request) -> JSONResponse:
        repo = self._repo(request)
        return JSONResponse([i for i in (repo["issues"] if repo else []) if i.get("state", "open") == "open"])

    def app(self) -> Starlette:
        return Starlette(routes=[
            Route("/user/repos", self.list_repos, methods=["GET"]),
            Route("/repos/{owner}/{repo}", self.get_repo, methods=["GET"]),
            Route("/repos/{owner}/{repo}/readme", self.readme, methods=["GET"]),
            Route("/repos/{owner}/{repo}/contents/{path:path}", self.contents, methods=["GET"]),
            Route("/repos/{owner}/{repo}/commits", self.commits, methods=["GET"]),
            Route("/repos/{owner}/{repo}/issues", self.issues, methods=["GET"]),
        ])


@pytest.fixture(scope="session")
def github_repos_server():
    port = _free_port()
    fake = _FakeGitHubRepos()
    server = uvicorn.Server(uvicorn.Config(fake.app(), host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    base_url = f"http://127.0.0.1:{port}"
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)
    else:
        raise RuntimeError("fake github server did not start in time")

    yield base_url, fake

    server.should_exit = True
    thread.join(timeout=5)


@pytest.fixture
def github_token() -> str:
    return f"test-{uuid.uuid4().hex[:8]}"


@pytest.fixture(scope="session")
def reminders_server():
    """An in-process fake apple-reminders-server for the whole test session — see
    `_FakeRemindersServer` docstring. Per-test isolation comes from a fresh bearer
    token (`reminders_server_token`), not from restarting the server."""
    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(_FakeRemindersServer().app(), host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    base_url = f"http://127.0.0.1:{port}"
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)
    else:
        raise RuntimeError("fake reminders server did not start in time")

    yield base_url

    server.should_exit = True
    thread.join(timeout=5)


@pytest.fixture
def reminders_server_token() -> str:
    return f"test-{uuid.uuid4().hex[:8]}"


class _FakeCalendarServer:
    """Stands in for apple-calendar-server: implements the same wire contract
    (see apple_calendar_server/http.py) over a plain in-memory dict instead of
    EventKit. Mirrors `_FakeRemindersServer` above — gateway's calendar_server/
    store.py is just an HTTP client, so these tests exercise that client against a
    generically-correct backend. Storage is keyed by bearer token for per-test
    isolation via a fresh token, without restarting the server."""

    def __init__(self):
        self._by_token: dict[str, dict[str, dict]] = {}

    def _db(self, token: str) -> dict[str, dict]:
        return self._by_token.setdefault(token, {})

    def _authorized(self, request: Request) -> str | None:
        header = request.headers.get("authorization", "")
        if not header.startswith("Bearer "):
            return None
        return header[len("Bearer "):]

    async def list_events(self, request: Request) -> JSONResponse:
        token = self._authorized(request)
        if not token:
            return JSONResponse({"error": {"code": "unauthorized", "message": "missing bearer token"}}, status_code=401)
        db = self._db(token)
        start = request.query_params.get("start")
        end = request.query_params.get("end")
        calendar_name = request.query_params.get("calendar")
        since = request.query_params.get("since")

        results = list(db.values())
        if start:
            results = [e for e in results if e.get("deleted") or e["start"] >= start]
        if end:
            results = [e for e in results if e.get("deleted") or e["start"] <= end]
        if calendar_name:
            results = [e for e in results if e.get("calendar") == calendar_name]
        if since:
            results = [e for e in results if e["updated_at"] > since]
        results.sort(key=lambda e: e["updated_at"])
        return JSONResponse({"server_time": cal_now_utc(), "events": results})

    async def get_event(self, request: Request) -> JSONResponse:
        token = self._authorized(request)
        if not token:
            return JSONResponse({"error": {"code": "unauthorized", "message": "missing bearer token"}}, status_code=401)
        db = self._db(token)
        id = request.path_params["id"]
        if id not in db:
            return JSONResponse({"error": {"code": "not_found", "message": "no such event"}}, status_code=404)
        return JSONResponse(db[id])

    async def put_event(self, request: Request) -> JSONResponse:
        token = self._authorized(request)
        if not token:
            return JSONResponse({"error": {"code": "unauthorized", "message": "missing bearer token"}}, status_code=401)
        db = self._db(token)
        body = await request.json()
        body["id"] = request.path_params["id"]
        body["calendar"] = body.get("calendar") or "Calendar"  # server-side default, matching apple-calendar-server's own

        if not (body.get("title") or "").strip():
            return JSONResponse({"error": {"code": "validation_error", "message": "title is required and must be non-empty"}}, status_code=400)
        if not body.get("start"):
            return JSONResponse({"error": {"code": "validation_error", "message": "start is required"}}, status_code=400)
        if not body.get("end"):
            return JSONResponse({"error": {"code": "validation_error", "message": "end is required"}}, status_code=400)
        if body["end"] < body["start"]:
            return JSONResponse({"error": {"code": "validation_error", "message": "end must not be before start"}}, status_code=400)

        existing = db.get(body["id"])
        if existing is not None and body["updated_at"] <= existing["updated_at"]:
            return JSONResponse({"current": existing}, status_code=409)

        db[body["id"]] = body
        return JSONResponse(body)

    async def delete_event(self, request: Request) -> JSONResponse:
        token = self._authorized(request)
        if not token:
            return JSONResponse({"error": {"code": "unauthorized", "message": "missing bearer token"}}, status_code=401)
        db = self._db(token)
        id = request.path_params["id"]
        existing = db.get(id)
        if existing is None:
            return JSONResponse({"error": {"code": "not_found", "message": "no such event"}}, status_code=404)

        body = {}
        if await request.body():
            body = await request.json()
        updated_at = body.get("updated_at") or cal_now_after(existing["updated_at"])
        if updated_at <= existing["updated_at"]:
            return JSONResponse({"current": existing}, status_code=409)

        tombstone = dict(existing)
        tombstone["deleted"] = True
        tombstone["updated_at"] = updated_at
        db[id] = tombstone
        return JSONResponse(tombstone)

    async def get_calendars(self, request: Request) -> JSONResponse:
        token = self._authorized(request)
        if not token:
            return JSONResponse({"error": {"code": "unauthorized", "message": "missing bearer token"}}, status_code=401)
        db = self._db(token)
        names = sorted({e["calendar"] for e in db.values() if not e.get("deleted")})
        return JSONResponse({"calendars": names})

    async def gc_tombstones(self, request: Request) -> JSONResponse:
        token = self._authorized(request)
        if not token:
            return JSONResponse({"error": {"code": "unauthorized", "message": "missing bearer token"}}, status_code=401)
        db = self._db(token)
        body = await request.json() if await request.body() else {}
        cutoff_days = int(body.get("older_than_days", 30))
        from datetime import datetime, timedelta, timezone
        cutoff = (datetime.now(timezone.utc) - timedelta(days=cutoff_days)).strftime("%Y-%m-%dT%H:%M:%SZ")
        to_remove = [id for id, e in db.items() if e.get("deleted") and e["updated_at"] < cutoff]
        for id in to_remove:
            del db[id]
        return JSONResponse({"removed": len(to_remove)})

    def app(self) -> Starlette:
        return Starlette(routes=[
            Route("/events", self.list_events, methods=["GET"]),
            Route("/events/{id}", self.get_event, methods=["GET"]),
            Route("/events/{id}", self.put_event, methods=["PUT"]),
            Route("/events/{id}", self.delete_event, methods=["DELETE"]),
            Route("/calendars", self.get_calendars, methods=["GET"]),
            Route("/admin/gc_tombstones", self.gc_tombstones, methods=["POST"]),
        ])


@pytest.fixture(scope="session")
def calendar_server():
    """An in-process fake apple-calendar-server for the whole test session — see
    `_FakeCalendarServer` docstring. Per-test isolation comes from a fresh bearer
    token (`calendar_server_token`), not from restarting the server."""
    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(_FakeCalendarServer().app(), host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    base_url = f"http://127.0.0.1:{port}"
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)
    else:
        raise RuntimeError("fake calendar server did not start in time")

    yield base_url

    server.should_exit = True
    thread.join(timeout=5)


@pytest.fixture
def calendar_server_token() -> str:
    return f"test-{uuid.uuid4().hex[:8]}"


class _FakeContactsServer:
    """Stands in for apple-contacts-server: implements the same wire contract (see
    apple_contacts_server/http.py) over a plain in-memory dict instead of the
    Contacts framework. Mirrors `_FakeRemindersServer`/`_FakeCalendarServer` above —
    gateway's contacts_server/store.py is just an HTTP client. Unlike those two,
    there's no LWW/tombstone contract to fake here (see apple-contacts-server's own
    store.py docstring): writes are plain last-write-wins and deletes are real.
    Storage is keyed by bearer token for per-test isolation via a fresh token,
    without restarting the server."""

    def __init__(self):
        self._by_token: dict[str, dict[str, dict]] = {}

    def _db(self, token: str) -> dict[str, dict]:
        return self._by_token.setdefault(token, {})

    def _authorized(self, request: Request) -> str | None:
        header = request.headers.get("authorization", "")
        if not header.startswith("Bearer "):
            return None
        return header[len("Bearer "):]

    async def list_contacts(self, request: Request) -> JSONResponse:
        token = self._authorized(request)
        if not token:
            return JSONResponse({"error": {"code": "unauthorized", "message": "missing bearer token"}}, status_code=401)
        db = self._db(token)
        results = sorted(db.values(), key=lambda c: c["name"].lower())
        return JSONResponse({"contacts": results})

    async def get_contact(self, request: Request) -> JSONResponse:
        token = self._authorized(request)
        if not token:
            return JSONResponse({"error": {"code": "unauthorized", "message": "missing bearer token"}}, status_code=401)
        db = self._db(token)
        id = request.path_params["id"]
        if id not in db:
            return JSONResponse({"error": {"code": "not_found", "message": "no such contact"}}, status_code=404)
        return JSONResponse(db[id])

    async def put_contact(self, request: Request) -> JSONResponse:
        token = self._authorized(request)
        if not token:
            return JSONResponse({"error": {"code": "unauthorized", "message": "missing bearer token"}}, status_code=401)
        db = self._db(token)
        body = await request.json()
        body["id"] = request.path_params["id"]

        if not (body.get("name") or "").strip():
            return JSONResponse({"error": {"code": "validation_error", "message": "name is required and must be non-empty"}}, status_code=400)

        db[body["id"]] = body
        return JSONResponse(body)

    async def delete_contact(self, request: Request) -> JSONResponse:
        token = self._authorized(request)
        if not token:
            return JSONResponse({"error": {"code": "unauthorized", "message": "missing bearer token"}}, status_code=401)
        db = self._db(token)
        id = request.path_params["id"]
        if id not in db:
            return JSONResponse({"error": {"code": "not_found", "message": "no such contact"}}, status_code=404)
        del db[id]
        return JSONResponse({"status": "deleted", "id": id})

    def app(self) -> Starlette:
        return Starlette(routes=[
            Route("/contacts", self.list_contacts, methods=["GET"]),
            Route("/contacts/{id}", self.get_contact, methods=["GET"]),
            Route("/contacts/{id}", self.put_contact, methods=["PUT"]),
            Route("/contacts/{id}", self.delete_contact, methods=["DELETE"]),
        ])


@pytest.fixture(scope="session")
def contacts_server():
    """An in-process fake apple-contacts-server for the whole test session — see
    `_FakeContactsServer` docstring. Per-test isolation comes from a fresh bearer
    token (`contacts_server_token`), not from restarting the server."""
    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(_FakeContactsServer().app(), host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    base_url = f"http://127.0.0.1:{port}"
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)
    else:
        raise RuntimeError("fake contacts server did not start in time")

    yield base_url

    server.should_exit = True
    thread.join(timeout=5)


@pytest.fixture
def contacts_server_token() -> str:
    return f"test-{uuid.uuid4().hex[:8]}"


class _FakeMailArchiveServer:
    """Stands in for mail-archive-server's real wire contract (verified
    against its own http.py/store.py, not guessed): GET /messages (account,
    seen, since, until, order, cursor, limit), GET /messages/{id}, POST
    /messages/{id}/read, GET /accounts, POST /sync. Storage keyed by bearer
    token for per-test isolation, mirroring `_FakeContactsServer`.

    Messages are seeded directly (`seed()`), not synced from a real Maildir
    -- gateway's own tools treat the archive as an opaque HTTP API, so this
    only needs to be wire-compatible, not byte-for-byte reimplement the real
    server's SQL. The cursor is a simple index-into-the-sorted-list token,
    opaque to any caller exactly like the real one.
    """

    def __init__(self):
        self._by_token: dict[str, list[dict]] = {}
        self.sync_calls: list[str | None] = []

    def _db(self, token: str) -> list[dict]:
        return self._by_token.setdefault(token, [])

    def seed(self, token: str, messages: list[dict]) -> None:
        # Copy each dict -- post_mark_read mutates its stored message
        # in place (`m["seen"] = True`), and callers often seed from a
        # shared module-level constant; without a copy, one test's
        # mark-read would silently corrupt every other test's fixture data.
        self._db(token).extend(dict(m) for m in messages)

    def _authorized(self, request: Request) -> str | None:
        header = request.headers.get("authorization", "")
        if not header.startswith("Bearer "):
            return None
        return header[len("Bearer "):]

    async def get_messages(self, request: Request) -> JSONResponse:
        token = self._authorized(request)
        if not token:
            return JSONResponse({"error": {"code": "unauthorized", "message": "missing bearer token"}}, status_code=401)

        qp = request.query_params
        rows = list(self._db(token))
        accounts = qp.getlist("account")
        if accounts:
            rows = [m for m in rows if m["account"] in accounts]
        seen = qp.get("seen")
        if seen is not None:
            rows = [m for m in rows if m["seen"] == (seen == "true")]
        since = qp.get("since")
        if since:
            rows = [m for m in rows if m["date"] >= since]
        until = qp.get("until")
        if until:
            rows = [m for m in rows if m["date"] <= until]

        order = qp.get("order", "date_desc")
        rows.sort(key=lambda m: (m["date"], m["id"]), reverse=(order == "date_desc"))

        cursor = qp.get("cursor")
        start = int(cursor) if cursor else 0
        limit = int(qp.get("limit", "25"))
        page = rows[start:start + limit]
        next_cursor = str(start + limit) if start + limit < len(rows) else None

        return JSONResponse({
            "messages": page, "total": len(rows), "limit": limit, "offset": 0,
            "next_cursor": next_cursor, "accounts_searched": accounts or sorted({m["account"] for m in rows}),
            "index": {"last_indexed_at": "2026-01-01T00:00:00Z", "oldest_sync_at": "2026-01-01T00:00:00Z",
                      "stale_seconds": 60},
        })

    async def get_message_detail(self, request: Request) -> JSONResponse:
        token = self._authorized(request)
        if not token:
            return JSONResponse({"error": {"code": "unauthorized", "message": "missing bearer token"}}, status_code=401)
        id_ = request.path_params["id"]
        for m in self._db(token):
            if m["id"] == id_:
                return JSONResponse(m)
        return JSONResponse({"error": {"code": "not_found", "message": "no such message"}}, status_code=404)

    async def post_mark_read(self, request: Request) -> JSONResponse:
        token = self._authorized(request)
        if not token:
            return JSONResponse({"error": {"code": "unauthorized", "message": "missing bearer token"}}, status_code=401)
        id_ = request.path_params["id"]
        for m in self._db(token):
            if m["id"] == id_:
                m["seen"] = True
                return JSONResponse({"id": id_, "account": m["account"], "seen": True, "upstream_synced": False})
        return JSONResponse({"error": {"code": "not_found", "message": "no such message"}}, status_code=404)

    async def get_accounts(self, request: Request) -> JSONResponse:
        token = self._authorized(request)
        if not token:
            return JSONResponse({"error": {"code": "unauthorized", "message": "missing bearer token"}}, status_code=401)
        names = sorted({m["account"] for m in self._db(token)})
        return JSONResponse({"accounts": [
            {"name": n, "messages": sum(1 for m in self._db(token) if m["account"] == n),
             "last_sync_attempt_at": "2026-01-01T00:00:00Z", "last_sync_ok": True}
            for n in names
        ]})

    async def post_sync(self, request: Request) -> JSONResponse:
        token = self._authorized(request)
        if not token:
            return JSONResponse({"error": {"code": "unauthorized", "message": "missing bearer token"}}, status_code=401)
        account = request.query_params.get("account")
        if account is not None and account not in {m["account"] for m in self._db(token)}:
            return JSONResponse({"error": {"code": "unknown_account", "message": f"unknown account: {account}"}},
                                 status_code=400)
        self.sync_calls.append(account)
        return JSONResponse({"indexing": True}, status_code=202)

    def app(self) -> Starlette:
        return Starlette(routes=[
            Route("/messages", self.get_messages, methods=["GET"]),
            Route("/messages/{id}", self.get_message_detail, methods=["GET"]),
            Route("/messages/{id}/read", self.post_mark_read, methods=["POST"]),
            Route("/accounts", self.get_accounts, methods=["GET"]),
            Route("/sync", self.post_sync, methods=["POST"]),
        ])


@pytest.fixture(scope="session")
def mail_archive_server():
    """An in-process fake mail-archive-server for the whole test session --
    see `_FakeMailArchiveServer` docstring. Per-test isolation comes from a
    fresh bearer token, not from restarting the server."""
    port = _free_port()
    fake = _FakeMailArchiveServer()
    server = uvicorn.Server(uvicorn.Config(fake.app(), host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    base_url = f"http://127.0.0.1:{port}"
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)
    else:
        raise RuntimeError("fake mail archive server did not start in time")

    yield base_url, fake

    server.should_exit = True
    thread.join(timeout=5)


@pytest.fixture
def mail_archive_server_token() -> str:
    return f"test-{uuid.uuid4().hex[:8]}"


class _FakeEbay:
    """The slice of eBay's REST API gateway/tools/ebay.py calls: the
    client-credentials token endpoint, Browse's get_item_by_legacy_id and
    item_summary/search, plus a stand-in for the ebay.io short-link
    redirector. Keyed by client_id (one per test) so each test seeds its own
    items and counts its own token requests without restarting the server.
    """

    def __init__(self):
        self._by_client: dict[str, dict] = {}
        self._tokens: dict[str, str] = {}  # access token -> client_id
        self.short_links: dict[str, str] = {}

    def client(self, client_id: str) -> dict:
        return self._by_client.setdefault(
            client_id, {"items": {}, "summaries": [], "token_requests": 0, "requests": []}
        )

    def seed_item(self, client_id: str, legacy_id: str, item: dict, variation_id: str = "") -> None:
        self.client(client_id)["items"][(legacy_id, variation_id)] = item

    def seed_summaries(self, client_id: str, summaries: list[dict]) -> None:
        self.client(client_id)["summaries"] = summaries

    async def token(self, request: Request) -> JSONResponse:
        import base64
        header = request.headers.get("authorization", "")
        if not header.startswith("Basic "):
            return JSONResponse({"error": "invalid_client"}, status_code=401)
        client_id, _, secret = base64.b64decode(header[len("Basic "):]).decode().partition(":")
        form = await request.form()
        if secret != "secret" or form.get("grant_type") != "client_credentials" \
                or form.get("scope") != "https://api.ebay.com/oauth/api_scope":
            return JSONResponse({"error": "invalid_client"}, status_code=401)
        self.client(client_id)["token_requests"] += 1
        access = f"tok-{uuid.uuid4().hex[:8]}"
        self._tokens[access] = client_id
        return JSONResponse({"access_token": access, "expires_in": 7200, "token_type": "Application Access Token"})

    def _authed(self, request: Request) -> dict | None:
        client_id = self._tokens.get(request.headers.get("authorization", "")[len("Bearer "):])
        if client_id is None:
            return None
        db = self.client(client_id)
        db["requests"].append({
            "path": request.url.path,
            "params": dict(request.query_params),
            "marketplace": request.headers.get("x-ebay-c-marketplace-id"),
        })
        return db

    async def get_item_by_legacy_id(self, request: Request) -> JSONResponse:
        db = self._authed(request)
        if db is None:
            return JSONResponse({"errors": [{"errorId": 1001, "message": "Invalid access token"}]}, status_code=401)
        key = (request.query_params.get("legacy_item_id", ""), request.query_params.get("legacy_variation_id", ""))
        item = db["items"].get(key)
        if item is None:
            return JSONResponse(
                {"errors": [{"errorId": 11001, "message": "The specified item Id was not found."}]},
                status_code=404,
            )
        return JSONResponse(item)

    async def search(self, request: Request) -> JSONResponse:
        db = self._authed(request)
        if db is None:
            return JSONResponse({"errors": [{"errorId": 1001, "message": "Invalid access token"}]}, status_code=401)
        q = request.query_params.get("q", "").lower()
        limit = int(request.query_params.get("limit", 50))
        offset = int(request.query_params.get("offset", 0))
        hits = [s for s in db["summaries"] if q in s.get("title", "").lower()]
        return JSONResponse({"total": len(hits), "limit": limit, "offset": offset,
                             "itemSummaries": hits[offset:offset + limit]})

    async def short_link(self, request: Request):
        from starlette.responses import RedirectResponse
        target = self.short_links.get(request.path_params["code"])
        if target is None:
            return PlainTextResponse("not found", status_code=404)
        return RedirectResponse(target, status_code=301)

    def app(self) -> Starlette:
        return Starlette(routes=[
            Route("/identity/v1/oauth2/token", self.token, methods=["POST"]),
            Route("/buy/browse/v1/item/get_item_by_legacy_id", self.get_item_by_legacy_id, methods=["GET"]),
            Route("/buy/browse/v1/item_summary/search", self.search, methods=["GET"]),
            Route("/m/{code}", self.short_link, methods=["GET", "HEAD"]),
        ])


@pytest.fixture(scope="session")
def ebay_server():
    port = _free_port()
    fake = _FakeEbay()
    server = uvicorn.Server(uvicorn.Config(fake.app(), host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    base_url = f"http://127.0.0.1:{port}"
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)
    else:
        raise RuntimeError("fake ebay server did not start in time")

    yield base_url, fake

    server.should_exit = True
    thread.join(timeout=5)


@pytest.fixture
def ebay_client_id() -> str:
    return f"test-{uuid.uuid4().hex[:8]}"


class _FakeSemaphore:
    """The read-only slice of Ansible Semaphore UI's REST API that
    gateway/tools/semaphore.py calls: the project list, a project's task
    templates, a project's tasks (runs), one task, and its raw output. Keyed
    by bearer token so each test seeds its own data without restarting the
    server, mirroring `_FakeGitHubRepos`."""

    def __init__(self):
        self._by_token: dict[str, dict] = {}

    def _token_db(self, token: str) -> dict:
        return self._by_token.setdefault(
            token, {"projects": [], "templates": [], "tasks": [], "output": {}, "runs": [], "stops": []}
        )

    def _db(self, request: Request) -> dict:
        return self._token_db(request.headers.get("authorization", "")[len("Bearer "):])

    def seed_project(self, token: str, project: dict) -> None:
        self._token_db(token)["projects"].append(project)

    def seed_template(self, token: str, template: dict) -> None:
        self._token_db(token)["templates"].append(template)

    def seed_task(self, token: str, task: dict, output: str = "") -> None:
        self._token_db(token)["tasks"].append(task)
        self._token_db(token)["output"][task["id"]] = output

    async def projects(self, request: Request) -> JSONResponse:
        return JSONResponse(self._db(request)["projects"])

    async def templates(self, request: Request) -> JSONResponse:
        return JSONResponse(self._db(request)["templates"])

    async def tasks(self, request: Request) -> JSONResponse:
        return JSONResponse(self._db(request)["tasks"])

    async def task(self, request: Request) -> JSONResponse:
        db = self._db(request)
        task_id = int(request.path_params["task_id"])
        for t in db["tasks"]:
            if t["id"] == task_id:
                return JSONResponse(t)
        return JSONResponse({"message": "task not found"}, status_code=404)

    async def run_task(self, request: Request) -> JSONResponse:
        db = self._db(request)
        body = await request.json()
        db["runs"].append(body)
        task_id = max([t["id"] for t in db["tasks"]], default=0) + 1
        task = {"id": task_id, "template_id": body.get("template_id"), "status": "waiting",
                "playbook": body.get("playbook", ""), "message": body.get("message", ""),
                "git_branch": body.get("git_branch", "")}
        db["tasks"].append(task)
        db["output"][task_id] = ""
        return JSONResponse(task, status_code=201)

    async def stop_task(self, request: Request):
        db = self._db(request)
        body = await request.json() if await request.body() else {}
        db["stops"].append({"task_id": int(request.path_params["task_id"]), **body})
        return Response(status_code=204)

    async def raw_output(self, request: Request):
        db = self._db(request)
        task_id = int(request.path_params["task_id"])
        text = db["output"].get(task_id)
        if text is None:
            return JSONResponse({"message": "task not found"}, status_code=404)
        return PlainTextResponse(text)

    def app(self) -> Starlette:
        return Starlette(routes=[
            Route("/api/projects", self.projects, methods=["GET"]),
            Route("/api/project/{project_id}/templates", self.templates, methods=["GET"]),
            Route("/api/project/{project_id}/tasks", self.tasks, methods=["GET"]),
            Route("/api/project/{project_id}/tasks", self.run_task, methods=["POST"]),
            Route("/api/project/{project_id}/tasks/{task_id}", self.task, methods=["GET"]),
            Route("/api/project/{project_id}/tasks/{task_id}/stop", self.stop_task, methods=["POST"]),
            Route("/api/project/{project_id}/tasks/{task_id}/raw_output", self.raw_output, methods=["GET"]),
        ])


@pytest.fixture(scope="session")
def semaphore_server():
    port = _free_port()
    fake = _FakeSemaphore()
    server = uvicorn.Server(uvicorn.Config(fake.app(), host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    base_url = f"http://127.0.0.1:{port}"
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)
    else:
        raise RuntimeError("fake semaphore server did not start in time")

    yield base_url, fake

    server.should_exit = True
    thread.join(timeout=5)


@pytest.fixture
def semaphore_token() -> str:
    return f"test-{uuid.uuid4().hex[:8]}"


class _FakeDeployer:
    """The slice of the deployer's REST API that gateway/tools/deployer.py
    calls: the catalog, runs, a run's log and its event stream.

    Tokens are checked the way the service checks them — either token may read,
    only the deploy token may start or cancel — so a tool that used the wrong
    one fails here rather than in production."""

    def __init__(self):
        self.read_token = f"read-{uuid.uuid4().hex[:8]}"
        self.deploy_token = f"deploy-{uuid.uuid4().hex[:8]}"
        self.reset()

    def reset(self) -> None:
        self.catalog: list[dict] = []
        self.run_rows: dict[str, dict] = {}
        self.log_text: dict[str, str] = {}
        self.event_rows: dict[str, list[dict]] = {}
        self.idempotency: dict[str, str] = {}
        self.cancels: list[str] = []
        self.run_seq = 0

    # -- seeding

    def seed_deployment(self, deployment: dict) -> None:
        self.catalog.append(deployment)

    def seed_run(self, run: dict, log: str = "", events: list[dict] | None = None) -> str:
        run_id = run["run_id"]
        self.run_rows[run_id] = {"rc": None, "stats": {}, **run}
        self.log_text[run_id] = log
        self.event_rows[run_id] = events or []
        return run_id

    def active_run(self, deployment: str) -> dict | None:
        for run in self.run_rows.values():
            if run.get("deployment") == deployment and run.get("state") in ("queued", "running"):
                return run
        return None

    # -- auth

    def _allowed(self, request: Request, kind: str) -> bool:
        header = request.headers.get("authorization", "")
        token = header[len("Bearer "):] if header.startswith("Bearer ") else ""
        return token in (self.deploy_token, self.read_token) if kind == "read" else token == self.deploy_token

    # -- handlers

    async def deployments(self, request: Request) -> JSONResponse:
        if not self._allowed(request, "read"):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        return JSONResponse(self.catalog)

    async def deployment(self, request: Request) -> JSONResponse:
        if not self._allowed(request, "read"):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        wanted = request.path_params["deployment_id"]
        for d in self.catalog:
            if d["id"] == wanted:
                return JSONResponse(d)
        return JSONResponse({"error": "not found"}, status_code=404)

    async def create_run(self, request: Request) -> JSONResponse:
        if not self._allowed(request, "deploy"):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        deployment_id = request.path_params["deployment_id"]
        if not any(d["id"] == deployment_id for d in self.catalog):
            return JSONResponse({"error": "not found"}, status_code=404)
        active = self.active_run(deployment_id)
        if active:
            return JSONResponse({"active_run_id": active["run_id"]}, status_code=409)
        key = request.headers.get("idempotency-key")
        if key and key in self.idempotency:
            run_id = self.idempotency[key]
            return JSONResponse({"run_id": run_id, "state": self.run_rows[run_id]["state"]})
        self.run_seq += 1
        run_id = f"run-{self.run_seq}"
        self.seed_run({"run_id": run_id, "deployment": deployment_id, "state": "queued"})
        if key:
            self.idempotency[key] = run_id
        return JSONResponse({"run_id": run_id, "state": "queued"}, status_code=202)

    async def runs(self, request: Request) -> JSONResponse:
        if not self._allowed(request, "read"):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        rows = list(self.run_rows.values())
        deployment = request.query_params.get("deployment")
        if deployment:
            rows = [r for r in rows if r.get("deployment") == deployment]
        limit = int(request.query_params.get("limit", 50))
        return JSONResponse(list(reversed(rows))[:limit])

    async def run(self, request: Request) -> JSONResponse:
        if not self._allowed(request, "read"):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        run = self.run_rows.get(request.path_params["run_id"])
        if not run:
            return JSONResponse({"error": "not found"}, status_code=404)
        return JSONResponse(run)

    async def log(self, request: Request) -> Response:
        if not self._allowed(request, "read"):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        run_id = request.path_params["run_id"]
        if run_id not in self.log_text:
            return JSONResponse({"error": "not found"}, status_code=404)
        offset = int(request.query_params.get("offset", 0))
        return PlainTextResponse(self.log_text[run_id][offset:])

    async def event_stream(self, request: Request) -> Response:
        if not self._allowed(request, "read"):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        run_id = request.path_params["run_id"]
        if run_id not in self.event_rows:
            return JSONResponse({"error": "not found"}, status_code=404)
        body = "".join(json.dumps(e) + "\n" for e in self.event_rows[run_id])
        return PlainTextResponse(body)

    async def cancel(self, request: Request) -> JSONResponse:
        if not self._allowed(request, "deploy"):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        run_id = request.path_params["run_id"]
        run = self.run_rows.get(run_id)
        if not run:
            return JSONResponse({"error": "not found"}, status_code=404)
        self.cancels.append(run_id)
        # The service answers 202 with the state it ended in: a queued run is
        # canceled at once, a running one is asked to stop and reports
        # "running" until the child exits.
        state = "running" if run["state"] == "running" else "canceled"
        run["state"] = state
        return JSONResponse({"state": state}, status_code=202)

    def app(self) -> Starlette:
        return Starlette(routes=[
            Route("/v1/deployments", self.deployments, methods=["GET"]),
            Route("/v1/deployments/{deployment_id}", self.deployment, methods=["GET"]),
            Route("/v1/deployments/{deployment_id}/runs", self.create_run, methods=["POST"]),
            Route("/v1/runs", self.runs, methods=["GET"]),
            Route("/v1/runs/{run_id}", self.run, methods=["GET"]),
            Route("/v1/runs/{run_id}/log", self.log, methods=["GET"]),
            Route("/v1/runs/{run_id}/events", self.event_stream, methods=["GET"]),
            Route("/v1/runs/{run_id}/cancel", self.cancel, methods=["POST"]),
        ])


@pytest.fixture(scope="session")
def deployer_server():
    port = _free_port()
    fake = _FakeDeployer()
    server = uvicorn.Server(uvicorn.Config(fake.app(), host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    base_url = f"http://127.0.0.1:{port}"
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)
    else:
        raise RuntimeError("fake deployer server did not start in time")

    yield base_url, fake

    server.should_exit = True
    thread.join(timeout=5)
