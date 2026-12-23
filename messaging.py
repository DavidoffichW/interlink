"""Private conversation operations and the process-local socket registry."""

import asyncio
import time
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from uuid import uuid4

from fastapi import HTTPException, WebSocketDisconnect
from pydantic import BaseModel, Field
from sqlalchemy import func, insert, or_, select

from identity import public_profile
from storage import appointments, conversations, messages, users


class MessageDraft(BaseModel):
    text: str = Field(min_length=1, max_length=2000)


class ConversationDraft(BaseModel):
    peer: str = Field(pattern="^[a-f0-9]{32}$")


def member(user):
    return or_(conversations.c.left_user == user, conversations.c.right_user == user)


def participants(row):
    return (row["left_user"], row["right_user"])


class Messaging:
    def __init__(self, store):
        self.store = store

    def directory(self, actor, provider, online):
        with self.store.read() as conn:
            rows = conn.execute(
                select(users)
                .where(users.c.id != actor, users.c.provider == provider)
                .order_by(users.c.name, users.c.id)
                .limit(100)
            ).mappings()
            return [public_profile(row, row["id"] in online) for row in rows]

    @staticmethod
    def channel(conn, actor, channel):
        row = (
            conn.execute(select(conversations).where(conversations.c.id == channel, member(actor)))
            .mappings()
            .first()
        )
        if row is None:
            raise HTTPException(404, "Conversation not found.")
        return row

    def open(self, actor, peer):
        if actor == peer:
            raise HTTPException(422, "Choose another person.")
        left, right = sorted((actor, peer))
        with self.store.write() as conn:
            provider = select(users.c.provider).where(users.c.id == actor).scalar_subquery()
            if (
                conn.scalar(select(users.c.id).where(users.c.id == peer, users.c.provider == provider))
                is None
            ):
                raise HTTPException(404, "Person not found.")
            channel = conn.scalar(
                select(conversations.c.id).where(
                    conversations.c.left_user == left, conversations.c.right_user == right
                )
            )
            if channel is None:
                channel = uuid4().hex
                conn.execute(insert(conversations).values(id=channel, left_user=left, right_user=right))
        return channel

    def list(self, actor, online):
        other = or_(
            (conversations.c.left_user == actor) & (users.c.id == conversations.c.right_user),
            (conversations.c.right_user == actor) & (users.c.id == conversations.c.left_user),
        )
        last = (
            select(messages.c.id)
            .where(messages.c.conversation == conversations.c.id)
            .order_by(messages.c.id.desc())
            .limit(1)
            .correlate(conversations)
            .scalar_subquery()
        )
        pending = (
            select(func.count())
            .select_from(appointments)
            .where(
                appointments.c.conversation == conversations.c.id,
                appointments.c.proposer != actor,
                appointments.c.status == "proposed",
            )
            .correlate(conversations)
            .scalar_subquery()
        )
        query = (
            select(
                conversations.c.id.label("channel"),
                pending.label("pending"),
                users,
                messages.c.text.label("preview"),
                messages.c.sent.label("latest"),
            )
            .select_from(conversations.join(users, other).outerjoin(messages, messages.c.id == last))
            .order_by(messages.c.id.desc().nulls_last(), users.c.name, users.c.id)
            .limit(100)
        )
        with self.store.read() as conn:
            return [
                {
                    "id": row["channel"],
                    "peer": public_profile(row, row["id"] in online),
                    "preview": row["preview"],
                    "pending": row["pending"],
                    "latest": row["latest"],
                }
                for row in conn.execute(query).mappings()
            ]

    def history(self, actor, channel, before):
        with self.store.read() as conn:
            self.channel(conn, actor, channel)
            query = select(messages).where(messages.c.conversation == channel)
            if before is not None:
                query = query.where(messages.c.id < before)
            rows = conn.execute(query.order_by(messages.c.id.desc()).limit(51)).mappings().all()
        return {"messages": list(reversed(rows[:50])), "older": rows[49]["id"] if len(rows) > 50 else None}

    def send(self, actor, channel, text):
        text = text.strip()
        if not text or "\x00" in text:
            raise HTTPException(422, "Enter a message.")
        with self.store.write() as conn:
            conversation = self.channel(conn, actor, channel)
            row = (
                conn.execute(
                    insert(messages)
                    .values(
                        conversation=channel,
                        sender=actor,
                        text=text,
                        sent=datetime.now(UTC).isoformat(),
                    )
                    .returning(messages)
                )
                .mappings()
                .one()
            )
        return dict(row), participants(conversation)


@dataclass(eq=False)
class Connection:
    session: str
    queue: asyncio.Queue = field(default_factory=lambda: asyncio.Queue(maxsize=32))
    close: asyncio.Event = field(default_factory=asyncio.Event)
    ready: bool = False


class SocketHub:
    """Own established connections and only notify browsers watching the affected peers."""

    def __init__(self):
        self.connections: dict[str, set[Connection]] = {}
        self.watched: dict[str, set[str]] = {}
        self.session_revision = 0

    def online(self):
        return frozenset(
            user
            for user, connections in self.connections.items()
            if any(connection.ready for connection in connections)
        )

    def watch(self, actor, peers):
        if actor in self.connections:
            self.watched[actor] = set(peers)

    def watch_pair(self, first, second):
        for actor, peer in ((first, second), (second, first)):
            if actor in self.connections:
                self.watched.setdefault(actor, set()).add(peer)

    def publish(self, users, event):
        for user in users:
            for connection in self.connections.get(user, ()):
                if connection.queue.full():
                    connection.close.set()
                elif not connection.close.is_set():
                    connection.queue.put_nowait(event)

    def presence(self, user, online):
        viewers = [viewer for viewer, peers in self.watched.items() if user in peers]
        self.publish(viewers, {"type": "presence", "user": user, "online": online})

    def revoke(self, session):
        self.session_revision += 1
        for connections in self.connections.values():
            for connection in connections:
                if connection.session == session:
                    connection.close.set()

    async def serve(self, socket, session, context, lookup):
        try:
            await socket.accept()
            # ASGI accept can return while the TCP transport is closing. A frame
            # from the browser proves a completed upgrade before we send anything.
            proof = await asyncio.wait_for(socket.receive(), timeout=3)
            if proof["type"] == "websocket.disconnect":
                return
            if proof.get("text") != context:
                await socket.close(code=1008)
                return
            revision = self.session_revision
            account = await lookup()
            if account is None or revision != self.session_revision:
                await socket.close(code=1008)
                return
            await self.activate(socket, account["id"], session, account["expires"])
        except TimeoutError:
            with suppress(WebSocketDisconnect, OSError):
                await socket.close(code=1013)
        except (WebSocketDisconnect, OSError):
            pass

    async def activate(self, socket, actor, session, expires):
        existing = self.connections.setdefault(actor, set())
        if len(existing) >= 8 or sum(map(len, self.connections.values())) >= 512:
            if not existing:
                self.connections.pop(actor)
            await socket.close(code=1013)
            return
        connection = Connection(session)
        existing.add(connection)
        tasks = []
        try:
            await asyncio.wait_for(socket.send_json({"type": "ready"}), timeout=5)
            if connection.close.is_set():
                await socket.close(code=1008)
                return
            first = not any(item.ready for item in existing)
            connection.ready = True
            if first:
                self.presence(actor, True)
            writer = asyncio.create_task(self.write(socket, connection))
            reader = asyncio.create_task(socket.receive())
            revoked = asyncio.create_task(connection.close.wait())
            expired = asyncio.create_task(asyncio.sleep(max(0, expires - time.time())))
            tasks = [writer, reader, revoked, expired]
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            if reader in done and reader.result()["type"] == "websocket.disconnect":
                return
            if writer in done:
                writer.result()
            # Stop the outbound task before sending a close frame.
            writer.cancel()
            await asyncio.gather(writer, return_exceptions=True)
            await socket.close(code=1008 if reader in done or expired in done else 1013)
        finally:
            for task in tasks:
                task.cancel()
            existing.remove(connection)
            if connection.ready and not any(item.ready for item in existing):
                self.presence(actor, False)
            if not existing:
                self.connections.pop(actor)
                self.watched.pop(actor, None)
            await asyncio.gather(*tasks, return_exceptions=True)

    @staticmethod
    async def write(socket, connection):
        while not connection.close.is_set():
            await asyncio.wait_for(socket.send_json(await connection.queue.get()), timeout=5)
