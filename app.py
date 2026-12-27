import logging
import math
import os
import re
import secrets
import smtplib
import sqlite3
import threading
import time
from collections import defaultdict, deque
from datetime import date, datetime, timedelta
from functools import wraps
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from flask import (
    Flask,
    abort,
    flash,
    get_flashed_messages,
    g,
    jsonify,
    redirect,
    render_template,
    request,
    send_from_directory,
    session,
    url_for,
)
from werkzeug.security import check_password_hash, generate_password_hash

from database import (
    claim_email_notification,
    delete_contact_message,
    get_admin_user_by_id,
    get_admin_user_by_username,
    get_admin_user_count,
    get_contact_message,
    get_contact_messages,
    get_dashboard_stats,
    get_email_notification_status,
    insert_contact_message,
    save_admin_user,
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
ADMIN_PAGE_SIZE = 20
ADMIN_CSRF_ENDPOINTS = {
    "admin_login",
    "admin_delete_message",
    "admin_logout",
    "retry_contact_notification",
}
_rate_attempts: defaultdict[str, deque[float]] = defaultdict(deque)
_rate_lock = threading.Lock()

app = Flask(__name__, template_folder=str(BASE_DIR))
configured_secret_key = os.getenv("SECRET_KEY", "")
if len(configured_secret_key) < 32:
    logger.warning("SECRET_KEY is missing or too short; using a temporary random key")
    configured_secret_key = secrets.token_urlsafe(48)
app.secret_key = configured_secret_key
app.config["MAX_CONTENT_LENGTH"] = 64 * 1024
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["SESSION_COOKIE_SECURE"] = os.getenv(
    "SESSION_COOKIE_SECURE", ""
).lower() in {"1", "true", "yes"}
app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(hours=8)

def _seed_admin_from_environment() -> None:
    username = os.getenv("ADMIN_USERNAME", "").strip()
    password = os.getenv("ADMIN_PASSWORD", "")
    try:
        get_admin_user_count()
        if not username or len(username) > 80 or len(password) < 16:
            logger.warning(
                "Admin account not seeded; configure ADMIN_USERNAME and a "
                "16-character-or-longer ADMIN_PASSWORD in .env"
            )
            return
        save_admin_user(username, generate_password_hash(password))
    except sqlite3.Error as error:
        logger.error("Could not initialize admin account (%s)", type(error).__name__)


_seed_admin_from_environment()


def _csrf_token() -> str:
    token = session.get("_csrf_token")
    if not token:
        token = secrets.token_urlsafe(32)
        session["_csrf_token"] = token
    return token


app.jinja_env.globals["csrf_token"] = _csrf_token


@app.before_request
def validate_admin_csrf():
    if request.method != "POST" or request.endpoint not in ADMIN_CSRF_ENDPOINTS:
        return None
    expected = session.get("_csrf_token", "")
    supplied = request.form.get("_csrf_token", "") or request.headers.get(
        "X-CSRF-Token", ""
    )
    if not expected or not supplied or not secrets.compare_digest(expected, supplied):
        abort(400, description="The form expired. Reload the page and try again.")
    return None


@app.after_request
def prevent_admin_page_caching(response):
    if request.path.startswith("/admin") or request.path.startswith("/api/admin"):
        response.headers["Cache-Control"] = "no-store"
    return response


def admin_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        admin_id = session.get("admin_id")
        if not isinstance(admin_id, int):
            return redirect(url_for("admin_login"))
        try:
            admin = get_admin_user_by_id(admin_id)
        except sqlite3.Error as error:
            logger.error("Could not validate admin session (%s)", type(error).__name__)
            abort(503)
        if admin is None:
            session.clear()
            return redirect(url_for("admin_login"))
        g.admin_username = admin["username"]
        return view(*args, **kwargs)

    return wrapped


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


@app.get("/admin")
def admin_home():
    endpoint = "admin_dashboard" if session.get("admin_id") else "admin_login"
    return redirect(url_for(endpoint))


@app.route("/admin/login", methods=["GET", "POST"])
def admin_login():
    try:
        admin_configured = get_admin_user_count() > 0
    except sqlite3.Error as error:
        logger.error("Could not check admin setup (%s)", type(error).__name__)
        abort(503)

    if not admin_configured:
        get_flashed_messages()
        return (
            render_template(
                "admin.html",
                page="login",
                admin_configured=False,
            ),
            503 if request.method == "POST" else 200,
        )

    if session.get("admin_id"):
        return redirect(url_for("admin_dashboard"))

    if request.method == "POST":
        if _is_rate_limited(f"admin-login:{request.remote_addr or 'unknown'}"):
            flash("Too many login attempts. Please try again later.", "error")
            return (
                render_template(
                    "admin.html",
                    page="login",
                    admin_configured=True,
                ),
                429,
            )
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        try:
            admin = get_admin_user_by_username(username)
        except sqlite3.Error as error:
            logger.error("Could not verify admin login (%s)", type(error).__name__)
            abort(503)

        if admin and check_password_hash(admin["password_hash"], password):
            session.clear()
            session["admin_id"] = admin["id"]
            session.permanent = True
            return redirect(url_for("admin_dashboard"))
        flash("Invalid username or password.", "error")

    return render_template("admin.html", page="login", admin_configured=admin_configured)


@app.get("/admin/logout")
def admin_logout_get():
    session.clear()
    return redirect(url_for("admin_login"))


@app.post("/admin/logout")
def admin_logout():
    session.clear()
    return redirect(url_for("admin_login"))


@app.get("/admin/dashboard")
@admin_required
def admin_dashboard():
    try:
        stats = get_dashboard_stats()
        messages = get_contact_messages(limit=5)
    except sqlite3.Error as error:
        logger.error("Could not load admin dashboard (%s)", type(error).__name__)
        abort(503)
    return render_template(
        "admin.html",
        page="dashboard",
        stats=stats,
        messages=messages,
        admin_username=g.admin_username,
    )


@app.get("/admin/messages")
@admin_required
def admin_messages_page():
    requested_page = request.args.get("page", 1, type=int) or 1
    try:
        stats = get_dashboard_stats()
        total_pages = max(1, math.ceil(stats["total_messages"] / ADMIN_PAGE_SIZE))
        page_number = min(max(requested_page, 1), total_pages)
        messages = get_contact_messages(
            limit=ADMIN_PAGE_SIZE,
            offset=(page_number - 1) * ADMIN_PAGE_SIZE,
        )
    except sqlite3.Error as error:
        logger.error("Could not load admin messages (%s)", type(error).__name__)
        abort(503)
    return render_template(
        "admin.html",
        page="messages",
        stats=stats,
        messages=messages,
        page_number=page_number,
        total_pages=total_pages,
        admin_username=g.admin_username,
    )


@app.get("/admin/messages/<int:message_id>")
@admin_required
def admin_message_detail(message_id: int):
    try:
        message = get_contact_message(message_id)
    except sqlite3.Error as error:
        logger.error("Could not load contact message (%s)", type(error).__name__)
        abort(503)
    if message is None:
        flash("That message could not be found.", "error")
        return redirect(url_for("admin_messages_page"))
    return render_template(
        "admin.html",
        page="detail",
        message=message,
        admin_username=g.admin_username,
    )


@app.post("/admin/messages/<int:message_id>/delete")
@admin_required
def admin_delete_message(message_id: int):
    try:
        deleted = delete_contact_message(message_id)
    except sqlite3.Error as error:
        logger.error("Could not delete contact message (%s)", type(error).__name__)
        flash("The message could not be deleted. Please try again.", "error")
        return redirect(url_for("admin_messages_page"))
    if deleted:
        flash("Message deleted.", "success")
    else:
        flash("That message could not be found.", "error")
    return redirect(url_for("admin_messages_page"))


@app.get("/api/admin/messages")
@admin_required
def admin_messages():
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
@admin_required
def retry_contact_notification(contact_id: int):
    try:
        contact = get_contact_message(contact_id)
        if contact is None:
            return jsonify(success=False, message="Message not found."), 404
        sent = _claim_and_send(contact, "failed")
        if not sent:
            status = get_email_notification_status(contact_id)
            if status == "failed":
                return (
                    jsonify(
                        success=False,
                        notification_sent=False,
                        message=(
                            "The message is still saved, but its email notification "
                            "failed. Check the Gmail settings and try again."
                        ),
                    ),
                    503,
                )
            return (
                jsonify(
                    success=False,
                    message="This notification is already being processed or was sent.",
                ),
                409,
            )
    except sqlite3.Error as error:
        logger.error(
            "Could not retry notification for contact %s (%s)",
            contact_id,
            type(error).__name__,
        )
        return jsonify(success=False, message="Notification retry is temporarily unavailable."), 503
    return jsonify(success=True, notification_sent=True)


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000, debug=False)
