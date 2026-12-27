import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from database import (
    claim_email_notification,
    get_contact_message,
    get_contact_messages,
    get_email_notification_status,
    insert_contact_message,
    update_email_notification,
)


class SQLiteDatabaseTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.database_path = Path(self.temp_dir.name) / "test.sqlite3"
        self.environment = patch.dict(
            os.environ, {"SQLITE_DB_PATH": str(self.database_path)}
        )
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.addCleanup(self.temp_dir.cleanup)
        self.contact = {
            "full_name": "Visitor Name",
            "email": "visitor@example.com",
            "subject": "Project Collaboration",
            "message": "I would like to discuss a project.",
        }

    def test_message_persists_and_notification_can_be_retried(self):
        saved = insert_contact_message(self.contact)
        self.assertTrue(self.database_path.exists())
        self.assertTrue(claim_email_notification(saved["id"], "pending"))
        self.assertEqual(get_email_notification_status(saved["id"]), "sending")
        update_email_notification(saved["id"], "failed", "SMTPException")

        self.assertTrue(claim_email_notification(saved["id"], "failed"))
        self.assertFalse(claim_email_notification(saved["id"], "failed"))
        self.assertEqual(get_email_notification_status(saved["id"]), "sending")

        stored = get_contact_message(saved["id"])
        self.assertIsNotNone(stored)
        self.assertEqual(stored["message"], self.contact["message"])
        self.assertEqual(len(get_contact_messages()), 1)


if __name__ == "__main__":
    unittest.main()
