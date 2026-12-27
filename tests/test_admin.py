import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import app as portfolio_app
from database import (
    delete_contact_message,
    get_admin_user_by_username,
    get_contact_message,
    get_contact_messages,
    get_dashboard_stats,
    get_email_notification_status,
    insert_contact_message,
    save_admin_user,
)
from werkzeug.security import check_password_hash, generate_password_hash


class AdminPanelTests(unittest.TestCase):
    password = "correct-horse-battery-staple"

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.database_path = Path(self.temp_dir.name) / "admin-tests.sqlite3"
        self.database_environment = patch.dict(
            os.environ, {"SQLITE_DB_PATH": str(self.database_path)}
        )
        self.database_environment.start()
        self.addCleanup(self.database_environment.stop)
        self.addCleanup(self.temp_dir.cleanup)
        portfolio_app.app.config.update(
            TESTING=True,
            SECRET_KEY="admin-panel-test-secret",
        )
        save_admin_user("test-admin", generate_password_hash(self.password))
        self.admin_id = get_admin_user_by_username("test-admin")["id"]
        self.client = portfolio_app.app.test_client()

    def _csrf_token(self):
        self.client.get("/admin/login")
        with self.client.session_transaction() as admin_session:
            return admin_session["_csrf_token"]

    def _authenticate(self):
        with self.client.session_transaction() as admin_session:
            admin_session["admin_id"] = self.admin_id
            admin_session["_csrf_token"] = "test-csrf-token"

    def _insert_message(self, message="A message with at least ten characters."):
        return insert_contact_message(
            {
                "full_name": "Visitor Example",
                "email": "visitor@example.com",
                "subject": "General Inquiry",
                "message": message,
            }
        )

    def test_login_hashes_password_and_rejects_invalid_credentials(self):
        response = self.client.get("/admin/login")
        self.assertEqual(response.status_code, 200)
        self.assertNotIn(self.password.encode(), response.data)
        csrf = self._csrf_token()

        no_csrf = self.client.post(
            "/admin/login",
            data={"username": "test-admin", "password": self.password},
        )
        self.assertEqual(no_csrf.status_code, 400)

        invalid_user = self.client.post(
            "/admin/login",
            data={
                "username": "unknown-admin",
                "password": self.password,
                "_csrf_token": csrf,
            },
        )
        self.assertEqual(invalid_user.status_code, 200)
        self.assertIn(b"Invalid username or password.", invalid_user.data)

        invalid_password = self.client.post(
            "/admin/login",
            data={
                "username": "test-admin",
                "password": "incorrect-password",
                "_csrf_token": csrf,
            },
        )
        self.assertEqual(invalid_password.status_code, 200)
        self.assertIn(b"Invalid username or password.", invalid_password.data)

        valid_login = self.client.post(
            "/admin/login",
            data={
                "username": "test-admin",
                "password": self.password,
                "_csrf_token": csrf,
            },
        )
        self.assertEqual(valid_login.status_code, 302)
        self.assertIn("/admin/dashboard", valid_login.headers["Location"])
        stored_admin = get_admin_user_by_username("test-admin")
        self.assertNotEqual(stored_admin["password_hash"], self.password)
        self.assertTrue(check_password_hash(stored_admin["password_hash"], self.password))

    @patch("app.save_admin_user")
    @patch("app.get_admin_user_count", return_value=0)
    def test_environment_admin_password_is_hashed_before_storage(
        self, _get_admin_count, save_admin
    ):
        configured_password = "new-unique-admin-password-2026"
        with patch.dict(
            os.environ,
            {
                "ADMIN_USERNAME": "configured-admin",
                "ADMIN_PASSWORD": configured_password,
            },
        ):
            portfolio_app._seed_admin_from_environment()

        save_admin.assert_called_once()
        username, password_hash = save_admin.call_args.args
        self.assertEqual(username, "configured-admin")
        self.assertNotEqual(password_hash, configured_password)
        self.assertTrue(check_password_hash(password_hash, configured_password))

    def test_admin_pages_require_authentication_and_template_is_not_public(self):
        for path in (
            "/admin/dashboard",
            "/admin/messages",
            "/admin/messages/1",
            "/api/admin/messages",
        ):
            response = self.client.get(path)
            self.assertEqual(response.status_code, 302, path)
            self.assertIn("/admin/login", response.headers["Location"])
        self.assertEqual(self.client.get("/admin.html").status_code, 404)

    @patch("app.get_admin_user_count", return_value=0)
    def test_login_shows_setup_notice_when_no_admin_exists(self, _admin_count):
        self.client.get("/admin/login")
        with self.client.session_transaction() as admin_session:
            csrf = admin_session["_csrf_token"]

        response = self.client.post(
            "/admin/login",
            data={
                "username": "test-admin",
                "password": self.password,
                "_csrf_token": csrf,
            },
        )

        self.assertEqual(response.status_code, 503)
        self.assertIn(b"Admin login is not configured.", response.data)
        self.assertNotIn(b"Invalid username or password.", response.data)

    def test_dashboard_and_message_details_are_dynamic_and_escaped(self):
        stored = self._insert_message("<script>alert('x')</script>")
        self._authenticate()

        dashboard = self.client.get("/admin/dashboard")
        self.assertEqual(dashboard.status_code, 200)
        self.assertIn(b"Welcome to Amita's Admin Panel", dashboard.data)
        self.assertIn(b"Total Messages", dashboard.data)
        self.assertIn(b"1", dashboard.data)
        self.assertEqual(get_dashboard_stats()["total_records"], 2)

        detail = self.client.get(f"/admin/messages/{stored['id']}")
        self.assertEqual(detail.status_code, 200)
        self.assertIn(b"&lt;script&gt;", detail.data)
        self.assertNotIn(b"<script>alert", detail.data)

    def test_delete_requires_csrf_confirmation_and_updates_stats(self):
        stored = self._insert_message()
        self._authenticate()

        detail = self.client.get(f"/admin/messages/{stored['id']}")
        self.assertIn(b"confirm(", detail.data)
        no_csrf = self.client.post(f"/admin/messages/{stored['id']}/delete")
        self.assertEqual(no_csrf.status_code, 400)
        self.assertIsNotNone(get_contact_message(stored["id"]))

        with self.client.session_transaction() as admin_session:
            csrf = admin_session["_csrf_token"]
        deleted = self.client.post(
            f"/admin/messages/{stored['id']}/delete",
            data={"_csrf_token": csrf},
        )
        self.assertEqual(deleted.status_code, 302)
        self.assertIsNone(get_contact_message(stored["id"]))
        self.assertIsNone(get_email_notification_status(stored["id"]))
        self.assertEqual(get_dashboard_stats()["total_messages"], 0)
        self.assertFalse(delete_contact_message(stored["id"]))

        get_messages = self.client.get("/admin/messages")
        self.assertIn(b"No contact messages have been received yet.", get_messages.data)

    def test_message_list_is_paginated_newest_first_and_logout_clears_session(self):
        for index in range(21):
            self._insert_message(f"Message number {index:02d} has enough characters.")
        self._authenticate()

        first_page = self.client.get("/admin/messages")
        self.assertEqual(first_page.status_code, 200)
        self.assertIn(b"Page 1 of 2", first_page.data)
        self.assertIn(b"<td>21</td>", first_page.data)
        self.assertNotIn(b"<td>1</td>", first_page.data)

        second_page = self.client.get("/admin/messages?page=2")
        self.assertIn(b"Page 2 of 2", second_page.data)
        self.assertIn(b"<td>1</td>", second_page.data)

        with self.client.session_transaction() as admin_session:
            csrf = admin_session["_csrf_token"]
        logout = self.client.post(
            "/admin/logout",
            data={"_csrf_token": csrf},
        )
        self.assertEqual(logout.status_code, 302)
        self.assertIn("/admin/login", logout.headers["Location"])
        self.assertEqual(self.client.get("/admin/dashboard").status_code, 302)

    def test_get_logout_clears_the_admin_session(self):
        self._authenticate()

        response = self.client.get("/admin/logout")

        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.client.get("/admin/dashboard").status_code, 302)


if __name__ == "__main__":
    unittest.main()
