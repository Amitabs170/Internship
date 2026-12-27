import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import app as contact_app
from database import (
    get_admin_user_by_username,
    get_contact_messages,
    save_admin_user,
)
from werkzeug.security import generate_password_hash


class ContactApiTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.database_path = Path(self.temp_dir.name) / "test.sqlite3"
        self.database_environment = patch.dict(
            os.environ, {"SQLITE_DB_PATH": str(self.database_path)}
        )
        self.database_environment.start()
        self.addCleanup(self.database_environment.stop)
        self.addCleanup(self.temp_dir.cleanup)
        contact_app.app.config.update(
            TESTING=True,
            SECRET_KEY="test-session-secret",
        )
        save_admin_user("test-admin", generate_password_hash("test-password-long"))
        self.admin_id = get_admin_user_by_username("test-admin")["id"]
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

    def _authenticate(self, csrf_token=None):
        with self.client.session_transaction() as admin_session:
            admin_session["admin_id"] = self.admin_id
            if csrf_token:
                admin_session["_csrf_token"] = csrf_token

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

        self.assertEqual(response.status_code, 302)
        self.assertIn("/admin/login", response.headers["Location"])

    @patch("app.get_contact_messages")
    def test_authenticated_admin_receives_messages_as_json(self, get_messages):
        self._authenticate()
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

        response = self.client.get("/api/admin/messages")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()[0]["id"], 42)
        self.assertEqual(response.get_json()[0]["created_at"], "2026-12-23T10:00:00")

    @patch("app.get_email_notification_status", return_value="failed")
    @patch("app._claim_and_send", return_value=False)
    @patch("app.get_contact_message")
    def test_retry_reports_smtp_failure_as_retryable(
        self, get_message, send_notification, get_status
    ):
        self.client.get("/admin/login")
        with self.client.session_transaction() as admin_session:
            csrf_token = admin_session["_csrf_token"]
            admin_session["admin_id"] = self.admin_id
        get_message.return_value = {
            "id": 42,
            "full_name": "Visitor Name",
            "email": "visitor@example.com",
            "subject": "Project Collaboration",
            "message": "I would like to discuss a project.",
        }

        response = self.client.post(
            "/api/admin/messages/42/retry",
            data={"_csrf_token": csrf_token},
        )

        self.assertEqual(response.status_code, 503)
        self.assertFalse(response.get_json()["notification_sent"])
        self.assertIn("still saved", response.get_json()["message"])
        get_status.assert_called_once_with(42)
        send_notification.assert_called_once()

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
