"""Appointment transitions and calendar output, scoped to conversation members."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal, Protocol
from uuid import uuid4

import httpx2 as httpx
from fastapi import HTTPException, Response
from icalendar import Calendar, Event
from pydantic import AwareDatetime, BaseModel, Field, field_validator
from sqlalchemy import insert, select, update

from messaging import Messaging, member, participants
from storage import appointments, conversations, users

CALENDAR_SCOPE = "https://www.googleapis.com/auth/calendar.events.owned"
PRIMARY_EVENTS = "https://www.googleapis.com/calendar/v3/calendars/primary/events"


class Proposal(BaseModel):
    title: str = Field(min_length=1, max_length=120)
    starts: AwareDatetime
    minutes: int = Field(ge=5, le=720, strict=True)

    @field_validator("starts", mode="before")
    @classmethod
    def explicit_timestamp(cls, value):
        if not isinstance(value, str) or "T" not in value:
            raise ValueError("Use an ISO timestamp with an explicit UTC offset.")
        return value


class Decision(BaseModel):
    status: Literal["accepted", "declined"]
    invitation_consent: bool = Field(default=False, strict=True)


class CalendarRequest(BaseModel):
    invite: bool = Field(default=False, strict=True)


@dataclass(frozen=True)
class CalendarEvent:
    id: str
    title: str
    starts: datetime
    ends: datetime
    created: datetime
    attendee: str | None


class CalendarProvider(Protocol):
    async def create(self, event: CalendarEvent, token: str | None = None) -> Response | None: ...


def exportable(row):
    return {
        key: row[key]
        for key in (
            "id",
            "conversation",
            "proposer",
            "title",
            "starts",
            "minutes",
            "status",
            "invitation_consent",
        )
    }


class Scheduling:
    def __init__(self, store):
        self.store = store

    @staticmethod
    def _find(conn, actor, identifier):
        row = (
            conn.execute(
                select(appointments, conversations.c.left_user, conversations.c.right_user)
                .join(conversations, appointments.c.conversation == conversations.c.id)
                .where(appointments.c.id == identifier, member(actor))
            )
            .mappings()
            .first()
        )
        if row is None:
            raise HTTPException(404, "Appointment not found.")
        return row, participants(row)

    def list(self, actor, channel):
        with self.store.read() as conn:
            Messaging.channel(conn, actor, channel)
            return [
                exportable(row)
                for row in conn.execute(
                    select(appointments)
                    .where(appointments.c.conversation == channel)
                    .order_by(appointments.c.created.desc(), appointments.c.id)
                    .limit(50)
                ).mappings()
            ]

    def propose(self, actor, channel, form):
        title = form.title.strip()
        try:
            starts = form.starts.astimezone(UTC)
            _ = starts + timedelta(minutes=form.minutes)
        except (OverflowError, ValueError):
            raise HTTPException(422, "Enter a supported appointment date.") from None
        if not title or any(ord(char) < 32 for char in title) or not 1970 <= starts.year <= 9998:
            raise HTTPException(422, "Enter a title and valid appointment date.")
        row = {
            "id": uuid4().hex,
            "conversation": channel,
            "proposer": actor,
            "title": title,
            "starts": starts.isoformat(),
            "minutes": form.minutes,
            "status": "proposed",
            "invitation_consent": 0,
            "created": datetime.now(UTC).isoformat(),
        }
        with self.store.write() as conn:
            conversation = Messaging.channel(conn, actor, channel)
            conn.execute(insert(appointments).values(**row))
        return exportable(row), participants(conversation)

    def decide(self, actor, identifier, decision):
        with self.store.write() as conn:
            row, peers = self._find(conn, actor, identifier)
            if actor == row["proposer"]:
                raise HTTPException(403, "Only the recipient can respond.")
            if row["status"] != "proposed":
                raise HTTPException(409, "This appointment already has a response.")
            if decision.status == "declined" and decision.invitation_consent:
                raise HTTPException(422, "Invitation consent requires acceptance.")
            changed = (
                conn.execute(
                    update(appointments)
                    .where(
                        appointments.c.id == identifier,
                        appointments.c.status == "proposed",
                    )
                    .values(status=decision.status, invitation_consent=int(decision.invitation_consent))
                    .returning(appointments)
                )
                .mappings()
                .one()
            )
        return exportable(changed), peers

    def event(self, actor, identifier, invite=False):
        with self.store.read() as conn:
            row, peers = self._find(conn, actor, identifier)
            if row["status"] != "accepted":
                raise HTTPException(409, "Accept the appointment before adding it to a calendar.")
            attendee = None
            if invite:
                if actor != row["proposer"] or not row["invitation_consent"]:
                    raise HTTPException(403, "The recipient has not authorized this invitation.")
                recipient = next(peer for peer in peers if peer != actor)
                attendee = conn.scalar(select(users.c.email).where(users.c.id == recipient))
                if not attendee:
                    raise HTTPException(409, "The recipient has no verified calendar address.")
        starts = datetime.fromisoformat(row["starts"])
        return CalendarEvent(
            actor + identifier,
            row["title"],
            starts,
            starts + timedelta(minutes=row["minutes"]),
            datetime.fromisoformat(row["created"]),
            attendee,
        )


class ICalendar:
    async def create(self, event: CalendarEvent, token=None):
        calendar = Calendar()
        calendar.add("prodid", "-//Interlink//Appointments//EN")
        calendar.add("version", "2.0")
        item = Event()
        item.add("uid", f"{event.id}@interlink.invalid")
        item.add("summary", event.title)
        item.add("dtstamp", event.created)
        item.add("dtstart", event.starts)
        item.add("dtend", event.ends)
        calendar.add_component(item)
        return Response(
            calendar.to_ical(),
            media_type="text/calendar",
            headers={"Content-Disposition": 'attachment; filename="appointment.ics"'},
        )


class GoogleCalendar:
    def __init__(self, transport=None):
        self.transport = transport

    async def create(self, event: CalendarEvent, token=None):
        if not token:
            raise HTTPException(401, "Authorize Calendar and try again.")
        body = {
            "id": event.id,
            "summary": event.title,
            "start": {"dateTime": event.starts.isoformat()},
            "end": {"dateTime": event.ends.isoformat()},
            "extendedProperties": {"private": {"interlink": event.id}},
        }
        if event.attendee:
            body["attendees"] = [{"email": event.attendee}]
        params = {"sendUpdates": "all" if event.attendee else "none"}
        try:
            async with httpx.AsyncClient(
                timeout=8,
                headers={"Authorization": f"Bearer {token}"},
                transport=self.transport,
            ) as client:
                reply = await client.post(PRIMARY_EVENTS, json=body, params=params)
                if reply.status_code == 409:
                    existing = await client.get(f"{PRIMARY_EVENTS}/{event.id}")
                    self.check(existing)
                    data = existing.json()
                    private = data.get("extendedProperties", {}).get("private", {})
                    attendees = [entry.get("email", "").casefold() for entry in data.get("attendees", [])]
                    expected = [event.attendee.casefold()] if event.attendee else []
                    if (
                        data.get("status") == "cancelled"
                        or private.get("interlink") != event.id
                        or attendees != expected
                    ):
                        raise HTTPException(
                            409, "The existing calendar entry needs review in Google Calendar."
                        )
                    return
                self.check(reply)
        except (httpx.HTTPError, ValueError, AttributeError, TypeError):
            raise HTTPException(
                502, "Google Calendar is unavailable. You can download an .ics file."
            ) from None

    @staticmethod
    def check(reply):
        if reply.status_code in {401, 403}:
            raise HTTPException(403, "Google Calendar permission is missing or expired.")
        if not reply.is_success:
            raise HTTPException(502, "Google Calendar is unavailable. You can download an .ics file.")
