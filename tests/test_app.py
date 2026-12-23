import asyncio
import base64
import hashlib
import json
import sqlite3
import time
from dataclasses import replace
from urllib.parse import parse_qs, urlsplit

import httpx2 as httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from icalendar import Calendar
from joserfc import jwt
from joserfc.jwk import RSAKey
from starlette.websockets import WebSocketDisconnect
from websockets.exceptions import ConnectionClosed
from websockets.sync.client import connect

from app import Settings, create_app
from identity import SESSION, GoogleIdentity, LocalIdentity, verify_google
from messaging import Connection, SocketHub
from scheduling import CALENDAR_SCOPE, CalendarEvent, GoogleCalendar

ORIGIN = "http://127.0.0.1:8000"
POST = {"Origin": ORIGIN}
PROPOSAL = {"title": "Design review", "starts": "2027-01-15T14:30:00+03:00", "minutes": 45}


@pytest.fixture
def settings(tmp_path):
    return Settings(database=tmp_path / "test.sqlite3")


@pytest.fixture
def client(settings):
    with TestClient(create_app(settings), base_url=ORIGIN, client=("127.0.0.1", 51000)) as client:
        yield client


def login(client, name):
    origin = str(client.base_url).rstrip("/")
    response = client.post("/auth/local", headers={"Origin": origin}, json={"name": name})
    assert response.status_code == 200
    token = client.cookies[SESSION]
    assert "HttpOnly" in response.headers["set-cookie"]
    client.cookies.clear()
    headers = {"Cookie": f"{SESSION}={token}", "Origin": origin}
    headers["X-Interlink-Context"] = client.get("/api/me", headers=headers).headers["X-Interlink-Context"]
    return headers


def get_me(client, auth):
    return client.get("/api/me", headers=auth).json()


def open_channel(client, actor, peer):
    response = client.post("/api/conversations", headers=actor, json={"peer": get_me(client, peer)["id"]})
    assert response.status_code == 200
    return response.json()["id"]


@pytest.fixture
def room(client):
    maya, jon, riley = [login(client, name) for name in LocalIdentity.local_names]
    return maya, jon, riley, open_channel(client, maya, jon)


def test_non_loopback_local_request_denied(settings):
    with TestClient(create_app(settings), base_url=ORIGIN, client=("192.0.2.1", 51000)) as remote:
        assert remote.get("/auth/options").status_code == 403
        with pytest.raises(WebSocketDisconnect):
            with remote.websocket_connect(ORIGIN.replace("http", "ws", 1) + "/live", headers=POST):
                pytest.fail("A remote peer reached local development identity.")


def test_invalid_origin_and_host(client):
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect(ORIGIN.replace("http", "ws", 1) + "/live", headers=POST):
            pytest.fail("Missing session was accepted.")
    assert client.get("/api/me").status_code == 401
    assert client.post("/auth/local", json={"name": "Maya Chen"}).status_code == 403
    assert (
        client.post("/auth/local", headers=POST | {"Host": "elsewhere.invalid"}, json={}).status_code == 400
    )
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect(
            ORIGIN.replace("http", "ws", 1) + "/live", headers={"Origin": "http://elsewhere.invalid"}
        ):
            pytest.fail("Wrong origin got a socket")
    with pytest.raises(ValueError, match="loopback"):
        create_app(Settings(origin="https://elsewhere.invalid"))


def test_session_rotation_logout_and_public_projection(client, room):
    maya, jon, _, _ = room
    before = get_me(client, maya)
    assert set(before) == {"id", "name", "bio", "online", "timezone"}
    edited = client.patch(
        "/api/me", headers=maya, json={"name": "Maya C.", "bio": "Design", "timezone": "Asia/Riyadh"}
    )
    assert edited.status_code == 200
    peer = next(p for p in client.get("/api/people", headers=jon).json() if p["id"] == before["id"])
    assert peer == {"name": "Maya C.", "bio": "Design", "online": False, "id": before["id"]}
    client.post("/auth/local", headers=maya, json={"name": "Maya Chen"}).raise_for_status()
    rotated = {"Cookie": f"{SESSION}={client.cookies[SESSION]}", **POST}
    client.cookies.clear()
    rotated["X-Interlink-Context"] = client.get("/api/me", headers=rotated).headers["X-Interlink-Context"]
    assert client.get("/api/me", headers=maya).status_code == 401
    assert get_me(client, rotated)["id"] == before["id"]
    assert client.post("/auth/logout", headers=rotated, json={}).status_code == 200
    assert client.get("/api/me", headers=rotated).status_code == 401
    assert get_me(client, jon)["id"] != before["id"]


def test_context_is_a_guard_and_cannot_authenticate_by_itself(client, room):
    maya, jon, _, _ = room
    marker = {"X-Interlink-Context": maya["X-Interlink-Context"]}
    assert client.get("/api/me", headers=marker).status_code == 401
    rejected = client.patch(
        "/api/me", headers=jon | marker, json={"name": "Wrong actor", "bio": "", "timezone": "UTC"}
    )
    assert rejected.status_code == 409
    assert get_me(client, jon)["name"] == "Jon Bell"
    assert client.post("/auth/logout", headers=jon | marker, json={}).status_code == 409
    assert client.get("/api/me", headers=jon).is_success


def test_provider_change_cannot_reuse_local_sessions(client, settings):
    session = login(client, "Maya Chen")
    google = replace(settings, identity="google", client_id="public-id", client_secret="fixture-only")
    with TestClient(create_app(google), base_url=ORIGIN, client=("127.0.0.1", 51000)) as other:
        assert other.get("/api/me", headers=session).status_code == 401
        assert other.post("/auth/local", headers=POST, json={"name": "Maya Chen"}).status_code == 404


def test_conversation_pair_and_isolation(client, room):
    maya, jon, riley, channel = room
    assert open_channel(client, jon, maya) == channel
    path = f"/api/conversations/{channel}/messages"
    payload = {"text": "<b>hello</b>"}
    assert client.post(path, headers=maya, json=payload).status_code == 201
    assert client.get(path, headers=riley).status_code == 404
    assert client.post(path, headers=riley, json=payload).status_code == 404
    assert client.get("/api/conversations", headers=riley).json() == []
    assert [item["text"] for item in client.get(path, headers=jon).json()["messages"]] == ["<b>hello</b>"]


@pytest.mark.parametrize("text,status", [("   ", 422), ("a" * 2001, 422), ("\x00", 422), ("x" * 9000, 413)])
def test_message_bounds(client, room, text, status):
    maya, _, _, channel = room
    response = client.post(f"/api/conversations/{channel}/messages", headers=maya, json={"text": text})
    assert response.status_code == status
    assert text not in response.text or not text.strip()


def next_event(socket, kind):
    for _ in range(12):
        result = json.loads(socket.recv(timeout=5))
        if result["type"] == kind:
            return result
    pytest.fail(f"Did not receive {kind}")


def test_realtime_two_connections_and_reconnect(live_server):
    with httpx.Client(base_url=live_server, trust_env=False, timeout=5) as client:
        maya, jon, riley = [login(client, name) for name in LocalIdentity.local_names]
        sibling = login(client, "Jon Bell")
        channel = open_channel(client, maya, jon)
        other = open_channel(client, maya, riley)
        path = f"/api/conversations/{channel}/messages"
        url = live_server.replace("http:", "ws:", 1) + "/live"

        def socket_for(actor):
            socket = connect(
                url,
                additional_headers={"Cookie": actor["Cookie"]},
                origin=live_server,
                open_timeout=5,
                close_timeout=3,
                proxy=None,
            )
            socket.send(actor["X-Interlink-Context"])
            return socket

        def online():
            peers = client.get("/api/conversations", headers=maya).json()
            return next(row for row in peers if row["id"] == channel)["peer"]["online"]

        with socket_for(jon) as first:
            assert json.loads(first.recv(timeout=5)) == {"type": "ready"}
            with socket_for(sibling) as second:
                assert json.loads(second.recv(timeout=5)) == {"type": "ready"}
                assert online()
                client.post(
                    f"/api/conversations/{other}/messages", headers=maya, json={"text": "other"}
                ).raise_for_status()
                sent = client.post(path, headers=maya, json={"text": "private"}).json()
                assert next_event(first, "message")["message"] == sent
                assert next_event(second, "message")["message"] == sent
            assert online()
        for _ in range(30):
            if not online():
                break
            time.sleep(0.05)
        assert not online()
        sent = client.post(path, headers=maya, json={"text": "offline"}).json()
        with socket_for(jon) as again:
            assert json.loads(again.recv(timeout=5)) == {"type": "ready"}
            assert client.get(path, headers=jon).json()["messages"][-1] == sent
            client.post("/auth/logout", headers=jon, json={}).raise_for_status()
            with pytest.raises(ConnectionClosed):
                next_event(again, "message")


def test_external_sqlite_writer_fails_closed_and_recovers(client, room, settings):
    maya, jon, _, channel = room
    path = f"/api/conversations/{channel}/messages"
    with sqlite3.connect(settings.database) as other:
        other.execute("BEGIN IMMEDIATE")
        try:
            failed = client.post(path, headers=maya, json={"text": "Blocked by another writer"})
            assert failed.status_code == 503
            assert failed.headers["Retry-After"] == "1"
            assert client.get(path, headers=jon).json()["messages"] == []
        finally:
            other.rollback()
    success = client.post(path, headers=maya, json={"text": "Successful after release"})
    assert success.status_code == 201
    assert client.get(path, headers=jon).json()["messages"] == [success.json()]


def test_history_paginates_and_survives_restart(client, settings, room):
    maya, jon, _, channel = room
    path = f"/api/conversations/{channel}/messages"
    for index in range(53):
        client.post(path, headers=maya, json={"text": str(index)}).raise_for_status()
    with TestClient(create_app(settings), base_url=ORIGIN, client=("127.0.0.1", 51000)) as restarted:
        page = restarted.get(path, headers=jon).json()
        assert [m["text"] for m in page["messages"]] == [str(n) for n in range(3, 53)]
        earlier = restarted.get(path, headers=jon, params={"before": page["older"]}).json()
        assert [m["text"] for m in earlier["messages"]] == ["0", "1", "2"]
        with sqlite3.connect(settings.database) as db:
            assert db.execute("PRAGMA journal_mode").fetchone() == ("wal",)


def propose(client, actor, channel, **overrides):
    return client.post(f"/api/conversations/{channel}/appointments", headers=actor, json=PROPOSAL | overrides)


def test_appointment_permissions_transition_and_ics(client, room):
    maya, jon, riley, channel = room
    appointment = propose(client, maya, channel).json()
    path = f"/api/appointments/{appointment['id']}"
    ics = path + "/calendar.ics"
    decision = path + "/decision"
    accept = {"status": "accepted"}
    assert appointment["starts"] == "2027-01-15T11:30:00+00:00"
    assert client.get(ics, headers=jon).status_code == 409
    assert client.get(ics, headers=riley).status_code == 404
    assert client.post(decision, headers=maya, json=accept).status_code == 403
    assert client.post(decision, headers=jon, json=accept).json()["status"] == "accepted"
    assert client.post(decision, headers=jon, json=accept).status_code == 409
    download = client.get(ics, headers=maya)
    assert download.status_code == 200
    event = Calendar.from_ical(download.content).walk("VEVENT")[0]
    assert event["summary"] == "Design review"
    assert event.decoded("dtstart").isoformat() == "2027-01-15T11:30:00+00:00"
    assert event.decoded("dtend").isoformat() == "2027-01-15T12:15:00+00:00"
    assert "attendee" not in event
    assert download.content == client.get(ics, headers=maya).content


def test_declined_cannot_export(client, room):
    maya, jon, _, channel = room
    appointment = propose(client, maya, channel).json()
    path = f"/api/appointments/{appointment['id']}"
    reject = {"status": "declined"}
    assert (
        client.post(path + "/decision", headers=jon, json=reject | {"invitation_consent": True}).status_code
        == 422
    )
    assert client.post(path + "/decision", headers=jon, json=reject).json()["status"] == "declined"
    assert client.get(path + "/calendar.ics", headers=jon).status_code == 409
    assert client.post(path + "/google", headers=jon, json={}).status_code == 404


@pytest.mark.parametrize(
    "field",
    [
        {"starts": "2027-01-15T14:30"},
        {"starts": 1700000000},
        {"minutes": 721},
        {"minutes": "45"},
        {"title": "  "},
        {"title": "one\ntwo"},
    ],
)
def test_appointment_bounds(client, room, field):
    assert propose(client, room[0], room[3], **field).status_code == 422


@pytest.fixture(scope="module")
def key():
    return RSAKey.generate_key(2048, {"kid": "fixture"})


def claims(**overrides):
    now = int(time.time())
    return {
        "iss": "https://accounts.google.com",
        "aud": "client-id",
        "sub": "fixture-sub",
        "exp": now + 120,
        "iat": now,
        "nonce": "fixture-nonce",
        "name": "Google Fixture",
        "email": "fixture@example.invalid",
        "email_verified": True,
    } | overrides


def signed(key, payload):
    return jwt.encode({"alg": "RS256", "kid": "fixture"}, payload, key)


def jwks(key):
    return {"keys": [key.as_dict(private=False)]}


def test_valid_google_identity(key):
    result = verify_google(signed(key, claims()), jwks(key), "client-id", "fixture-nonce")
    assert (result.provider, result.subject, result.email) == (
        "google",
        "fixture-sub",
        "fixture@example.invalid",
    )


@pytest.mark.parametrize(
    "change",
    [
        {"iss": "https://untrusted.invalid"},
        {"aud": "other-client"},
        {"exp": 1},
        {"iat": 4102444800},
        {"nonce": "another"},
        {"sub": ""},
        {"azp": "wrong"},
        {"aud": ["client-id", "other"]},
    ],
)
def test_invalid_google_claims(key, change):
    with pytest.raises(HTTPException) as failure:
        verify_google(signed(key, claims(**change)), jwks(key), "client-id", "fixture-nonce")
    assert failure.value.status_code == 401


def test_access_token_binding(key):
    access = "fixture-access"
    binding = base64.urlsafe_b64encode(hashlib.sha256(access.encode()).digest()[:16]).rstrip(b"=").decode()
    token = signed(key, claims(at_hash=binding))
    assert verify_google(token, jwks(key), "client-id", "fixture-nonce", access).subject == "fixture-sub"
    with pytest.raises(HTTPException):
        verify_google(token, jwks(key), "client-id", "fixture-nonce", "different-access")


def test_invalid_google_signature(key):
    other = RSAKey.generate_key(2048, {"kid": "fixture"})
    with pytest.raises(HTTPException):
        verify_google(signed(other, claims()), jwks(key), "client-id", "fixture-nonce")


def test_google_callback_consumes_state_and_checks_pkce(settings, key):
    observed = {}

    def google(request):
        if request.url.path == "/token":
            body = parse_qs(request.content.decode())
            challenge = hashlib.sha256(body["code_verifier"][0].encode()).digest()
            assert base64.urlsafe_b64encode(challenge).rstrip(b"=").decode() == observed["code_challenge"]
            return httpx.Response(
                200,
                json={
                    "access_token": "fixture-only",
                    "token_type": "Bearer",
                    "id_token": signed(key, claims(nonce=observed["nonce"])),
                },
            )
        assert request.url.path == "/oauth2/v3/certs"
        return httpx.Response(200, json=jwks(key))

    config = replace(settings, identity="google", client_id="client-id", client_secret="fixture-only")
    provider = GoogleIdentity(config.client_id, config.client_secret, httpx.MockTransport(google))
    with TestClient(
        create_app(config, identity_provider=provider), base_url=ORIGIN, client=("127.0.0.1", 51000)
    ) as client:
        assert client.post("/auth/local", headers=POST, json={"name": "Maya Chen"}).status_code == 404
        first = client.post("/auth/google", headers=POST, json={}).json()["url"]
        query = dict(parse_qs(urlsplit(first).query))
        assert client.get("/auth/callback?code=fixture&state=other").status_code == 400
        assert (
            client.get("/auth/callback", params={"code": "fixture", "state": query["state"][0]}).status_code
            == 400
        )
        second = client.post("/auth/google", headers=POST, json={}).json()["url"]
        observed.update({k: v[0] for k, v in parse_qs(urlsplit(second).query).items()})
        assert observed["code_challenge_method"] == "S256"
        assert observed["scope"] == "openid email profile"
        reply = client.get(
            "/auth/callback", params={"code": "fixture", "state": observed["state"]}, follow_redirects=False
        )
        assert reply.status_code == 303
        assert client.get("/api/me").json()["name"] == "Google Fixture"
        assert "fixture@example.invalid" not in client.get("/api/me").text


def test_google_calendar_retry_reconciles_id_and_invite():
    from datetime import UTC, datetime, timedelta

    start = datetime(2027, 1, 15, 11, 30, tzinfo=UTC)
    event = CalendarEvent(
        "abcd1234", "Planning", start, start + timedelta(minutes=30), start, "peer@example.invalid"
    )
    saved = []

    def dispatch(request):
        assert request.headers["Authorization"] == "Bearer fixture-token"
        if request.method == "GET":
            assert request.url.path.endswith("/" + event.id)
            return httpx.Response(200, json=saved[0])
        assert request.url.params["sendUpdates"] == "all"
        if saved:
            return httpx.Response(409)
        saved.append(json.loads(request.content))
        return httpx.Response(200, json=saved[0])

    provider = GoogleCalendar(httpx.MockTransport(dispatch))
    asyncio.run(provider.create(event, "fixture-token"))
    asyncio.run(provider.create(event, "fixture-token"))
    assert len(saved) == 1 and saved[0]["attendees"] == [{"email": "peer@example.invalid"}]


@pytest.mark.parametrize("upstream,expected", [(401, 403), (403, 403), (503, 502)])
def test_google_calendar_errors(upstream, expected):
    from datetime import UTC, datetime

    now = datetime.now(UTC)
    event = CalendarEvent("abcd1234", "Planning", now, now, now, None)
    provider = GoogleCalendar(httpx.MockTransport(lambda _: httpx.Response(upstream)))
    with pytest.raises(HTTPException) as failure:
        asyncio.run(provider.create(event, "fixture-token"))
    assert failure.value.status_code == expected


@pytest.mark.parametrize(
    ("account", "grant", "expected"),
    [
        ("Maya Chen", CALENDAR_SCOPE, "saved"),
        ("Jon Bell", CALENDAR_SCOPE, "denied"),
        ("Maya Chen", "openid", "denied"),
    ],
)
def test_scheduling_provider_substitution(settings, account, grant, expected):
    class Provider(LocalIdentity):
        async def begin(self, callback, flow, scope):
            assert CALENDAR_SCOPE in scope
            return "https://accounts.example.invalid/authorize?state=" + flow["state"]

        async def exchange(self, callback, flow, code):
            return self.local(account), {"scope": grant, "access_token": "fixture-grant"}

    class CalendarDouble:
        calls = []

        async def create(self, event, token=None):
            self.calls.append((event, token))

    calendar = CalendarDouble()
    app = create_app(settings, identity_provider=Provider(), calendar_provider=calendar)
    with TestClient(app, base_url=ORIGIN, client=("127.0.0.1", 51000)) as client:
        maya, jon = [login(client, name) for name in LocalIdentity.local_names[:2]]
        channel = open_channel(client, maya, jon)
        event = propose(client, maya, channel).json()["id"]
        path = f"/api/appointments/{event}"
        client.post(path + "/decision", headers=jon, json={"status": "accepted"}).raise_for_status()
        assert client.post(path + "/google", headers=maya, json={"invite": True}).status_code == 403
        start = client.post(path + "/google", headers=maya, json={}).json()
        state = parse_qs(urlsplit(start["url"]).query)["state"][0]
        cookies = "; ".join([maya["Cookie"], "interlink_flow=" + client.cookies["interlink_flow"]])
        response = client.get(
            "/auth/callback",
            headers={"Cookie": cookies},
            params={"code": "fixture", "state": state},
            follow_redirects=False,
        )
        assert response.headers["location"] == "/?calendar=" + expected
        if expected == "saved":
            [(event, token)] = calendar.calls
            assert event.attendee is None and token == "fixture-grant"
        else:
            assert not calendar.calls
            assert client.get(path + "/calendar.ics", headers=maya).is_success


def test_upgrade_disconnect_never_sends_or_registers():
    class Disconnected:
        async def accept(self):
            pass

        async def receive(self):
            return {"type": "websocket.disconnect", "code": 1006}

        async def send_json(self, payload):
            pytest.fail("Attempted ASGI websocket.send before the client completed its upgrade.")

    async def lookup():
        pytest.fail("Disconnected client should not be admitted.")

    hub = SocketHub()
    asyncio.run(hub.serve(Disconnected(), "key", "proof", lookup))
    assert not hub.connections and not hub.online()


def test_rotation_while_waiting_for_subscribed_session():
    class Socket:
        code = None

        async def accept(self):
            pass

        async def receive(self):
            return {"type": "websocket.receive", "text": "proof"}

        async def close(self, code):
            self.code = code

    hub = SocketHub()
    socket = Socket()

    async def lookup():
        hub.revoke("key")
        return {"id": "actor", "expires": time.time() + 60}

    asyncio.run(hub.serve(socket, "key", "proof", lookup))
    assert socket.code == 1008
    assert not hub.connections and not hub.online()


def test_presence_only_notifies_watchers_and_overflow_is_local():
    async def run():
        hub = SocketHub()
        watcher, stranger = Connection("one", ready=True), Connection("two", ready=True)
        hub.connections.update(watcher={watcher}, stranger={stranger})
        hub.watch("watcher", ["peer"])
        hub.presence("peer", True)
        assert watcher.queue.get_nowait() == {"type": "presence", "user": "peer", "online": True}
        assert stranger.queue.empty()
        for _ in range(33):
            hub.publish(["watcher"], {"type": "message"})
        assert watcher.close.is_set() and not stranger.close.is_set()

    asyncio.run(run())
