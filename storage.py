"""Relational SQLite storage. Connections and transactions stay here."""

from contextlib import contextmanager
from pathlib import Path
from sqlite3 import SQLITE_BUSY, SQLITE_LOCKED
from threading import Lock

from sqlalchemy import (
    CheckConstraint,
    Column,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    String,
    Table,
    UniqueConstraint,
    create_engine,
    event,
)
from sqlalchemy.engine import URL
from sqlalchemy.exc import OperationalError

schema = MetaData()
users = Table(
    "users",
    schema,
    Column("id", String, primary_key=True),
    Column("provider", String, nullable=False),
    Column("subject", String, nullable=False),
    Column("name", String, nullable=False),
    Column("bio", String, nullable=False, default=""),
    Column("email", String),
    Column("timezone", String, nullable=False, default="UTC"),
    UniqueConstraint("provider", "subject"),
)
sessions = Table(
    "sessions",
    schema,
    Column("digest", String, primary_key=True),
    Column("user", ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
    Column("expires", Integer, nullable=False, index=True),
)
flows = Table(
    "flows",
    schema,
    Column("digest", String, primary_key=True),
    Column("state", String, nullable=False),
    Column("nonce", String, nullable=False),
    Column("verifier", String, nullable=False),
    Column("purpose", String, nullable=False),
    Column("session", String),
    Column("expires", Integer, nullable=False, index=True),
)
conversations = Table(
    "conversations",
    schema,
    Column("id", String, primary_key=True),
    Column("left_user", ForeignKey("users.id"), nullable=False),
    Column("right_user", ForeignKey("users.id"), nullable=False, index=True),
    CheckConstraint("left_user < right_user"),
    UniqueConstraint("left_user", "right_user"),
)
messages = Table(
    "messages",
    schema,
    Column("id", Integer, primary_key=True),
    Column("conversation", ForeignKey("conversations.id"), nullable=False),
    Column("sender", ForeignKey("users.id"), nullable=False),
    Column("text", String, nullable=False),
    Column("sent", String, nullable=False),
)
Index("channel_history", messages.c.conversation, messages.c.id)

appointments = Table(
    "appointments",
    schema,
    Column("id", String, primary_key=True),
    Column("conversation", ForeignKey("conversations.id"), nullable=False, index=True),
    Column("proposer", ForeignKey("users.id"), nullable=False),
    Column("title", String, nullable=False),
    Column("starts", String, nullable=False),
    Column("minutes", Integer, nullable=False),
    Column("status", String, nullable=False),
    Column("invitation_consent", Integer, nullable=False),
    Column("created", String, nullable=False),
    CheckConstraint("minutes BETWEEN 5 AND 720"),
    CheckConstraint("status IN ('proposed', 'accepted', 'declined')"),
)


class StorageBusy(RuntimeError):
    """The operation could not obtain SQLite write authority in time."""


class Storage:
    def __init__(self, path: Path):
        self.path = path
        self.writer = Lock()
        self.engine = create_engine(
            URL.create("sqlite", database=str(path)),
            connect_args={"timeout": 1},
            hide_parameters=True,
        )
        event.listen(self.engine, "connect", self._connection)

    @staticmethod
    def _connection(raw, _):
        raw.execute("PRAGMA foreign_keys=ON")

    def initialize(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.engine.connect() as conn:
            conn.exec_driver_sql("PRAGMA journal_mode=WAL")
        schema.create_all(self.engine)

    def read(self):
        return self.engine.connect()

    @contextmanager
    def write(self):
        if not self.writer.acquire(timeout=2):
            raise StorageBusy("Database writer is busy.")
        try:
            with self.engine.begin() as conn:
                conn.exec_driver_sql("BEGIN IMMEDIATE")
                yield conn
        except OperationalError as error:
            if getattr(error.orig, "sqlite_errorcode", 0) & 0xFF in {SQLITE_BUSY, SQLITE_LOCKED}:
                raise StorageBusy("Database writer is busy.") from None
            raise
        finally:
            self.writer.release()
