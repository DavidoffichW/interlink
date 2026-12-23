# Interlink

How much infrastructure does a private messaging app actually need?

Interlink is a two-user messaging and appointment app built with Python, FastAPI and TypeScript. It puts Google OpenID Connect sign-in, OAuth 2.0 Calendar access and real-time WebSocket delivery into one process. The local demo runs without Google credentials.

## What it demonstrates

| Area | How it works |
|---|---|
| **OAuth 2.0 and OpenID Connect (OIDC)** | Authlib runs Google's authorization code flow with PKCE (S256), single-use state and a nonce. Google Calendar permission is requested separately when the user adds an accepted appointment. |
| **JSON Web Token (JWT) validation** | joserfc verifies the Google ID token's RS256 signature with Google's public keys. The server checks issuer, audience, expiration and nonce before creating an application session. |
| **Sessions and access control** | The browser uses a revocable, opaque session cookie. FastAPI checks conversation membership for message history, sending and appointment operations. |
| **Real-time messaging** | The TypeScript client sends commands over HTTP and receives committed updates over a session- and origin-checked WebSocket. After a reconnect it retrieves missed messages from paginated history. |
| **Persistence and provider substitution** | SQLAlchemy and SQLite store users, messages and appointments. The composition root selects Google or loopback identity and supports Google Calendar alongside local iCalendar export. |
| **Verification** | Pytest checks token validation and access rules. Playwright exercises two separate browser sessions. The benchmark records delivery latency, throughput and database reconciliation under load. |

![Interlink showing a conversation and an accepted appointment](docs/interlink.png)

Google flows are exercised with controlled responses in the tests. Live Google sign-in and Calendar writes remain unverified.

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

### Identity, tokens and sessions

OpenID Connect supplies the signed identity JWT. Interlink keys accounts by provider and subject, and checks the access token hash when the ID token includes an `at_hash` claim. A separate OAuth 2.0 access token authorizes the Calendar API call and is used only on the server for that operation. Interlink issues its own eight-hour session cookie and stores a digest server-side. Sign-out revokes the session and closes its sockets. [OpenID Connect Core](https://openid.net/specs/openid-connect-core-1_0.html#CodeFlowAuth) · [PKCE](https://www.rfc-editor.org/rfc/rfc7636)

The browser sends a session context with authenticated mutations, which the server checks against the current cookie. On a session change the browser clears private views and discards results from pending reads and socket events tied to the old session. Google account email stays on the server. Authenticated peers can see names, bios, initials and presence.

Every history lookup, message send and appointment operation checks the caller’s membership. Messages are rendered as text. Mutations and socket upgrades require the configured origin. HTTP payloads, socket queues and per-account connections are bounded. The host operator can read the application database, including messages. A socket joins the live registry after the browser proves the upgrade and the server rechecks its session. Presence updates go to browsers watching that peer. Reconnect recovers committed messages through paged history. [FastAPI WebSockets](https://fastapi.tiangolo.com/advanced/websockets/)

## Use Google

1. Create a Google Cloud OAuth **Web application** credential and add your test users to its consent configuration. Register the exact callback `http://127.0.0.1:8000/auth/callback` for the loopback trial. Use an HTTPS origin and matching callback behind a trusted TLS proxy for remote Google-mode testing.
2. Copy `.env.example` to `.env`. Set `INTERLINK_IDENTITY=google` and fill in both Google client variables. Keep the file local. Use a separate database for the Google trial if you want to keep its directory separate from the development accounts.
3. Set `INTERLINK_CALENDAR=google` and enable the Google Calendar API in the project to try calendar writes. Launch with `uv run --locked --no-dev --env-file .env python app.py`. Keep the sample identity provider confined to loopback and leave callback query strings out of proxy access logs. [Google OIDC](https://developers.google.com/identity/openid-connect/openid-connect) · [Authlib’s HTTP client](https://docs.authlib.org/en/latest/oauth2/client/index.html) · [Google OAuth web flow](https://developers.google.com/identity/protocols/oauth2/web-server)

Calendar consent is requested when adding an accepted appointment to the signed-in user’s primary calendar. It uses `calendar.events.owned` and checks that the grant belongs to the same Google account. An invitation requires the recipient’s explicit consent when accepting and a separate confirmation from the proposer. An appointment/account pair has one stable event ID. If Google reports a conflict, Interlink reads the existing event and checks its marker and invitation state before treating the retry as complete. Permission denial or provider failure leaves the conversation and the `.ics` download available. The exported times use UTC. When entering a local clock time, the browser rejects a skipped daylight-saving time and uses its first occurrence for an ambiguous repeated time. [Calendar scopes](https://developers.google.com/workspace/calendar/api/auth) · [Google event insert](https://developers.google.com/workspace/calendar/api/v3/reference/events/insert) · [iCalendar RFC 5545](https://www.rfc-editor.org/rfc/rfc5545)

The [identity and Calendar tests](tests/test_app.py) cover signed-token rejection, callback state and PKCE, permission denial and Calendar responses. They use local keys and controlled Google responses.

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

On Linux use `playwright install --with-deps chromium` if browser libraries are missing. On Windows an installed Edge browser can also run the browser test after setting `$env:INTERLINK_BROWSER_CHANNEL = 'msedge'` in PowerShell. Tests cover independent browser contexts, access boundaries, reconnect, restart, appointment decisions, and an actual calendar download.

### Loopback delivery

The load generator pairs clients and alternates senders. Each pair has one scheduled slot per second with a seeded phase offset and a single in-flight HTTP request. A slot is skipped when the previous send is still running or its slot has elapsed. The denominator includes slots for pairs that never became usable. This distinguishes connection readiness, load the clients actually start and delivery under that load.

Each trial uses a fresh Uvicorn process and SQLite WAL database. Setup and connection establishment finish before a three-second warm-up and a 12-second measurement window. The longer measured window gives more observations per trial than the first seven-second experiment. Only POSTs started inside the measurement window are counted. The two-second grace period accepts confirmations for those POSTs. A six-second observation and cleanup period records late outcomes without starting more sends.

A delivery is confirmed when the client has a successful HTTP response and the intended peer has received the matching message ID by the cutoff. Delivery latency is measured from POST start to peer receipt, even if the HTTP response arrives later. Confirmed, late and unresolved partition the started sends. The HTTP outcomes partition the same sends independently. Peer receipts, duplicates, disconnections and reader failures are separate diagnostics. Throughput divides confirmations by 12 seconds. A zero denominator is reported as unavailable. The harness checks the final database from a separate connection after the worker stops, including committed sends whose HTTP request timed out.

Windows 11, Intel Core i7-9700K, 8 logical processors, 32 GiB RAM, CPython 3.12.13 and SQLite 3.53.1. CPU is expressed as a percentage of one core, and memory is peak sampled RSS. Both refer to the Python server worker. The load generator runs as a separate process on the same machine. Latencies are ranges across trials, with p95 omitted for trials with fewer than 20 confirmations. The JSONL records include each sample count, connection failures, late outcomes and the database reconciliation.

| Clients | Ready | Scheduled | Started | Attainment | Confirmed | Confirmed / started | Median ms | p95 ms | Confirmed/s | Peak MiB | CPU % | Missing confirmation |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 10 | 30/30 | 180 | 180 | 100.0% | 180 | 100.0% | 13.5 to 29.0 | 16.1 to 73.9 | 5.0 to 5.0 | 84.4 to 84.8 | 1.6 to 2.3 | 0 |
| 50 | 150/150 | 900 | 887 | 98.6% | 887 | 100.0% | 28.4 to 374.1 | 84.3 to 983.4 | 23.9 to 25.0 | 96.2 to 96.7 | 7.5 to 10.3 | 0 |
| 100 | 300/300 | 1800 | 1549 | 86.1% | 1549 | 100.0% | 35.8 to 691.2 | 1115.6 to 1490.4 | 38.7 to 48.8 | 109.7 to 113.4 | 11.3 to 15.2 | 0 |
| 250 | 750/750 | 4500 | 1501 | 33.4% | 1407 | 93.7% | 1639.8 to 3772.1 | 3774.9 to 4355.7 | 28.2 to 47.7 | 151.3 to 156.5 | 11.8 to 19.6 | 94 |

Rebuild this table with `uv run --locked python benchmark.py --table docs/benchmark.jsonl`. The [trial records](docs/benchmark.jsonl) include per-trial outcomes. The earlier [seven-second experiment](https://github.com/DavidoffichW/interlink/blob/d964330a2e9d04ef641601dfba585862c49c667c/docs/benchmark.jsonl) counted some requests started after its measurement window. Its failure rates cannot be compared directly with these trials.

At 250 clients, 1,501 of 4,500 scheduled sends started across the three trials. 1,407 met the cutoff, 94 confirmed during cleanup, and 1,501 were found in SQLite. Active pairs skipped slots when their preceding requests were still in flight. SQLite writer admission also returned HTTP 503 during warm-up in one trial. All trial sockets became ready and the server logs recorded no ASGI exceptions.

The WebSocket startup change removes the first outbound frame from the upgrade race. A controlled check of 250 fresh joins counted 31,375 presence queue targets with the previous broadcast and zero with the current peer filter before any conversations were opened. In a single [matched 250-client probe](docs/benchmark-baseline.jsonl), the previous application confirmed 326 of 381 started sends and the revised application confirmed 572 of 576. Both used the corrected schedule. Run-to-run variation prevents attributing that difference to a single change. Older deadline accounting remains a separate measurement correction.

SQLite admits one writer per database. The shared table mappings and SQLite transaction policy are part of the present persistence implementation. PostgreSQL would require a backend-specific transaction policy, error handling and concurrency verification. Identity and Calendar have exercised provider substitution. The connection registry stays in-process. Internet latency, slow-reader populations, database growth and production capacity remain unmeasured. [SQLite WAL](https://sqlite.org/wal.html)

## License

[MIT](LICENSE). AI assistance was used in implementation and verification. The checked-in benchmark and trial records contain the measurement definitions and observed results.
