import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import app as contact_app
from database import get_contact_messages


class ContactApiTests(unittest.TestCase):
    def setUp(self):
        contact_app.app.config.update(
            TESTING=True,
            ADMIN_USERNAME="test-admin",
            ADMIN_PASSWORD="test-password",
        )
        with contact_app._rate_lock:
            contact_app._rate_attempts.clear()
        self.client = contact_app.app.test_client()
        self.payload = {
            "full_name": "Visitor Name",
            "email": "visitor@example.com",
            "subject": "project-collaboration",
            "message": "I would like to discuss a project.",
            "website": "",
        }

    @patch("app.insert_contact_message")
    def test_rejects_invalid_email_before_storage(self, insert_message):
        self.payload["email"] = "not-an-email"

        response = self.client.post("/api/contact", json=self.payload)

        self.assertEqual(response.status_code, 400)
        insert_message.assert_not_called()

    @patch("app._claim_and_send", return_value=True)
    @patch("app.insert_contact_message")
    def test_success_response_requires_saved_and_notified_message(
        self, insert_message, send_notification
    ):
        insert_message.return_value = {
            **self.payload,
            "id": 42,
            "created_at": datetime(2026, 12, 23, 10, 0),
        }

        response = self.client.post("/api/contact", json=self.payload)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.get_json(),
            {
                "success": True,
                "stored": True,
                "notification_sent": True,
                "message": "Your message was stored.",
            },
        )
        send_notification.assert_called_once()

    @patch("app._claim_and_send", return_value=False)
    @patch("app.insert_contact_message")
    def test_notification_failure_preserves_saved_message(
        self, insert_message, send_notification
    ):
        insert_message.return_value = {
            **self.payload,
            "id": 43,
            "created_at": datetime(2026, 12, 23, 10, 0),
        }

        response = self.client.post("/api/contact", json=self.payload)

        self.assertEqual(response.status_code, 202)
        self.assertTrue(response.get_json()["stored"])
        self.assertFalse(response.get_json()["notification_sent"])
        send_notification.assert_called_once()

    def test_admin_messages_requires_authentication(self):
        response = self.client.get("/api/admin/messages")

        self.assertEqual(response.status_code, 401)
        self.assertIn("WWW-Authenticate", response.headers)

    @patch("app.get_contact_messages")
    def test_authenticated_admin_receives_messages_as_json(self, get_messages):
        get_messages.return_value = [
            {
                "id": 42,
                "full_name": "Visitor Name",
                "email": "visitor@example.com",
                "subject": "Project Collaboration",
                "message": "I would like to discuss a project.",
                "created_at": datetime(2026, 12, 23, 10, 0),
            }
        ]

        response = self.client.get(
            "/api/admin/messages",
            auth=("test-admin", "test-password"),
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()[0]["id"], 42)
        self.assertEqual(response.get_json()[0]["created_at"], "2026-12-23T10:00:00")

    def test_flask_serves_the_existing_portfolio_and_profile_image(self):
        with self.client.get("/") as page_response, self.client.get(
            "/profile.webp"
        ) as image_response:
            self.assertEqual(page_response.status_code, 200)
            self.assertIn(b"Let's Build Something Together.", page_response.data)
            self.assertEqual(image_response.status_code, 200)
            self.assertEqual(image_response.mimetype, "image/webp")

    @patch("app.send_contact_notification")
    def test_contact_endpoint_persists_to_sqlite(self, send_notification):
        with tempfile.TemporaryDirectory() as temp_dir:
            database_path = Path(temp_dir) / "portfolio.sqlite3"
            with patch.dict(os.environ, {"SQLITE_DB_PATH": str(database_path)}):
                response = self.client.post("/api/contact", json=self.payload)
                saved_messages = get_contact_messages()
                database_was_created = database_path.exists()

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.get_json()["stored"])
        self.assertTrue(database_was_created)
        self.assertEqual(len(saved_messages), 1)
        self.assertEqual(saved_messages[0]["email"], self.payload["email"])
        send_notification.assert_called_once()


if __name__ == "__main__":
    unittest.main()
