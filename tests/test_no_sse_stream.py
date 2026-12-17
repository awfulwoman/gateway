from __future__ import annotations
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.testclient import TestClient
from gateway.main import NoSseStreamMiddleware


async def _ok(request):
    return JSONResponse({"ok": True})


def _client() -> TestClient:
    app = Starlette(routes=[
        Route("/mcp", _ok, methods=["GET", "POST"]),
        Route("/v1/thing", _ok, methods=["GET"]),
    ])
    return TestClient(NoSseStreamMiddleware(app))


def test_get_mcp_returns_405_with_allow_post():
    r = _client().get("/mcp")
    assert r.status_code == 405
    assert r.headers["allow"] == "POST"


def test_post_mcp_passes_through():
    assert _client().post("/mcp").status_code == 200


def test_get_other_path_passes_through():
    assert _client().get("/v1/thing").status_code == 200


async def test_non_http_scope_passes_through():
    calls = []

    async def app(scope, receive, send):
        calls.append(scope["type"])

    await NoSseStreamMiddleware(app)({"type": "lifespan"}, None, None)
    assert calls == ["lifespan"]


def test_v1_reminders_api_is_gone():
    """gateway#1: the /v1 sync API was removed; only /mcp is served."""
    from gateway.config import Config
    from gateway.main import create_server
    mcp = create_server(Config(_env_file=None))
    paths = {getattr(r, "path", "") for r in mcp.streamable_http_app().routes}
    assert not any(p.startswith("/v1") for p in paths), paths
