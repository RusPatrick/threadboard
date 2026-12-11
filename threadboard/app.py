"""One process: MCP endpoint for Claude, JSON API and page for the owner."""
from __future__ import annotations

import hmac
import os
from pathlib import Path

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, PlainTextResponse, RedirectResponse
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from .mcp_tools import build_mcp
from .store import BoardError, Store

STATIC = Path(__file__).parent / "static"


def create_app(db_path: str | None = None, default_project: str | None = None,
               mcp_token: str | None = None, web_token: str | None = None,
               public_port: int | None = None) -> Starlette:
    db_path = db_path or os.environ.get("THREADBOARD_DB", "/data/threadboard.db")
    default_project = default_project or os.environ.get("THREADBOARD_PROJECT", "main")
    mcp_token = mcp_token if mcp_token is not None else os.environ.get("THREADBOARD_MCP_TOKEN", "")
    web_token = web_token if web_token is not None else os.environ.get("THREADBOARD_WEB_TOKEN", "")
    if public_port is None and os.environ.get("THREADBOARD_PUBLIC_PORT"):
        public_port = int(os.environ["THREADBOARD_PUBLIC_PORT"])

    store = Store(db_path)
    mcp = build_mcp(store, default_project)
    # host=0.0.0.0 turns off the SDK's localhost-only Host check; access is guarded by the tokens below
    app = mcp.streamable_http_app(streamable_http_path="/mcp", host="0.0.0.0", stateless_http=True,
                                  json_response=True)
    app.state.store = store

    def same(a: str, b: str) -> bool:
        return hmac.compare_digest(a.encode(), b.encode())

    def web_ok(request: Request) -> bool:
        return not web_token or same(request.cookies.get("tb_key", ""), web_token)

    def P(request: Request) -> str:
        return request.query_params.get("project") or default_project

    async def guard(request: Request, fn):
        if not web_ok(request):
            return JSONResponse({"error": "нужен ключ: открой /login?key=..."}, status_code=401)
        try:
            return await fn()
        except BoardError as e:
            return JSONResponse({"error": str(e)}, status_code=400)

    async def index(request: Request):
        if not web_ok(request):
            return PlainTextResponse("Открой /login?key=<THREADBOARD_WEB_TOKEN>", status_code=401)
        return FileResponse(STATIC / "index.html")

    async def login(request: Request):
        key = request.query_params.get("key", "")
        if web_token and not same(key, web_token):
            return PlainTextResponse("Неверный ключ", status_code=401)
        r = RedirectResponse("/", status_code=303)
        r.set_cookie("tb_key", key, httponly=True, samesite="strict", max_age=3600 * 24 * 365)
        return r

    async def health(request: Request):
        return JSONResponse({"ok": True})

    async def rev(request: Request):
        return await guard(request, lambda: _json({"rev": store.rev()}))

    async def state(request: Request):
        async def run():
            p = P(request)
            return JSONResponse({
                "project": p,
                "projects": sorted(set(store.projects()) | {default_project}),
                "rev": store.rev(),
                "counts": store.counts(p),
                "lanes": store.lanes(p),
                "cards": store.list_cards(p, limit=100000),
                "inbox": store.recent_inbox(p, 40),
                "threads": store.threads(p),
            })
        return await guard(request, run)

    async def card(request: Request):
        cid = int(request.path_params["cid"])
        async def run():
            c = store.get_card(cid)
            c["history"] = store.history(cid, 50)
            c["ancestry"] = store.ancestry(cid)
            c["children"] = store.children(cid)
            return JSONResponse(c)
        return await guard(request, run)

    async def action(request: Request):
        cid = int(request.path_params["cid"])
        async def run():
            body = await request.json()
            return JSONResponse(store.owner_action(cid, body.get("action", ""), body.get("text", ""), body.get("answers")))
        return await guard(request, run)

    async def check(request: Request):
        cid = int(request.path_params["cid"])
        async def run():
            body = await request.json()
            return JSONResponse(store.owner_check(cid, int(body["index"]), bool(body["done"])))
        return await guard(request, run)

    async def move(request: Request):
        cid = int(request.path_params["cid"])
        async def run():
            body = await request.json()
            store.owner_move(cid, body.get("direction", ""))
            return JSONResponse({"ok": True})
        return await guard(request, run)

    async def new_card(request: Request):
        async def run():
            body = await request.json()
            kind = body.get("kind", "idea")
            if kind not in ("idea", "task"):
                raise BoardError("С доски можно завести идею или задачу.")
            c = store.create_card(P(request), "owner", kind, body.get("title", ""),
                                  owner_words=body.get("text", ""), origin=body.get("origin", "") or "с доски",
                                  parent_id=body.get("parent_id"), force=bool(body.get("force")))
            return JSONResponse(c)
        return await guard(request, run)

    async def note(request: Request):
        async def run():
            body = await request.json()
            iid = store.owner_note(P(request), body.get("text", ""), body.get("card_id"), body.get("to") or None)
            return JSONResponse({"id": iid})
        return await guard(request, run)

    async def lane_hidden(request: Request):
        lid = int(request.path_params["lid"])
        async def run():
            body = await request.json()
            return JSONResponse(store.set_lane_hidden(lid, bool(body.get("hidden"))))
        return await guard(request, run)

    routes = [
        Route("/", index),
        Route("/login", login),
        Route("/health", health),
        Route("/api/rev", rev),
        Route("/api/state", state),
        Route("/api/cards", new_card, methods=["POST"]),
        Route("/api/cards/{cid:int}", card),
        Route("/api/cards/{cid:int}/action", action, methods=["POST"]),
        Route("/api/cards/{cid:int}/check", check, methods=["POST"]),
        Route("/api/cards/{cid:int}/move", move, methods=["POST"]),
        Route("/api/note", note, methods=["POST"]),
        Route("/api/lanes/{lid:int}/hidden", lane_hidden, methods=["POST"]),
        Mount("/static", StaticFiles(directory=STATIC), name="static"),
    ]
    app.router.routes[0:0] = routes

    if public_port:
        if not mcp_token:
            raise SystemExit("THREADBOARD_PUBLIC_PORT требует THREADBOARD_MCP_TOKEN: наружу без ключа не выпускаем.")

        class PublicOnlyMcp:
            """The port meant for a tunnel serves only /mcp and /health, never the owner's page or API."""

            def __init__(self, asgi):
                self.asgi = asgi

            async def __call__(self, scope, receive, send):
                if scope["type"] == "http" and (scope.get("server") or (None, None))[1] == public_port:
                    path = scope["path"]
                    if not (path == "/health" or path == "/mcp" or path.startswith("/mcp/")):
                        await PlainTextResponse("not found", status_code=404)(scope, receive, send)
                        return
                await self.asgi(scope, receive, send)

        app.add_middleware(PublicOnlyMcp)

    if mcp_token:

        class McpAuth:
            def __init__(self, asgi):
                self.asgi = asgi

            async def __call__(self, scope, receive, send):
                if scope["type"] == "http" and scope["path"].startswith("/mcp"):
                    req = Request(scope)
                    auth = req.headers.get("authorization", "")
                    key = req.query_params.get("key", "")
                    given = auth[7:] if auth.lower().startswith("bearer ") else key
                    if not same(given, mcp_token):
                        await PlainTextResponse("unauthorized", status_code=401)(scope, receive, send)
                        return
                await self.asgi(scope, receive, send)

        app.add_middleware(McpAuth)
    return app


async def _json(d):
    return JSONResponse(d)


def main() -> None:
    import asyncio

    import uvicorn

    host = os.environ.get("THREADBOARD_HOST", "0.0.0.0")
    port = int(os.environ.get("THREADBOARD_PORT", "8787"))
    public_port = int(os.environ.get("THREADBOARD_PUBLIC_PORT") or 0) or None
    app = create_app(public_port=public_port)
    servers = [uvicorn.Server(uvicorn.Config(app, host=host, port=port, log_level="info"))]
    if public_port:
        # second listener for the tunnel; the first one owns the app lifespan
        servers.append(uvicorn.Server(uvicorn.Config(app, host=host, port=public_port, log_level="info", lifespan="off")))

    async def run():
        await asyncio.gather(*(s.serve() for s in servers))

    asyncio.run(run())


if __name__ == "__main__":
    main()
