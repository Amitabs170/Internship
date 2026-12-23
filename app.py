import logging
import os
import re
import secrets
import smtplib
import sqlite3
import threading
import time
from collections import defaultdict, deque
from datetime import date, datetime
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from flask import Flask, jsonify, request, send_from_directory
from database import (
    claim_email_notification,
    get_contact_message,
    get_contact_messages,
    insert_contact_message,
    update_email_notification,
)
from email_service import send_contact_notification


load_dotenv()
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

BASE_DIR = Path(__file__).resolve().parent
SUBJECTS = {
    "general-inquiry": "General Inquiry",
    "project-collaboration": "Project Collaboration",
    "internship-opportunity": "Internship Opportunity",
    "job-opportunity": "Job Opportunity",
    "technical-discussion": "Technical Discussion",
    "other": "Other",
}
EMAIL_PATTERN = re.compile(
    r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@"
    r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+$"
)
RATE_LIMIT_WINDOW_SECONDS = 600
RATE_LIMIT_MAX_REQUESTS = 5
_rate_attempts: defaultdict[str, deque[float]] = defaultdict(deque)
_rate_lock = threading.Lock()

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 64 * 1024
app.config["ADMIN_USERNAME"] = os.getenv("ADMIN_USERNAME", "")
app.config["ADMIN_PASSWORD"] = os.getenv("ADMIN_PASSWORD", "")


def _json_safe(value: Any) -> Any:
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    raise TypeError(f"Cannot serialize {type(value).__name__}")


@app.errorhandler(413)
def request_too_large(_error):
    return jsonify(success=False, message="The submitted data is too large."), 413


def _validate_contact(data: Any) -> tuple[dict[str, str] | None, str | None]:
    if not isinstance(data, dict):
        return None, "Request body must be a JSON object."

    if data.get("website", ""):
        return None, "Invalid submission."

    full_name = data.get("full_name")
    email = data.get("email")
    subject = data.get("subject")
    message = data.get("message")
    if not all(isinstance(value, str) for value in (full_name, email, subject, message)):
        return None, "All fields are required."

    full_name = " ".join(full_name.split())
    email = email.strip()
    message = message.strip()
    subject = subject.strip()

    if not full_name or len(full_name) > 100:
        return None, "Full name is required and must be 100 characters or fewer."
    local_part = email.rsplit("@", 1)[0]
    if (
        not email
        or len(email) > 150
        or not EMAIL_PATTERN.fullmatch(email)
        or len(local_part) > 64
        or local_part.startswith(".")
        or local_part.endswith(".")
        or ".." in local_part
    ):
        return None, "Enter a valid email address."
    if subject not in SUBJECTS:
        return None, "Choose a valid subject."
    if not message or len(message) < 10 or len(message) > 5000:
        return None, "Message must be between 10 and 5000 characters."

    return {
        "full_name": full_name,
        "email": email,
        "subject": SUBJECTS[subject],
        "message": message,
    }, None


def _is_rate_limited(client_key: str) -> bool:
    now = time.monotonic()
    cutoff = now - RATE_LIMIT_WINDOW_SECONDS
    with _rate_lock:
        attempts = _rate_attempts[client_key]
        while attempts and attempts[0] <= cutoff:
            attempts.popleft()
        if len(attempts) >= RATE_LIMIT_MAX_REQUESTS:
            return True
        attempts.append(now)
        return False


def _claim_and_send(contact: dict[str, Any], expected_status: str) -> bool:
    contact_id = int(contact["id"])
    if not claim_email_notification(contact_id, expected_status):
        return False

    try:
        send_contact_notification(contact)
    except (OSError, smtplib.SMTPException, ValueError) as error:
        logger.warning(
            "Email notification failed for contact %s (%s)",
            contact_id,
            type(error).__name__,
        )
        update_email_notification(contact_id, "failed", type(error).__name__)
        return False

    try:
        update_email_notification(contact_id, "sent")
    except sqlite3.Error as error:
        logger.error(
            "Notification sent for contact %s but its status could not be saved (%s)",
            contact_id,
            type(error).__name__,
        )
    return True


def _admin_authorized() -> bool:
    credentials = request.authorization
    username = app.config.get("ADMIN_USERNAME", "")
    password = app.config.get("ADMIN_PASSWORD", "")
    if not username or not password:
        return False
    return bool(
        credentials
        and credentials.type == "basic"
        and secrets.compare_digest(credentials.username, username)
        and secrets.compare_digest(credentials.password, password)
    )


def _admin_auth_error():
    if not app.config.get("ADMIN_USERNAME") or not app.config.get("ADMIN_PASSWORD"):
        return jsonify(success=False, message="Administrator access is not configured."), 503
    response = jsonify(success=False, message="Administrator authentication required.")
    response.status_code = 401
    response.headers["WWW-Authenticate"] = 'Basic realm="Portfolio messages"'
    return response


@app.get("/")
def portfolio():
    return send_from_directory(BASE_DIR, "welcome.html")


@app.get("/profile.webp")
def profile_photo():
    return send_from_directory(BASE_DIR, "profile.webp", mimetype="image/webp")


@app.post("/api/contact")
def create_contact():
    if not request.is_json:
        return jsonify(success=False, message="Send the form as JSON."), 415
    if _is_rate_limited(request.remote_addr or "unknown"):
        return jsonify(success=False, message="Too many submissions. Please try again later."), 429

    contact, error = _validate_contact(request.get_json(silent=True))
    if error:
        return jsonify(success=False, message=error), 400

    try:
        saved_contact = insert_contact_message(contact)
    except sqlite3.Error as error:
        logger.error("Could not store contact message (%s)", type(error).__name__)
        return (
            jsonify(success=False, stored=False, message="Could not save your message. Please try again later."),
            503,
        )

    try:
        notification_sent = _claim_and_send(saved_contact, "pending")
    except sqlite3.Error as error:
        logger.error(
            "Could not update notification status for contact %s (%s)",
            saved_contact["id"],
            type(error).__name__,
        )
        notification_sent = False

    response = {
        "success": True,
        "stored": True,
        "notification_sent": notification_sent,
        "message": "Your message was stored.",
    }
    return jsonify(response), 200 if notification_sent else 202


@app.get("/api/admin/messages")
def admin_messages():
    if not _admin_authorized():
        return _admin_auth_error()
    try:
        messages = get_contact_messages()
    except sqlite3.Error as error:
        logger.error("Could not retrieve contact messages (%s)", type(error).__name__)
        return jsonify(success=False, message="Messages are temporarily unavailable."), 503
    return app.response_class(
        response=app.json.dumps(messages, default=_json_safe),
        status=200,
        mimetype="application/json",
    )


@app.post("/api/admin/messages/<int:contact_id>/retry")
def retry_contact_notification(contact_id: int):
    if not _admin_authorized():
        return _admin_auth_error()
    try:
        contact = get_contact_message(contact_id)
        if contact is None:
            return jsonify(success=False, message="Message not found."), 404
        sent = _claim_and_send(contact, "failed")
    except sqlite3.Error as error:
        logger.error(
            "Could not retry notification for contact %s (%s)",
            contact_id,
            type(error).__name__,
        )
        return jsonify(success=False, message="Notification retry is temporarily unavailable."), 503
    if not sent:
        return jsonify(success=False, message="This notification is not eligible for retry."), 409
    return jsonify(success=True, notification_sent=True)


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000, debug=False)
