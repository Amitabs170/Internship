import os
import sqlite3
from pathlib import Path
from typing import Any


DEFAULT_DATABASE_PATH = (
    Path(__file__).resolve().parent / "instance" / "amita_portfolio.sqlite3"
)


def _connect() -> sqlite3.Connection:
    database_path = Path(
        os.getenv("SQLITE_DB_PATH", str(DEFAULT_DATABASE_PATH))
    ).expanduser()
    database_path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(database_path, timeout=10)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS contact_messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            full_name TEXT NOT NULL CHECK(length(full_name) <= 100),
            email TEXT NOT NULL CHECK(length(email) <= 150),
            subject TEXT NOT NULL CHECK(length(subject) <= 200),
            message TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS contact_email_notifications (
            contact_id INTEGER PRIMARY KEY,
            status TEXT NOT NULL DEFAULT 'pending'
                CHECK(status IN ('pending', 'sending', 'sent', 'failed')),
            attempt_count INTEGER NOT NULL DEFAULT 0,
            last_error TEXT,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (contact_id) REFERENCES contact_messages(id)
                ON DELETE CASCADE
        );
        """
    )
    return connection


def insert_contact_message(contact: dict[str, str]) -> dict[str, Any]:
    connection = _connect()
    try:
        cursor = connection.execute(
            """
            INSERT INTO contact_messages (full_name, email, subject, message)
            VALUES (?, ?, ?, ?)
            """,
            (
                contact["full_name"],
                contact["email"],
                contact["subject"],
                contact["message"],
            ),
        )
        contact_id = int(cursor.lastrowid)
        connection.execute(
            """
            INSERT INTO contact_email_notifications (contact_id, status)
            VALUES (?, 'pending')
            """,
            (contact_id,),
        )
        row = connection.execute(
            "SELECT created_at FROM contact_messages WHERE id = ?",
            (contact_id,),
        ).fetchone()
        connection.commit()
        return {**contact, "id": contact_id, "created_at": row["created_at"]}
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def claim_email_notification(contact_id: int, expected_status: str) -> bool:
    connection = _connect()
    try:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute(
            """
            SELECT status
            FROM contact_email_notifications
            WHERE contact_id = ?
            """,
            (contact_id,),
        ).fetchone()
        if row is None or row["status"] != expected_status:
            connection.rollback()
            return False

        connection.execute(
            """
            UPDATE contact_email_notifications
            SET status = 'sending',
                attempt_count = attempt_count + 1,
                last_error = NULL,
                updated_at = CURRENT_TIMESTAMP
            WHERE contact_id = ?
            """,
            (contact_id,),
        )
        connection.commit()
        return True
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def update_email_notification(
    contact_id: int, status: str, error: str | None = None
) -> None:
    connection = _connect()
    try:
        connection.execute(
            """
            UPDATE contact_email_notifications
            SET status = ?, last_error = ?, updated_at = CURRENT_TIMESTAMP
            WHERE contact_id = ?
            """,
            (status, error, contact_id),
        )
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def get_contact_message(contact_id: int) -> dict[str, Any] | None:
    connection = _connect()
    try:
        row = connection.execute(
            """
            SELECT id, full_name, email, subject, message, created_at
            FROM contact_messages
            WHERE id = ?
            """,
            (contact_id,),
        ).fetchone()
        return dict(row) if row is not None else None
    finally:
        connection.close()


def get_contact_messages() -> list[dict[str, Any]]:
    connection = _connect()
    try:
        rows = connection.execute(
            """
            SELECT id, full_name, email, subject, message, created_at
            FROM contact_messages
            ORDER BY created_at DESC, id DESC
            """
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        connection.close()
