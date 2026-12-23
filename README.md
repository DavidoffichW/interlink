# Interlink

How much infrastructure does a private messaging app actually need?

Interlink runs two-person conversations, shared appointments and optional Google sign-in and Calendar on one FastAPI process. SQLite stores the history. A WebSocket carries committed updates to open browsers. You can try an entire conversation and download an accepted appointment without setting up Google.

![Interlink showing a conversation and an accepted appointment](docs/interlink.png)

## Try it with two users

Use Python 3.12, [uv](https://docs.astral.sh/uv/) and Node.js 24. Start in the cloned repository.

```sh
uv sync --locked --no-dev --python 3.12
npm ci
npm run build
uv run --locked --no-dev python app.py
```

Open http://127.0.0.1:8000 in a regular browser window and a private window. Continue as Maya in one and Jon in the other. Start a conversation, exchange a few messages and propose an appointment. The recipient can accept it and use **Download .ics** in the details panel. Restart with the same database path to recover the messages and appointments. The default database is `.local/interlink.sqlite3`.

## How the pieces fit

```mermaid
flowchart LR
    Browser["TypeScript workspace"] -->|REST commands| App["FastAPI composition"]
    App --> Identity["Identity and sessions"]
    App --> Chat["Private conversations"]
    App --> Schedule["Appointments"]
    Identity -->|provider| OIDC["Loopback identities / Google OIDC"]
    Schedule -->|calendar event| Calendar["iCalendar / Google Calendar"]
    Identity --> Store["SQLAlchemy / SQLite"]
    Chat --> Store
    Schedule --> Store
    App -->|after commit| Hub["Process-local connection registry"]
    Hub -->|WebSocket| Browser
```

| Boundary | What it owns |
|---|---|
| [`app.py`](app.py) | One composition root, route guards, request limits and static files |
| [`identity.py`](identity.py) | External identities, single-use authorization flows, local sessions and profile fields |
| [`messaging.py`](messaging.py) | Membership, history and a separate registry of live browser connections |
| [`scheduling.py`](scheduling.py) | Appointment transitions and the event contract shared by both calendar adapters |
| [`storage.py`](storage.py) | Schema, connections and transaction ownership |

The account key is the identity provider plus its subject. The Google ID token is verified with Google’s public keys and checked for issuer, audience, expiry, nonce and applicable token binding. The app uses an eight-hour opaque session cookie with a server-side digest. Sign-out revokes that session and its sockets. Calendar access tokens are used on the server for the authorized operation and discarded. Google account email stays on the server. The only account preference returned to its owner is the display time zone. The browser sees authenticated peers’ names, bios, initials and presence.

Every history lookup, message send and appointment operation checks the caller’s membership. Messages are rendered as text. Mutations and socket upgrades require the configured origin. HTTP payloads, socket queues and per-account connections are bounded. The host operator can read the application database, including messages. Presence stays within a single worker. Reconnect recovers committed messages through paged history. [FastAPI WebSockets](https://fastapi.tiangolo.com/advanced/websockets/)

## Use Google

1. Create a Google Cloud OAuth **Web application** credential and add your test users to its consent configuration. Register the exact callback `http://127.0.0.1:8000/auth/callback` for the loopback trial. Use an HTTPS origin and matching callback behind a trusted TLS proxy for remote Google-mode testing.
2. Copy `.env.example` to `.env`. Set `INTERLINK_IDENTITY=google` and fill in both Google client variables. Keep the file local. Use a separate database for the Google trial if you want to keep its directory separate from the development accounts.
3. Set `INTERLINK_CALENDAR=google` and enable the Google Calendar API in the project to try calendar writes. Launch with `uv run --locked --no-dev --env-file .env python app.py`. Keep the sample identity provider confined to loopback and leave callback query strings out of proxy access logs. [Google OIDC](https://developers.google.com/identity/openid-connect/openid-connect) · [Authlib’s HTTP client](https://docs.authlib.org/en/latest/oauth2/client/http/) · [Google OAuth web flow](https://developers.google.com/identity/protocols/oauth2/web-server)

Calendar consent is requested when adding an accepted appointment to the signed-in user’s primary calendar. It uses `calendar.events.owned` and checks that the grant belongs to the same Google account. An invitation requires the recipient’s explicit consent when accepting and a separate confirmation from the proposer. An appointment/account pair has one stable event ID. If Google reports a conflict, Interlink reads the existing event and checks its marker and invitation state before treating the retry as complete. Permission denial or provider failure leaves the conversation and the `.ics` download available. The exported times use UTC. When entering a local clock time, the browser rejects a skipped daylight-saving time and uses its first occurrence for an ambiguous repeated time. [Calendar scopes](https://developers.google.com/workspace/calendar/api/auth) · [Google event insert](https://developers.google.com/workspace/calendar/api/v3/reference/events/insert) · [iCalendar RFC 5545](https://www.rfc-editor.org/rfc/rfc5545)

Google token exchange, signed-token checks, permission errors and Calendar responses were exercised with local test doubles. Live Google credentials and invitations were outside this run.

## Verify and measure

```sh
uv sync --locked --python 3.12
uv pip check
npm ci
npm run build
uv run --locked playwright install chromium
uv run --locked pytest -q
uv run --locked python benchmark.py
```

On Linux use `playwright install --with-deps chromium` if browser libraries are missing. On Windows an installed Edge browser can also run the browser test with `INTERLINK_BROWSER_CHANNEL=msedge`. Tests cover independent browser contexts, access boundaries, reconnect, restart, appointment decisions, and an actual calendar download.

### Loopback delivery

Each of three trials per cohort starts a fresh Uvicorn worker and SQLite WAL database. Clients are paired one-to-one. Each pair alternates senders and offers one 96-byte message per second with a seeded phase offset. A pair waits for the previous HTTP result before its next send. The run warms up for two seconds, measures seven seconds and allows two more seconds for confirmation. A confirmation requires an HTTP acknowledgement and the same database message ID received across the intended peer's socket by the cutoff. Delivery latency starts immediately before POST and ends on socket receipt. Confirmed/s divides the number confirmed by the seven offered-load seconds. CPU and sampled peak RSS cover the Python server worker only, including its request threads. The load generator runs in another process on the same machine.

Windows 11, i7-9700K, 8 cores, 32 GiB RAM, CPython 3.12.13, SQLite 3.53.1, SQLAlchemy 2.0.59, Uvicorn 0.58.0 and websockets 16.1.1. Results show ranges across the three trials. Latency includes only confirmed messages. See the [full trial records](docs/benchmark.jsonl) for individual results and connection setup times.

| Clients | Connected | Confirmed / attempted | Median delivery (ms) | p95 delivery (ms) | Confirmed/s | Worker RSS peak (MiB) | Worker CPU (% of one core) |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 10 | 30/30 | 105/105 | 20.2–32.5 | 23.0–78.3 | 5.00 | 84.5–84.8 | 0.7–2.2 |
| 50 | 150/150 | 525/525 | 24.7–636.9 | 54.2–1104.2 | 25.00 | 95.6–96.2 | 7.8–9.5 |
| 100 | 300/300 | 632/1,050 | 48.7–1516.8 | 279.0–1760.0 | 0.00–50.00 | 109.1–110.4 | 10.0–20.3 |
| 250 | 750/750 | 408/2,625 | 1080.1–3445.2 | 1080.1–3726.0 | 0.14–32.14 | 126.5–154.0 | 13.9–17.9 |

The initial writer path produced SQLite lock errors under load. The implementation now serializes write admission within the application process and translates SQLite lock failures into HTTP 503. An independent connection test verified that a blocked send leaves no message and that a new send can succeed after the lock releases.

All 10- and 50-client trials confirmed every offered message. The 100- and 250-client results exposed substantial confirmation gaps, including trials with too few confirmed messages for meaningful latency statistics. An unconfirmed message may have been committed after the deadline or encountered an HTTP or delivery failure. The benchmark does not classify those outcomes as lost database rows.

The benchmark is a single-host, short-duration comparison that shares the machine with its load generator. It exercises steady delivery after an initial connection burst. Internet latency, slow readers, database growth and production capacity remain unmeasured. SQLite and its lock admission are tied to one application process. A PostgreSQL storage adapter would need its own implementation and qualification. [SQLite WAL](https://sqlite.org/wal.html)

AI assistance was used to implement and verify this experiment. The reported measurements come from the checked-in benchmark and the trial records.
