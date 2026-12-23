import os
import unittest
from datetime import datetime
from unittest.mock import patch

from email_service import send_contact_notification


class EmailServiceTests(unittest.TestCase):
    @patch.dict(
        os.environ,
        {
            "MAIL_USERNAME": "amitabs170@gmail.com",
            "MAIL_PASSWORD": "test-app-password",
            "MAIL_RECEIVER": "amitabs170@gmail.com",
        },
        clear=False,
    )
    @patch("email_service.smtplib.SMTP")
    def test_notification_uses_owner_sender_and_visitor_reply_to(self, smtp_class):
        smtp = smtp_class.return_value.__enter__.return_value
        contact = {
            "full_name": "Visitor Name",
            "email": "visitor@example.com",
            "subject": "Project Collaboration",
            "message": "I would like to discuss a project.",
            "created_at": datetime(2026, 12, 23, 10, 0),
        }

        send_contact_notification(contact)

        smtp_class.assert_called_once_with("smtp.gmail.com", 587, timeout=20)
        smtp.starttls.assert_called_once()
        smtp.login.assert_called_once_with("amitabs170@gmail.com", "test-app-password")
        email_message = smtp.send_message.call_args.args[0]
        self.assertEqual(email_message["From"], "amitabs170@gmail.com")
        self.assertEqual(email_message["To"], "amitabs170@gmail.com")
        self.assertEqual(email_message["Reply-To"], "visitor@example.com")
        self.assertIn(contact["message"], email_message.get_content())


if __name__ == "__main__":
    unittest.main()
