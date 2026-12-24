"""HTTP API that the iPhone Shortcut, the CYBERDECK page (and later, room speakers) talk to."""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import inspect
import json
import logging
from dataclasses import asdict

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response
from starlette.routing import Route

from .config import Settings
from .pc import is_near, on_tailscale

log = logging.getLogger("vesper.server")

MAX_TEXT_CHARS = 4000
MAX_PC_BYTES = 64_000


def create_app(settings: Settings, brain) -> Starlette:
    """brain: a Router (normal) or a bare Brain; both have ask(), reset() and status()."""

    def authorized(request: Request) -> bool:
        header = request.headers.get("authorization", "")
        supplied = header[7:].strip() if header.lower().startswith("bearer ") else ""
        return bool(supplied) and hmac.compare_digest(supplied.encode(), settings.token.encode())

    def near(request: Request) -> bool:
        forwarded = any(h in request.headers for h in ("x-forwarded-for", "forwarded", "cf-connecting-ip"))
        return is_near(request.client.host if request.client else "", forwarded, on_tailscale())

    def spoken(st: dict, request: Request) -> dict:
        """What was said out loud, minus what a PC command printed if the asker is on plain Wi-Fi."""
        if near(request):
            return st
        return {**st, "exchanges": [{**e, "reply": "(only shown on the deck)"} if e.get("private") else e for e in st["exchanges"]]}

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

        where = {}
        if "near" in inspect.signature(brain.ask).parameters:
            where["near"] = near(request)
        result = await brain.ask(text, new_conversation=new, **where)
        if request.query_params.get("format") == "text":
            return PlainTextResponse(result.reply)
        return JSONResponse(asdict(result))

    async def status(request: Request) -> Response:
        if not authorized(request):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        st = brain.status()
        if inspect.isawaitable(st):
            st = await st
        if isinstance(st.get("voice"), dict):
            st["voice"] = spoken(st["voice"], request)
        return JSONResponse(st)

    async def events(request: Request) -> Response:
        """Reminders and printer alerts since ?after=<id>, for the CYBERDECK page."""
        if not authorized(request):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        alerts = getattr(brain, "alerts", None)
        if alerts is None:
            return JSONResponse({"events": [], "last": 0})
        try:
            after = int(request.query_params.get("after", "0"))
        except ValueError:
            after = 0
        return JSONResponse({"events": alerts.events_after(after), "last": alerts.last_event_id})

    async def mesh(request: Request) -> Response:
        """CYBERDECK checks in here with the mesh chat and node list, and picks up messages to send."""
        if not authorized(request):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        hub = getattr(brain, "mesh", None)
        if hub is None:
            return JSONResponse({"error": "no mesh support"}, status_code=404)
        try:
            body = json.loads(await request.body() or b"{}")
        except ValueError:
            body = None
        if not isinstance(body, dict):
            return JSONResponse({"error": "body isn't a JSON object"}, status_code=400)
        return JSONResponse(hub.update(body))

    async def pc(request: Request) -> Response:
        """VESPER PC asks here for something to do. Signed and encrypted with its own key, both ways, instead of the token."""
        hub = getattr(brain, "pc", None)
        if hub is None or not hub.key:
            return JSONResponse({"error": "PC control isn't set up; run pc.sh"}, status_code=404)
        raw = b""
        async for chunk in request.stream():
            raw += chunk
            if len(raw) > MAX_PC_BYTES:
                return JSONResponse({"error": "too big"}, status_code=413)
        try:
            out, seal = await hub.handle(raw, request.headers.get("x-vesper-sign", ""), request.client.host if request.client else "")
        except PermissionError:
            return JSONResponse({"error": "wrong pairing code"}, status_code=403)
        except ValueError:
            return JSONResponse({"error": "bad request"}, status_code=400)
        return Response(out, media_type="application/octet-stream", headers={"X-Vesper-Sign": seal})

    async def voice(request: Request) -> Response:
        """Push to talk: {"action": "listen"} or {"action": "stop"}. GET says what it's doing."""
        if not authorized(request):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        v = getattr(brain, "voice", None)
        if v is None:
            return JSONResponse({"error": "voice isn't set up; run voice.sh"}, status_code=404)
        if request.method == "POST":
            try:
                body = json.loads(await request.body() or b"{}")
            except ValueError:
                body = None
            action = body.get("action") if isinstance(body, dict) else None
            if action not in ("listen", "stop"):
                return JSONResponse({"error": 'send {"action": "listen"} or {"action": "stop"}'}, status_code=400)
            getattr(v, action)()
        return JSONResponse(spoken(v.status(), request))

    async def reset(request: Request) -> Response:
        if not authorized(request):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        await brain.reset()
        return JSONResponse({"ok": True})

    @contextlib.asynccontextmanager
    async def lifespan(app):
        tasks = []
        # load the local model in the background so the first question doesn't wait for it
        if hasattr(brain, "warm"):
            tasks.append(asyncio.create_task(brain.warm()))
        alerts = getattr(brain, "alerts", None)
        if alerts is not None:
            tasks.append(asyncio.create_task(alerts.run()))  # reminders and printer alerts
        room = getattr(brain, "room", None)
        if room is not None:
            tasks.append(asyncio.create_task(room.run()))
        talk = getattr(brain, "voice", None)
        if talk is not None:
            talk.start(asyncio.get_running_loop())
        yield
        if talk is not None:
            await asyncio.to_thread(talk.close)
        for task in tasks:
            if not task.done():
                task.cancel()

    return Starlette(
        lifespan=lifespan,
        routes=[
            Route("/health", health, methods=["GET"]),
            Route("/ask", ask, methods=["POST"]),
            Route("/status", status, methods=["GET"]),
            Route("/reset", reset, methods=["POST"]),
            Route("/pc", pc, methods=["POST"]),
            Route("/events", events, methods=["GET"]),
            Route("/mesh", mesh, methods=["POST"]),
            Route("/voice", voice, methods=["GET", "POST"]),
        ]
    )
