import json
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from hackerspace_agent.budget_loop import Json


@dataclass(frozen=True)
class IntakeDraft:
    proposal_id: str
    revision: int
    fields: dict[str, Json]


@dataclass(frozen=True)
class EventApprovalReply:
    action: str
    proposal_id: str
    revision: int


class EventDialogueStore:
    def __init__(self, path: Path) -> None:
        self._path = path
        with closing(sqlite3.connect(path)) as db, db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS event_dialogue_reply ("
                "chat_id INTEGER NOT NULL, message_id INTEGER NOT NULL, "
                "proposal_id TEXT NOT NULL, revision INTEGER NOT NULL, fields TEXT NOT NULL, "
                "PRIMARY KEY (chat_id, message_id))"
            )

            db.execute(
                "CREATE TABLE IF NOT EXISTS event_approval_reply ("
                "chat_id INTEGER NOT NULL, message_id INTEGER NOT NULL, "
                "action TEXT NOT NULL, proposal_id TEXT NOT NULL, revision INTEGER NOT NULL, "
                "PRIMARY KEY (chat_id, message_id))"
            )

            db.execute(
                "CREATE TABLE IF NOT EXISTS event_author_notice ("
                "proposal_id TEXT NOT NULL, revision INTEGER NOT NULL, outcome TEXT NOT NULL, "
                "PRIMARY KEY (proposal_id, revision, outcome))"
            )

            db.execute(
                "CREATE TABLE IF NOT EXISTS event_group_card ("
                "proposal_id TEXT PRIMARY KEY, chat_id INTEGER NOT NULL, "
                "message_id INTEGER NOT NULL)"
            )

    def group_card(self, proposal_id: str) -> tuple[int, int] | None:
        with closing(sqlite3.connect(self._path)) as db:
            row = db.execute(
                "SELECT chat_id, message_id FROM event_group_card WHERE proposal_id = ?",
                (proposal_id,),
            ).fetchone()
        return (row[0], row[1]) if row is not None else None

    def save_group_card(self, proposal_id: str, chat_id: int, message_id: int) -> None:
        with closing(sqlite3.connect(self._path)) as db, db:
            db.execute(
                "INSERT INTO event_group_card VALUES (?, ?, ?)",
                (proposal_id, chat_id, message_id),
            )

    def author_notified(self, proposal_id: str, revision: int, outcome: str) -> bool:
        with closing(sqlite3.connect(self._path)) as db:
            row = db.execute(
                "SELECT 1 FROM event_author_notice WHERE proposal_id = ? AND revision = ? "
                "AND outcome = ?",
                (proposal_id, revision, outcome),
            ).fetchone()
        return row is not None

    def save_author_notice(self, proposal_id: str, revision: int, outcome: str) -> None:
        with closing(sqlite3.connect(self._path)) as db, db:
            db.execute(
                "INSERT OR IGNORE INTO event_author_notice VALUES (?, ?, ?)",
                (proposal_id, revision, outcome),
            )

    def approval(self, chat_id: int, message_id: int) -> EventApprovalReply | None:
        with closing(sqlite3.connect(self._path)) as db:
            row = db.execute(
                "SELECT action, proposal_id, revision FROM event_approval_reply "
                "WHERE chat_id = ? AND message_id = ?",
                (chat_id, message_id),
            ).fetchone()
        return EventApprovalReply(*row) if row is not None else None

    def admin_reviews(self, chat_id: int) -> list[EventApprovalReply]:
        with closing(sqlite3.connect(self._path)) as db:
            rows = db.execute(
                "SELECT action, proposal_id, revision FROM event_approval_reply "
                "WHERE chat_id = ? AND action = 'admin' "
                "GROUP BY action, proposal_id, revision ORDER BY MAX(message_id) DESC",
                (chat_id,),
            ).fetchall()
        return [EventApprovalReply(*row) for row in rows]

    def approval_delivered(self, chat_id: int, target: EventApprovalReply) -> bool:
        with closing(sqlite3.connect(self._path)) as db:
            row = db.execute(
                "SELECT 1 FROM event_approval_reply "
                "WHERE chat_id = ? AND action = ? AND proposal_id = ? AND revision = ? LIMIT 1",
                (chat_id, target.action, target.proposal_id, target.revision),
            ).fetchone()
        return row is not None

    def save_approval(self, chat_id: int, message_id: int, target: EventApprovalReply) -> None:
        with closing(sqlite3.connect(self._path)) as db, db:
            db.execute(
                "INSERT OR REPLACE INTO event_approval_reply VALUES (?, ?, ?, ?, ?)",
                (chat_id, message_id, target.action, target.proposal_id, target.revision),
            )

    def get(self, chat_id: int, message_id: int) -> IntakeDraft | None:
        with closing(sqlite3.connect(self._path)) as db:
            row = db.execute(
                "SELECT proposal_id, revision, fields FROM event_dialogue_reply "
                "WHERE chat_id = ? AND message_id = ?",
                (chat_id, message_id),
            ).fetchone()
        if row is None:
            return None
        return IntakeDraft(row[0], row[1], cast(dict[str, Json], json.loads(row[2])))

    def latest(self, chat_id: int) -> IntakeDraft | None:
        with closing(sqlite3.connect(self._path)) as db:
            row = db.execute(
                "SELECT proposal_id, revision, fields FROM event_dialogue_reply "
                "WHERE chat_id = ? ORDER BY rowid DESC LIMIT 1",
                (chat_id,),
            ).fetchone()
        if row is None:
            return None
        return IntakeDraft(row[0], row[1], cast(dict[str, Json], json.loads(row[2])))

    def draft_fields(self, proposal_id: str, revision: int | None = None) -> dict[str, Json]:
        with closing(sqlite3.connect(self._path)) as db:
            row = db.execute(
                "SELECT fields FROM event_dialogue_reply WHERE proposal_id = ? "
                "AND (? IS NULL OR revision = ?) ORDER BY revision DESC, rowid DESC LIMIT 1",
                (proposal_id, revision, revision),
            ).fetchone()
        return cast(dict[str, Json], json.loads(row[0])) if row is not None else {}

    def save(self, chat_id: int, message_id: int, state: IntakeDraft) -> None:
        with closing(sqlite3.connect(self._path)) as db, db:
            db.execute(
                "INSERT OR REPLACE INTO event_dialogue_reply "
                "(chat_id, message_id, proposal_id, revision, fields) VALUES (?, ?, ?, ?, ?)",
                (chat_id, message_id, state.proposal_id, state.revision, json.dumps(state.fields)),
            )
