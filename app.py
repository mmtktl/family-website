"""A small, authenticated family dashboard. No credentials have defaults."""

from collections import defaultdict, deque
from datetime import datetime, timedelta
import hmac
import json
import os
from pathlib import Path
import secrets
import sqlite3
from threading import Lock
import time
import uuid
import click
from zoneinfo import ZoneInfo

from flask import Flask, abort, flash, g, redirect, render_template, request, session, url_for
from werkzeug.security import check_password_hash
from sqlalchemy import select, insert, delete, update
from storage import USERS, make_engine, initialize, completion, trades, lock_account
from portfolio import parse_trade, ledger, dashboard, money


TASKS = (
    ("plants", "Water the plants", "A little care for our green friends.", "Home", "5 min"),
    ("walk", "Take a family walk", "Twenty minutes outside, together.", "Together", "20 min"),
)


def create_app(test_config=None):
    app = Flask(__name__)
    app.config.from_mapping(
        SECRET_KEY=os.environ.get("FAMILY_SESSION_KEY", ""),
        USERS_JSON=os.environ.get("FAMILY_USERS_JSON", "{}"),
        DATABASE_URL=os.environ.get("FAMILY_DATABASE_URL", ""),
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
    users = json.loads(app.config["USERS_JSON"])
    if (len(app.config["SECRET_KEY"]) < 32 or not isinstance(users, dict)
            or set(users) != set(USERS)
            or any(not isinstance(value, str) or not value.startswith("scrypt:") for value in users.values())):
        raise RuntimeError("Provide FAMILY_SESSION_KEY (32+ characters) and FAMILY_USERS_JSON with both scrypt password hashes.")
    if not app.config["DATABASE_URL"]:
        raise RuntimeError("Provide FAMILY_DATABASE_URL.")
    engine = make_engine(app.config["DATABASE_URL"])
    app.extensions["database"] = engine
    if app.testing:
        initialize(engine)
    timezone = ZoneInfo(app.config["TIMEZONE"])

    # One Gunicorn worker: bounded, in-memory demo throttling. Not a distributed
    # abuse-prevention service. A restart clears the window; all sessions expire.
    failed_logins = defaultdict(deque)
    login_lock = Lock()

    def database():
        if "db" not in g:
            g.db = engine.connect()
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
    # Keep Decimal formatting exact even for large positions (no float conversion).
    app.jinja_env.filters["decimal"] = lambda value, spec=".2f": format(value, spec)
    app.jinja_env.filters["money"] = money
    app.jinja_env.filters["shares"] = lambda value: format(value, ".8f").rstrip("0").rstrip(".")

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
        if request.endpoint not in {"login", "health", "live", "static"} and session.get("username") not in users:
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
            username = request.form.get("username", "")
            valid_password = check_password_hash(users.get(username, users[USERS[0]]), request.form.get("password", ""))
            valid_user = username in users
            if valid_user and valid_password:
                with login_lock:
                    failed_logins["shared-account"].clear()
                session.clear()
                session.permanent = True
                session["authenticated"] = True
                session["username"] = username
                session["csrf"] = secrets.token_urlsafe(32)
                return redirect(url_for("home"))
            error = "The username or password isn't right. Please try again."
        return render_template("login.html", error=error), (401 if error else 200)

    def context():
        today = datetime.now(timezone)
        completed = set(database().execute(select(completion.c.task).where(completion.c.day == today.date().isoformat())).scalars())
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
        with engine.begin() as db:
            # Shared task checkmarks: serialize all toggles on one account row.
            lock_account(db, USERS[0])
            result = db.execute(delete(completion).where(completion.c.day == day, completion.c.task == task_id))
            if result.rowcount == 0:
                db.execute(insert(completion).values(day=day, task=task_id))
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
        database().execute(select(completion.c.task).limit(1))
        database().execute(select(trades.c.id).limit(1))
        return {"status": "ready"}

    @app.get("/savings")
    def savings():
        owner = request.args.get("user", "all")
        if owner not in (*USERS, "all"):
            abort(400)
        return render_template("savings.html", active="savings", selected_user=owner,
                               users=USERS, **dashboard(database(), owner), **context())

    @app.post("/savings/trades")
    def add_trade():
        try:
            values = parse_trade(request.form)
            trade_id = str(uuid.UUID(request.form.get("trade_id", "")))
            with engine.begin() as db:
                owner = session["username"]
                lock_account(db, owner)
                existing = db.execute(select(trades).where(trades.c.id == trade_id)).mappings().first()
                if existing:
                    if existing["owner"] != owner:
                        abort(403)
                    flash("This trade was already saved.")
                else:
                    values.update(id=trade_id, owner=owner, created=datetime.now(ZoneInfo("UTC")).isoformat(), revision=1)
                    rows = list(db.execute(select(trades).where(trades.c.owner == owner)).mappings())
                    ledger([*rows, values])
                    db.execute(insert(trades).values(**values))
                    flash("Trade saved. Prices refresh every 15 minutes.")
        except ValueError as error:
            flash(str(error))
            return redirect(url_for("savings")), 303
        return redirect(url_for("savings")), 303

    @app.post("/savings/trades/<trade_id>/<action>")
    def change_trade(trade_id, action):
        if action not in {"edit", "delete"}:
            abort(404)
        try:
            with engine.begin() as db:
                owner = session["username"]
                lock_account(db, owner)
                row = db.execute(select(trades).where(trades.c.id == trade_id)).mappings().first()
                if row is None:
                    abort(404)
                if row["owner"] != owner:
                    abort(403)
                if str(row["revision"]) != request.form.get("revision"):
                    abort(409, "This trade changed. Reload before editing.")
                rows = list(db.execute(select(trades).where(trades.c.owner == owner, trades.c.id != trade_id)).mappings())
                if action == "edit":
                    values = parse_trade(request.form)
                    ledger([*rows, dict(row, **values)])
                    db.execute(update(trades).where(trades.c.id == trade_id).values(**values, revision=row["revision"] + 1))
                else:
                    if request.form.get("confirm") != "yes":
                        raise ValueError("Confirm deletion of the mistaken trade. To record a sale, add a sell trade instead.")
                    ledger(rows)
                    db.execute(delete(trades).where(trades.c.id == trade_id))
                flash("Trade updated." if action == "edit" else "Mistaken trade deleted.")
        except ValueError as error:
            flash(str(error))
        return redirect(url_for("savings")), 303

    @app.cli.command("init-db")
    def init_db():
        initialize(engine)
        click.echo("Database schema initialized.")

    @app.cli.command("refresh-prices")
    def refresh_prices():
        from prices import refresh
        failures = refresh(engine)
        if failures:
            raise click.ClickException(f"{failures} quote refreshes failed; previous prices retained.")
        click.echo("Quotes refreshed.")

    @app.cli.command("import-tasks")
    @click.argument("sqlite_path", type=click.Path(exists=True))
    def import_tasks(sqlite_path):
        """Import a consistent backup of the old SQLite task database; never delete it."""
        with sqlite3.connect(f"file:{Path(sqlite_path).resolve()}?mode=ro", uri=True) as old:
            rows = old.execute("SELECT day, task FROM completion").fetchall()
        with engine.begin() as db:
            lock_account(db, USERS[0])
            for day, task in rows:
                if not db.execute(select(completion).where(completion.c.day == day, completion.c.task == task)).first():
                    db.execute(insert(completion).values(day=day, task=task))
        click.echo("Task history imported.")

    return app
