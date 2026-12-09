import base64
import json
from datetime import datetime
import importlib.util
from pathlib import Path
import re
import sys
import sqlite3
import tempfile
import unittest
from zoneinfo import ZoneInfo

from werkzeug.security import generate_password_hash


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app import create_app  # noqa: E402

spec = importlib.util.spec_from_file_location("credentials", ROOT / "scripts/credentials.py")
credentials = importlib.util.module_from_spec(spec)
spec.loader.exec_module(credentials)


class FamilyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.password = "a-test-password-not-for-real-use"
        cls.password_hash = generate_password_hash(cls.password, method="scrypt:32768:8:1")
        cls.second_password = "a-different-test-password-for-selisko"
        cls.second_hash = generate_password_hash(cls.second_password, method="scrypt:32768:8:1")

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.config = dict(
            TESTING=True, SECRET_KEY="test-signing-key-with-at-least-32-characters",
            USERS_JSON=json.dumps({"mmtktl": self.password_hash, "selisko": self.second_hash}),
            DATABASE_URL="sqlite:///" + str(Path(self.directory.name) / "family.sqlite"),
            TIMEZONE="Europe/Berlin", TRUSTED_HOSTS=["localhost"],
        )
        self.app = create_app(self.config)
        self.addCleanup(self.app.extensions['database'].dispose)
        self.client = self.app.test_client()

    def get(self, path):
        return self.client.get(path, base_url="https://localhost")

    def post(self, path, data):
        return self.client.post(path, data=data, base_url="https://localhost")

    def csrf(self, path="/login"):
        page = self.get(path).get_data(as_text=True)
        return re.search(r'name="csrf_token" value="([^"]+)"', page).group(1)

    def login(self, password=None, username="mmtktl"):
        return self.post("/login", dict(csrf_token=self.csrf(), username=username, password=password or self.password))

    def test_home_and_tasks_require_login(self):
        for path in ("/", "/tasks", "/savings"):
            response = self.get(path)
            self.assertEqual(response.status_code, 302)
            self.assertTrue(response.location.endswith("/login"))

    def test_login_and_two_demo_tasks(self):
        self.assertEqual(self.login().status_code, 302)
        self.assertIn("Hello, world", self.get("/").get_data(as_text=True))
        html = self.get("/tasks").get_data(as_text=True)
        self.assertIn("Water the plants", html)
        self.assertIn("Take a family walk", html)
        self.assertEqual(html.count('class="task-row '), 2)

    def test_bad_password_and_unicode_username_are_rejected(self):
        self.assertEqual(self.login("wrong-password").status_code, 401)
        self.assertEqual(self.login(username="familý").status_code, 401)
        self.assertEqual(self.get("/").status_code, 302)

    def test_csrf_required_for_login_logout_and_task_changes(self):
        self.assertEqual(self.post("/login", dict(username="family", password=self.password)).status_code, 400)
        self.login()
        for path in ("/logout", "/tasks/plants/toggle"):
            self.assertEqual(self.post(path, {}).status_code, 400)
        self.assertEqual(self.get("/tasks/plants/toggle").status_code, 405)

    def test_toggle_is_persistent_and_can_be_undone(self):
        self.login()
        today = datetime.now(ZoneInfo("Europe/Berlin")).date().isoformat()
        data = dict(csrf_token=self.csrf("/tasks"), day=today)
        self.assertEqual(self.post("/tasks/plants/toggle", data).status_code, 302)
        self.assertIn("1 of 2 done", self.get("/tasks").get_data(as_text=True))
        other = create_app(self.config).test_client()
        other.post("/login", data=dict(csrf_token=re.search(r'name="csrf_token" value="([^"]+)"', other.get("/login", base_url="https://localhost").text).group(1), username="mmtktl", password=self.password), base_url="https://localhost")
        self.assertIn("1 of 2 done", other.get("/tasks", base_url="https://localhost").text)
        self.post("/tasks/plants/toggle", data)
        self.assertIn("0 of 2 done", self.get("/tasks").text)

    def test_old_day_and_unknown_task_do_not_modify_today(self):
        self.login()
        token = self.csrf("/tasks")
        self.assertEqual(self.post("/tasks/unknown/toggle", dict(csrf_token=token)).status_code, 404)
        self.post("/tasks/plants/toggle", dict(csrf_token=token, day="2000-01-01"))
        self.assertIn("0 of 2 done", self.get("/tasks").text)

    def test_logout_clears_access(self):
        self.login()
        self.post("/logout", dict(csrf_token=self.csrf("/tasks")))
        self.assertEqual(self.get("/").status_code, 302)

    def test_brute_force_throttling(self):
        for _ in range(5):
            self.assertEqual(self.login("wrong-password").status_code, 401)
        self.assertEqual(self.login("wrong-password").status_code, 429)

    def test_security_headers_cookie_and_host_validation(self):
        response = self.get("/login")
        cookie = response.headers["Set-Cookie"]
        for flag in ("Secure", "HttpOnly", "SameSite=Lax", "__Host-family-session"):
            self.assertIn(flag, cookie)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertIn("frame-ancestors 'none'", response.headers["Content-Security-Policy"])
        self.assertEqual(self.client.get("/login", base_url="https://evil.example").status_code, 400)

    def test_health_checks_do_not_expose_family_content(self):
        for path in ("/healthz", "/livez"):
            self.assertEqual(self.get(path).status_code, 200)
            self.assertNotIn("tasks", self.get(path).text)

    def test_application_fails_closed_without_credentials(self):
        with self.assertRaises(RuntimeError):
            create_app(dict(self.config, SECRET_KEY="", USERS_JSON="{}"))

    def test_exactly_two_users_with_independent_passwords(self):
        self.assertEqual(self.login(username='family').status_code, 401)
        self.assertEqual(self.login(username='selisko').status_code, 401)
        self.assertEqual(self.login(username='selisko', password=self.second_password).status_code, 302)
        with self.assertRaises(RuntimeError):
            create_app(dict(self.config, USERS_JSON=json.dumps({'mmtktl': self.password_hash})))

    def test_sqlite_task_import_is_idempotent(self):
        backup = Path(self.directory.name) / 'legacy.sqlite'
        today = datetime.now(ZoneInfo('Europe/Berlin')).date().isoformat()
        with sqlite3.connect(backup) as old:
            old.execute('CREATE TABLE completion (day TEXT, task TEXT)')
            old.execute('INSERT INTO completion VALUES (?, ?)', (today, 'plants'))
        runner = self.app.test_cli_runner()
        for _ in range(2):
            result = runner.invoke(args=['import-tasks', str(backup)])
            self.assertEqual(result.exit_code, 0, result.output)
        self.login()
        self.assertIn('1 of 2 done', self.get('/tasks').text)

    def test_credentials_preserved_and_rotation_is_explicit(self):
        payload = dict(username="family", password=self.password)
        first = credentials.prepare(payload)
        self.assertNotIn(self.password, str(first))
        existing = {key: base64.b64encode(value.encode()).decode() for key, value in first.items()}
        self.assertEqual(credentials.prepare(dict(payload, existing=existing)), first)
        with self.assertRaises(ValueError):
            credentials.prepare(dict(payload, existing=existing, password="another-strong-test-password"))
        rotated = credentials.prepare(dict(payload, existing=existing, password="another-strong-test-password", rotate=True))
        self.assertNotEqual(rotated["FAMILY_SESSION_KEY"], first["FAMILY_SESSION_KEY"])

    def test_weak_password_is_rejected(self):
        with self.assertRaises(ValueError):
            credentials.prepare(dict(username="family", password="password"))


if __name__ == "__main__":
    unittest.main()
