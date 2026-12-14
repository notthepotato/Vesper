"""HTTP API that the iPhone Shortcut, the CYBERDECK page (and later, room speakers) talk to."""

from __future__ import annotations

import hmac
import json
import logging
from dataclasses import asdict

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response
from starlette.routing import Route

from .brain import Brain
from .config import Settings

log = logging.getLogger("vesper.server")

MAX_TEXT_CHARS = 4000


def create_app(settings: Settings, brain: Brain) -> Starlette:
    def authorized(request: Request) -> bool:
        header = request.headers.get("authorization", "")
        supplied = header[7:].strip() if header.lower().startswith("bearer ") else ""
        return bool(supplied) and hmac.compare_digest(supplied.encode(), settings.token.encode())

    async def health(request: Request) -> Response:
        return JSONResponse({"ok": True, "name": settings.name})

    async def ask(request: Request) -> Response:
        if not authorized(request):
            return JSONResponse({"error": "unauthorized"}, status_code=401)

        raw = (await request.body()).decode("utf-8", errors="replace")
        new = request.query_params.get("new", "").lower() in {"1", "true", "yes"}
        text = raw
        if "json" in request.headers.get("content-type", "") or raw.lstrip().startswith("{"):
            try:
                body = json.loads(raw or "{}")
            except json.JSONDecodeError:
                return JSONResponse({"error": "body isn't valid JSON"}, status_code=400)
            if not isinstance(body, dict):
                return JSONResponse({"error": 'send {"text": "..."}'}, status_code=400)
            text = str(body.get("text") or "")
            new = new or bool(body.get("new_conversation"))

        text = text.strip()
        if not text:
            return JSONResponse({"error": "no text"}, status_code=400)
        if len(text) > MAX_TEXT_CHARS:
            return JSONResponse({"error": f"text over {MAX_TEXT_CHARS} characters"}, status_code=413)

        result = await brain.ask(text, new_conversation=new)
        if request.query_params.get("format") == "text":
            return PlainTextResponse(result.reply)
        return JSONResponse(asdict(result))

    async def status(request: Request) -> Response:
        if not authorized(request):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        return JSONResponse(brain.status())

    async def reset(request: Request) -> Response:
        if not authorized(request):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        await brain.reset()
        return JSONResponse({"ok": True})

    return Starlette(
        routes=[
            Route("/health", health, methods=["GET"]),
            Route("/ask", ask, methods=["POST"]),
            Route("/status", status, methods=["GET"]),
            Route("/reset", reset, methods=["POST"]),
        ]
    )
