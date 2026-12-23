"""Interlink's process entry point and service composition."""

import os
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import FastAPI

from storage import Storage


@dataclass(frozen=True)
class Settings:
    origin: str = "http://127.0.0.1:8000"
    database: Path = Path(".local/interlink.sqlite3")
    identity: str = "local"
    calendar: str = "ics"
    client_id: str = ""
    client_secret: str = ""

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
        loopback = url.hostname in {"127.0.0.1", "localhost", "::1"}
        if (
            not url.hostname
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


def create_app(settings=None):
    settings = settings or Settings.load()
    settings.validate()
    store = Storage(settings.database)

    @asynccontextmanager
    async def lifespan(app):
        store.initialize()
        yield
        store.engine.dispose()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    @app.get("/health")
    def health():
        return {"status": "ok"}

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
