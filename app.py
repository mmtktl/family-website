"""A small, authenticated family dashboard. No credentials have defaults."""

from collections import defaultdict, deque
from datetime import datetime, timedelta
import hmac
import os
from pathlib import Path
import secrets
import sqlite3
from threading import Lock
import time
from zoneinfo import ZoneInfo

from flask import Flask, abort, flash, g, redirect, render_template, request, session, url_for
from werkzeug.security import check_password_hash


TASKS = (
    ("plants", "Water the plants", "A little care for our green friends.", "Home", "5 min"),
    ("walk", "Take a family walk", "Twenty minutes outside, together.", "Together", "20 min"),
)


def create_app(test_config=None):
    app = Flask(__name__)
    app.config.from_mapping(
        SECRET_KEY=os.environ.get("FAMILY_SESSION_KEY", ""),
        PASSWORD_HASH=os.environ.get("FAMILY_PASSWORD_HASH", ""),
        FAMILY_USERNAME=os.environ.get("FAMILY_USERNAME", "family"),
        DATABASE=os.environ.get("FAMILY_DATABASE", "/data/family.sqlite"),
        TIMEZONE=os.environ.get("FAMILY_TIMEZONE", "Europe/Berlin"),
        TRUSTED_HOSTS=[os.environ.get("FAMILY_HOSTNAME", "family.apps.ocp4.thekutlu.de")],
        SESSION_COOKIE_NAME="__Host-family-session",
        SESSION_COOKIE_SECURE=True,
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        PERMANENT_SESSION_LIFETIME=timedelta(hours=8),
        SESSION_REFRESH_EACH_REQUEST=False,
        MAX_CONTENT_LENGTH=4096,
    )
    if test_config:
        app.config.update(test_config)
    if len(app.config["SECRET_KEY"]) < 32 or not app.config["PASSWORD_HASH"].startswith("scrypt:"):
        raise RuntimeError("Provide a strong FAMILY_SESSION_KEY and a scrypt FAMILY_PASSWORD_HASH.")
    timezone = ZoneInfo(app.config["TIMEZONE"])
    Path(app.config["DATABASE"]).parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(app.config["DATABASE"], timeout=10) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute(
            "CREATE TABLE IF NOT EXISTS completion "
            "(day TEXT NOT NULL, task TEXT NOT NULL, PRIMARY KEY (day, task))"
        )

    # One Gunicorn worker: bounded, in-memory demo throttling. Not a distributed
    # abuse-prevention service. A restart clears the window; all sessions expire.
    failed_logins = defaultdict(deque)
    login_lock = Lock()

    def database():
        if "db" not in g:
            g.db = sqlite3.connect(app.config["DATABASE"], timeout=10)
        return g.db

    @app.teardown_appcontext
    def close_database(_error):
        db = g.pop("db", None)
        if db is not None:
            db.close()

    def csrf_token():
        if "csrf" not in session:
            session["csrf"] = secrets.token_urlsafe(32)
        return session["csrf"]

    app.jinja_env.globals["csrf_token"] = csrf_token

    @app.before_request
    def protect():
        # Host validation happens during routing. Do not mask its 400 response
        # with a login redirect when no safe URL adapter could be constructed.
        if request.routing_exception is not None:
            raise request.routing_exception
        if request.method == "POST":
            expected = session.get("csrf", "")
            supplied = request.form.get("csrf_token", "")
            if not expected or not hmac.compare_digest(expected, supplied):
                abort(400, "Your form expired. Reload the page and try again.")
        if request.endpoint not in {"login", "health", "live", "static"} and not session.get("authenticated"):
            return redirect(url_for("login"))

    @app.after_request
    def security_headers(response):
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "same-origin"
        response.headers["Strict-Transport-Security"] = "max-age=31536000"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; style-src 'self'; img-src 'self' data:; "
            "script-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
        )
        return response

    @app.route("/login", methods=["GET", "POST"])
    def login():
        error = None
        if request.method == "POST":
            now = time.monotonic()
            # A global bucket avoids trusting spoofable forwarding headers and
            # keeps memory bounded. Appropriate only for a tiny family demo.
            with login_lock:
                attempts = failed_logins["shared-account"]
                while attempts and attempts[0] <= now - 60:
                    attempts.popleft()
                if len(attempts) >= 5:
                    return render_template("login.html", error="Too many attempts. Try again in a minute."), 429
                attempts.append(now)
            # Always check the hash, even for an incorrect username.
            valid_password = check_password_hash(app.config["PASSWORD_HASH"], request.form.get("password", ""))
            valid_user = hmac.compare_digest(
                request.form.get("username", "").encode(), app.config["FAMILY_USERNAME"].encode()
            )
            if valid_user and valid_password:
                with login_lock:
                    failed_logins["shared-account"].clear()
                session.clear()
                session.permanent = True
                session["authenticated"] = True
                session["username"] = app.config["FAMILY_USERNAME"]
                session["csrf"] = secrets.token_urlsafe(32)
                return redirect(url_for("home"))
            error = "The username or password isn't right. Please try again."
        return render_template("login.html", error=error), (401 if error else 200)

    def context():
        today = datetime.now(timezone)
        completed = {row[0] for row in database().execute("SELECT task FROM completion WHERE day = ?", (today.date().isoformat(),))}
        return dict(today=today, tasks=TASKS, completed=completed, total=len(TASKS))

    @app.get("/")
    def home():
        return render_template("home.html", active="home", **context())

    @app.get("/tasks")
    def tasks():
        return render_template("tasks.html", active="tasks", **context())

    @app.post("/tasks/<task_id>/toggle")
    def toggle(task_id):
        if task_id not in {task[0] for task in TASKS}:
            abort(404)
        # Reject a stale form after midnight rather than changing the wrong day.
        day = datetime.now(timezone).date().isoformat()
        if request.form.get("day") != day:
            flash("It's a new day. Please try that task again.")
            return redirect(url_for("tasks"))
        with database() as db:
            result = db.execute("DELETE FROM completion WHERE day = ? AND task = ?", (day, task_id))
            if result.rowcount == 0:
                db.execute("INSERT INTO completion (day, task) VALUES (?, ?)", (day, task_id))
        return redirect(url_for("tasks"))

    @app.post("/logout")
    def logout():
        session.clear()
        return redirect(url_for("login"))

    @app.get("/livez")
    def live():
        return {"status": "alive"}

    @app.get("/healthz")
    def health():
        database().execute("SELECT 1 FROM completion LIMIT 1")
        return {"status": "ready"}

    return app
