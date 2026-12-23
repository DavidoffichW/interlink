"""Interlink's process entry point and service composition."""

import os
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import (
    Body,
    Depends,
    FastAPI,
    HTTPException,
    Query,
    Request,
    Response,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from starlette.concurrency import run_in_threadpool
from starlette.middleware.trustedhost import TrustedHostMiddleware

from identity import CONTEXT_HEADER, FLOW, GoogleIdentity, Identity, LocalIdentity, ProfileEdit
from messaging import ConversationDraft, MessageDraft, Messaging, SocketHub
from scheduling import (
    CALENDAR_SCOPE,
    CalendarRequest,
    Decision,
    GoogleCalendar,
    ICalendar,
    Proposal,
    Scheduling,
)
from storage import Storage, StorageBusy


@dataclass(frozen=True)
class Settings:
    origin: str = "http://127.0.0.1:8000"
    database: Path = Path(".local/interlink.sqlite3")
    identity: str = "local"
    calendar: str = "ics"
    client_id: str = ""
    client_secret: str = field(default="", repr=False)

    @classmethod
    def load(cls):
        return cls(
            os.getenv("INTERLINK_ORIGIN", cls.origin),
            Path(os.getenv("INTERLINK_DATABASE", str(cls.database))),
            os.getenv("INTERLINK_IDENTITY", cls.identity),
            os.getenv("INTERLINK_CALENDAR", cls.calendar),
            os.getenv("INTERLINK_GOOGLE_CLIENT_ID", ""),
            os.getenv("INTERLINK_GOOGLE_CLIENT_SECRET", ""),
        )

    @property
    def secure(self):
        return urlsplit(self.origin).scheme == "https"

    def validate(self):
        url = urlsplit(self.origin)
        loopback = url.hostname in {"127.0.0.1", "localhost"}
        if (
            any(ord(char) <= 32 or ord(char) >= 127 for char in self.origin)
            or not url.hostname
            or url.username
            or url.password
            or url.query
            or url.fragment
            or url.path
            or not (self.secure or url.scheme == "http" and loopback)
        ):
            raise ValueError("Configure one canonical HTTPS origin or an HTTP loopback origin.")
        if self.identity not in {"local", "google"} or self.identity == "local" and not loopback:
            raise ValueError("Local identities require a loopback origin.")
        if self.identity == "google" and not all((self.client_id, self.client_secret)):
            raise ValueError("Google identity requires a client ID and secret.")
        if self.calendar not in {"ics", "google"} or self.calendar == "google" and self.identity != "google":
            raise ValueError("Google Calendar requires Google identity.")


def create_app(settings=None, *, identity_provider=None, calendar_provider=None):
    settings = settings or Settings.load()
    settings.validate()
    store = Storage(settings.database)
    provider = identity_provider or (
        LocalIdentity()
        if settings.identity == "local"
        else GoogleIdentity(settings.client_id, settings.client_secret)
    )
    identity = Identity(store, provider, settings.origin, settings.secure)
    messaging, hub = Messaging(store), SocketHub()
    scheduling, ics = Scheduling(store), ICalendar()
    external_calendar = calendar_provider or (GoogleCalendar() if settings.calendar == "google" else None)

    @asynccontextmanager
    async def lifespan(app):
        store.initialize()
        identity.seed()
        try:
            yield
        finally:
            store.engine.dispose()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    web = Path(__file__).resolve().parent / "web"

    @app.get("/")
    def workspace():
        return FileResponse(web / "index.html", media_type="text/html")

    @app.get("/assets/{asset}")
    def static_asset(asset: str):
        types = {"style.css": "text/css", "client.js": "text/javascript"}
        if asset not in types or not (web / asset).is_file():
            raise HTTPException(404, "Asset unavailable.")
        return FileResponse(web / asset, media_type=types[asset])

    @app.get("/health")
    def health():
        return {"status": "ok"}

    app.add_middleware(TrustedHostMiddleware, allowed_hosts=[urlsplit(settings.origin).hostname])

    @app.middleware("http")
    async def boundary(request, call_next):
        if settings.identity == "local" and (request.client is None or request.client.host != "127.0.0.1"):
            return JSONResponse(
                {"detail": "Development identities are limited to loopback."}, status_code=403
            )
        if request.method not in {"GET", "HEAD", "OPTIONS"}:
            if request.headers.get("origin") != settings.origin:
                return JSONResponse({"detail": "Request origin is not allowed."}, status_code=403)
            size = request.headers.get("content-length", "")
            if not size.isascii() or not size.isdecimal() or len(size) > 8 or int(size) > 8192:
                return JSONResponse({"detail": "Request body is missing or too large."}, status_code=413)
        response = await call_next(request)
        response.headers.update(
            {
                "Cache-Control": "no-store",
                "Referrer-Policy": "no-referrer",
                "X-Content-Type-Options": "nosniff",
                "Cross-Origin-Resource-Policy": "same-origin",
                "Content-Security-Policy": "default-src 'self'; object-src 'none'; base-uri 'none'; "
                "frame-ancestors 'none'; form-action 'self'; connect-src 'self' "
                + settings.origin.replace("https:", "wss:", 1).replace("http:", "ws:", 1),
            }
        )
        return response

    @app.exception_handler(StorageBusy)
    async def storage_busy(request, error):
        return JSONResponse(
            {"detail": "The database is busy. Check the conversation before trying again."},
            status_code=503,
            headers={"Retry-After": "1"},
        )

    @app.exception_handler(RequestValidationError)
    async def invalid_input(request, error):
        return JSONResponse({"detail": "Check the fields and try again."}, status_code=422)

    @app.get("/auth/options")
    def options():
        return {
            "local": provider.local_names,
            "google": provider.key == "google",
            "calendar": external_calendar is not None,
        }

    @app.post("/auth/local")
    async def local_login(request: Request, name: str = Body(embed=True, max_length=80)):
        response = JSONResponse({"ok": True})
        await run_in_threadpool(identity.login, request, response, provider.local(name))
        hub.revoke(identity.session_key(request))
        return response

    @app.post("/auth/google")
    async def google_start(request: Request, response: Response):
        return await identity.begin("login", request, response, scope="openid email profile")

    @app.get("/auth/callback")
    async def callback(request: Request, state: str = "", code: str = "", error: str = ""):
        response = RedirectResponse("/", status_code=303)
        response.delete_cookie(FLOW, secure=settings.secure, httponly=True, samesite="lax")
        flow_is_calendar = False
        try:
            flow = await run_in_threadpool(identity.consume, request, state)
            flow_is_calendar = flow["purpose"].startswith("calendar:")
            if error or not code or len(code) > 4096:
                raise HTTPException(403, "Google authorization was cancelled or denied.")
            account, tokens = await provider.exchange(settings.origin + "/auth/callback", flow, code)
            if flow["purpose"] == "login":
                await run_in_threadpool(identity.login, request, response, account)
                hub.revoke(identity.session_key(request))
                response.headers["location"] = "/?identity=changed"
            else:
                actor = await run_in_threadpool(identity.require_session, identity.session_key(request))
                if external_calendar is None or (account.provider, account.subject) != (
                    actor["provider"],
                    actor["subject"],
                ):
                    raise HTTPException(403, "Choose the same Google account you used to sign in.")
                _, appointment, invite = flow["purpose"].split(":")
                scopes = tokens.get("scope", "").split()
                if CALENDAR_SCOPE not in scopes:
                    raise HTTPException(403, "Google Calendar permission was declined.")
                event = await run_in_threadpool(scheduling.event, actor["id"], appointment, invite == "1")
                await external_calendar.create(event, tokens.get("access_token"))
                response.headers["location"] = "/?calendar=saved"
        except HTTPException as failure:
            if flow_is_calendar:
                response.headers["location"] = "/?calendar=" + (
                    "denied"
                    if failure.status_code in {401, 403}
                    else "review"
                    if failure.status_code == 409
                    else "unavailable"
                )
                return response
            return JSONResponse(
                {"detail": failure.detail},
                status_code=failure.status_code,
                headers={"Set-Cookie": response.headers["set-cookie"]},
            )
        return response

    @app.post("/auth/logout")
    async def logout(request: Request, response: Response, actor=Depends(identity.user)):
        await run_in_threadpool(identity.sign_out, request, response)
        hub.revoke(identity.session_key(request))
        return {"ok": True}

    @app.get("/api/me")
    def me(request: Request, response: Response, actor=Depends(identity.user)):
        response.headers[CONTEXT_HEADER] = identity.context(identity.session_key(request))
        return identity.profile(actor)

    @app.patch("/api/me")
    def edit_profile(form: ProfileEdit, actor=Depends(identity.user)):
        return identity.profile(actor, form)

    @app.get("/api/people")
    async def people(actor=Depends(identity.user)):
        return await run_in_threadpool(messaging.directory, actor["id"], actor["provider"], hub.online())

    @app.get("/api/conversations")
    async def channels(actor=Depends(identity.user)):
        result = await run_in_threadpool(messaging.list, actor["id"], hub.online())
        hub.watch(actor["id"], (item["peer"]["id"] for item in result))
        return result

    @app.post("/api/conversations")
    async def open_channel(form: ConversationDraft, actor=Depends(identity.user)):
        channel = await run_in_threadpool(messaging.open, actor["id"], form.peer)
        hub.watch_pair(actor["id"], form.peer)
        hub.publish((actor["id"], form.peer), {"type": "conversation"})
        return {"id": channel}

    @app.get("/api/conversations/{channel}/messages")
    def history(channel: str, before: int | None = Query(None, ge=1), actor=Depends(identity.user)):
        return messaging.history(actor["id"], channel, before)

    @app.post("/api/conversations/{channel}/messages", status_code=201)
    async def send(channel: str, draft: MessageDraft, actor=Depends(identity.user)):
        message, peers = await run_in_threadpool(messaging.send, actor["id"], channel, draft.text)
        hub.publish(peers, {"type": "message", "message": message})
        return message

    @app.websocket("/live")
    async def live(socket: WebSocket):
        if socket.headers.get("origin") != settings.origin or (
            settings.identity == "local" and (socket.client is None or socket.client.host != "127.0.0.1")
        ):
            await socket.close(code=1008)
            return
        session = identity.session_key(socket)
        revision = hub.session_revision
        actor = await run_in_threadpool(identity.lookup, session)
        if actor is None or revision != hub.session_revision:
            with suppress(WebSocketDisconnect, OSError):
                await socket.close(code=1008)
            return

        async def lookup():
            return await run_in_threadpool(identity.lookup, session)

        await hub.serve(socket, session, identity.context(session), lookup)

    @app.get("/api/conversations/{channel}/appointments")
    def appointments(channel: str, actor=Depends(identity.user)):
        return scheduling.list(actor["id"], channel)

    @app.post("/api/conversations/{channel}/appointments", status_code=201)
    async def propose(channel: str, form: Proposal, actor=Depends(identity.user)):
        appointment, peers = await run_in_threadpool(scheduling.propose, actor["id"], channel, form)
        hub.publish(peers, {"type": "appointment", "channel": channel})
        return appointment

    @app.post("/api/appointments/{appointment}/decision")
    async def decide(appointment: str, form: Decision, actor=Depends(identity.user)):
        result, peers = await run_in_threadpool(scheduling.decide, actor["id"], appointment, form)
        hub.publish(peers, {"type": "appointment", "channel": result["conversation"]})
        return result

    @app.get("/api/appointments/{appointment}/calendar.ics")
    async def download(appointment: str, actor=Depends(identity.user)):
        event = await run_in_threadpool(scheduling.event, actor["id"], appointment)
        return await ics.create(event)

    @app.post("/api/appointments/{appointment}/google")
    async def calendar_start(
        appointment: str,
        form: CalendarRequest,
        request: Request,
        response: Response,
        actor=Depends(identity.user),
    ):
        if external_calendar is None:
            raise HTTPException(404, "Google Calendar is unavailable. Download an .ics file.")
        await run_in_threadpool(scheduling.event, actor["id"], appointment, form.invite)
        return await identity.begin(
            f"calendar:{appointment}:{int(form.invite)}",
            request,
            response,
            scope=f"openid {CALENDAR_SCOPE}",
            session=identity.session_key(request),
        )

    return app


if __name__ == "__main__":
    import uvicorn

    port = urlsplit(Settings.load().origin).port or 8000
    uvicorn.run(
        create_app(),
        host="127.0.0.1",
        port=port,
        access_log=False,
        proxy_headers=False,
        ws_max_size=4096,
        ws_max_queue=4,
    )
