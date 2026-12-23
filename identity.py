"""External identities, ephemeral OAuth flows and opaque application sessions."""

import base64
import hashlib
import secrets
import time
from dataclasses import dataclass
from typing import Protocol
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx2 as httpx
from authlib.integrations.base_client.errors import OAuthError
from authlib.integrations.httpx_client import AsyncOAuth2Client
from authlib.oauth2 import OAuth2Error
from fastapi import HTTPException, Request
from joserfc import jwt
from joserfc.errors import JoseError
from joserfc.jwk import KeySet
from pydantic import BaseModel, Field
from sqlalchemy import delete, insert, select, update
from starlette.concurrency import run_in_threadpool

from storage import flows, sessions, users

SESSION = "interlink_session"
CONTEXT_HEADER = "X-Interlink-Context"
CONTEXT_CHANGED = "X-Interlink-Context-Changed"
FLOW = "interlink_flow"
SESSION_AGE = 8 * 3600
FLOW_AGE = 600
GOOGLE_AUTH = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN = "https://oauth2.googleapis.com/token"
GOOGLE_JWKS = "https://www.googleapis.com/oauth2/v3/certs"


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


@dataclass(frozen=True)
class Account:
    provider: str
    subject: str
    name: str
    email: str | None = None


class IdentityProvider(Protocol):
    key: str
    local_names: tuple[str, ...]

    def local(self, name: str) -> Account: ...

    async def begin(self, callback, flow, scope) -> str: ...

    async def exchange(self, callback, flow, code) -> tuple[Account, dict]: ...


class LocalIdentity:
    key = "local"
    local_names = ("Maya Chen", "Jon Bell", "Riley Park")

    def local(self, name):
        if name not in self.local_names:
            raise HTTPException(400, "Choose a listed development account.")
        return Account(self.key, name, name)

    async def begin(self, callback, flow, scope):
        raise HTTPException(404, "External sign-in is unavailable.")

    async def exchange(self, callback, flow, code):
        raise HTTPException(404, "External sign-in is unavailable.")


def verify_google(token, keys, client_id, nonce, access_token=None):
    try:
        claims = jwt.decode(token, KeySet.import_key_set(keys), algorithms=["RS256"]).claims
        jwt.JWTClaimsRegistry(
            leeway=30,
            exp={"essential": True},
            iat={"essential": True},
            iss={"essential": True, "values": ["https://accounts.google.com", "accounts.google.com"]},
            sub={"essential": True},
        ).validate(claims)
        audience = claims.get("aud")
        if not isinstance(audience, list):
            audience = [audience]
        subject = claims["sub"]
        authorized_party = claims.get("azp")
        if (
            audience != [client_id]
            and (client_id not in audience or authorized_party != client_id)
            or authorized_party is not None
            and authorized_party != client_id
            or not isinstance(subject, str)
            or not subject
            or len(subject) > 255
            or claims.get("nonce") != nonce
        ):
            raise ValueError("Google claims do not match this flow.")
        if "at_hash" in claims:
            # OIDC Core 3.1.3.8 binds the access token to this RS256 identity token.
            if not isinstance(access_token, str) or not access_token.isascii():
                raise ValueError("Missing access token.")
            half_hash = hashlib.sha256(access_token.encode("ascii")).digest()[:16]
            expected = base64.urlsafe_b64encode(half_hash).rstrip(b"=").decode("ascii")
            if claims["at_hash"] != expected:
                raise ValueError("Mismatched Google access token.")
        name = claims.get("name")
        email = claims.get("email")
        return Account(
            "google",
            subject,
            (name.strip()[:80] if isinstance(name, str) else "") or "Google user",
            email[:254] if claims.get("email_verified") is True and isinstance(email, str) else None,
        )
    except (JoseError, ValueError, TypeError, KeyError):
        raise HTTPException(401, "Google could not verify this sign-in.") from None


class GoogleIdentity:
    key = "google"
    local_names = ()

    def __init__(self, client_id, client_secret, transport=None):
        self.client_id, self.secret, self.transport = client_id, client_secret, transport

    def local(self, name):
        raise HTTPException(404, "Development sign-in is unavailable.")

    def client(self, callback, **kwargs):
        return AsyncOAuth2Client(
            self.client_id,
            self.secret,
            redirect_uri=callback,
            code_challenge_method="S256",
            token_endpoint_auth_method="client_secret_post",
            timeout=8,
            transport=self.transport,
            **kwargs,
        )

    async def begin(self, callback, flow, scope):
        async with self.client(callback, scope=scope) as client:
            url, _ = client.create_authorization_url(
                GOOGLE_AUTH,
                state=flow["state"],
                nonce=flow["nonce"],
                code_verifier=flow["verifier"],
            )
        return url

    async def exchange(self, callback, flow, code):
        try:
            async with self.client(callback) as client:
                token = await client.fetch_token(GOOGLE_TOKEN, code=code, code_verifier=flow["verifier"])
            async with httpx.AsyncClient(timeout=8, transport=self.transport) as client:
                reply = await client.get(GOOGLE_JWKS)
                reply.raise_for_status()
                keys = reply.json()
        except (httpx.HTTPError, OAuthError, OAuth2Error, ValueError, TypeError):
            raise HTTPException(502, "Google sign-in is temporarily unavailable.") from None
        if not isinstance(token.get("id_token"), str):
            raise HTTPException(401, "Google did not return an identity token.")
        return verify_google(
            token["id_token"], keys, self.client_id, flow["nonce"], token.get("access_token")
        ), token


class ProfileEdit(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    bio: str = Field(max_length=240)
    timezone: str = Field(max_length=64)


def public_profile(row, online=False):
    return {field: row[field] for field in ("id", "name", "bio")} | {"online": online}


class Identity:
    def __init__(self, store, provider: IdentityProvider, origin, secure):
        self.store, self.provider, self.origin, self.secure = store, provider, origin, secure

    @staticmethod
    def session_key(request):
        return digest(request.cookies.get(SESSION, ""))

    def lookup(self, key):
        with self.store.read() as conn:
            return (
                conn.execute(
                    select(users, sessions.c.expires)
                    .join(sessions, sessions.c.user == users.c.id)
                    .where(
                        sessions.c.digest == key,
                        sessions.c.expires > int(time.time()),
                        users.c.provider == self.provider.key,
                    )
                )
                .mappings()
                .first()
            )

    @staticmethod
    def context(key):
        # A separate equality marker. Only the HttpOnly cookie authenticates requests.
        return digest("interlink-context:" + key)

    def require_session(self, key):
        row = self.lookup(key)
        if row is None:
            raise HTTPException(401, "Sign in to continue.")
        return row

    def user(self, request: Request):
        key = self.session_key(request)
        row = self.require_session(key)
        expected = request.headers.get(CONTEXT_HEADER)
        if expected is not None or request.method not in {"GET", "HEAD", "OPTIONS"}:
            if expected != self.context(key):
                raise HTTPException(
                    409,
                    "Your sign-in changed. Check your account before continuing.",
                    headers={CONTEXT_CHANGED: "1"},
                )
        return row

    def seed(self):
        with self.store.write() as conn:
            for name in self.provider.local_names:
                account = self.provider.local(name)
                known = conn.scalar(
                    select(users.c.id).where(
                        users.c.provider == account.provider, users.c.subject == account.subject
                    )
                )
                if known is None:
                    conn.execute(
                        insert(users).values(
                            id=uuid4().hex,
                            provider=account.provider,
                            subject=account.subject,
                            name=account.name,
                        )
                    )

    def login(self, request, response, account):
        raw = secrets.token_urlsafe(32)
        now = int(time.time())
        with self.store.write() as conn:
            conn.execute(
                delete(sessions).where(
                    (sessions.c.expires <= now) | (sessions.c.digest == self.session_key(request))
                )
            )
            user = conn.scalar(
                select(users.c.id).where(
                    users.c.provider == account.provider, users.c.subject == account.subject
                )
            )
            if user is None:
                user = uuid4().hex
                conn.execute(
                    insert(users).values(
                        id=user,
                        provider=account.provider,
                        subject=account.subject,
                        name=account.name,
                        email=account.email,
                    )
                )
            elif account.provider == "google":
                conn.execute(update(users).where(users.c.id == user).values(email=account.email))
            conn.execute(insert(sessions).values(digest=digest(raw), user=user, expires=now + SESSION_AGE))
        self.cookie(response, SESSION, raw, SESSION_AGE)

    def sign_out(self, request, response):
        with self.store.write() as conn:
            conn.execute(delete(sessions).where(sessions.c.digest == self.session_key(request)))
        response.delete_cookie(SESSION, secure=self.secure, httponly=True, samesite="lax")

    def cookie(self, response, name, value, age):
        response.set_cookie(name, value, max_age=age, httponly=True, secure=self.secure, samesite="lax")

    def profile(self, actor, change=None):
        if change is not None:
            name = change.name.strip()
            try:
                ZoneInfo(change.timezone)
                if not name:
                    raise ValueError
            except (ZoneInfoNotFoundError, ValueError):
                raise HTTPException(422, "Enter a name and a valid IANA time zone.") from None
            with self.store.write() as conn:
                conn.execute(
                    update(users)
                    .where(users.c.id == actor["id"])
                    .values(
                        name=name,
                        bio=change.bio.strip(),
                        timezone=change.timezone,
                    )
                )
        with self.store.read() as conn:
            row = conn.execute(select(users).where(users.c.id == actor["id"])).mappings().one()
        return public_profile(row) | {"timezone": row["timezone"]}

    async def begin(self, purpose, request, response, *, scope, session=None):
        browser = secrets.token_urlsafe(32)
        flow = {key: secrets.token_urlsafe(32) for key in ("state", "nonce", "verifier")}
        now = int(time.time())
        url = await self.provider.begin(self.origin + "/auth/callback", flow, scope)
        await run_in_threadpool(self.save_flow, request, flow, browser, purpose, session, now)
        self.cookie(response, FLOW, browser, FLOW_AGE)
        return {"url": url}

    def save_flow(self, request, flow, browser, purpose, session, now):
        with self.store.write() as conn:
            conn.execute(
                delete(flows).where(
                    (flows.c.expires <= now) | (flows.c.digest == digest(request.cookies.get(FLOW, "")))
                )
            )
            conn.execute(
                insert(flows).values(
                    **flow, digest=digest(browser), purpose=purpose, session=session, expires=now + FLOW_AGE
                )
            )

    def consume(self, request, state):
        now = int(time.time())
        with self.store.write() as conn:
            flow = (
                conn.execute(
                    delete(flows)
                    .where(
                        flows.c.digest == digest(request.cookies.get(FLOW, "")),
                        flows.c.expires > now,
                    )
                    .returning(flows)
                )
                .mappings()
                .first()
            )
        if not flow or not state.isascii() or not secrets.compare_digest(flow["state"], state):
            raise HTTPException(400, "This sign-in request is invalid or expired. Start again.")
        if flow["session"] and flow["session"] != self.session_key(request):
            raise HTTPException(401, "Your session changed. Start again.")
        return flow
