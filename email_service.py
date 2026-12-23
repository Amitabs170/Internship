import os
import smtplib
import ssl
from datetime import datetime
from email.message import EmailMessage
from email.utils import format_datetime
from typing import Any


def send_contact_notification(contact: dict[str, Any]) -> None:
    username = os.getenv("MAIL_USERNAME", "").strip()
    password = os.getenv("MAIL_PASSWORD", "").strip()
    receiver = os.getenv("MAIL_RECEIVER", "").strip()
    if not username or not password or not receiver:
        raise ValueError("Email service is not configured")

    created_at = contact["created_at"]
    if isinstance(created_at, datetime):
        submitted_at = created_at.strftime("%Y-%m-%d %H:%M:%S")
    else:
        submitted_at = str(created_at)

    message = EmailMessage()
    message["Subject"] = f"New Portfolio Contact Message - {contact['full_name']}"
    message["From"] = username
    message["To"] = receiver
    message["Reply-To"] = contact["email"]
    message["Date"] = format_datetime(datetime.now().astimezone())
    message.set_content(
        f"""Hello Amita,

You have received a new message through your personal portfolio website.

VISITOR DETAILS

Full Name: {contact['full_name']}
Email Address: {contact['email']}
Subject: {contact['subject']}

MESSAGE

{contact['message']}

SUBMISSION DETAILS

Submission Date and Time: {submitted_at}

This message was submitted through Amita's portfolio Contact Me form.

Regards,
Amita Portfolio Notification System
"""
    )

    context = ssl.create_default_context()
    with smtplib.SMTP("smtp.gmail.com", 587, timeout=20) as smtp:
        smtp.ehlo()
        smtp.starttls(context=context)
        smtp.ehlo()
        smtp.login(username, password)
        smtp.send_message(message)
