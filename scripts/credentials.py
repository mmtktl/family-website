"""Prepare credentials via private stdin/stdout; never accept passwords in argv."""

import base64
import json
import re
import secrets
import sys

from werkzeug.security import check_password_hash, generate_password_hash


def prepare(payload):
    username, password = payload["username"], payload["password"]
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", username):
        raise ValueError("Use a username of 1–64 letters, digits, dots, underscores or hyphens.")
    if not 16 <= len(password) <= 128:
        raise ValueError("Use a unique password between 16 and 128 characters.")
    existing = {
        key: base64.b64decode(value).decode()
        for key, value in payload.get("existing", {}).items()
    }
    if existing:
        keys = {"FAMILY_USERNAME", "FAMILY_PASSWORD_HASH", "FAMILY_SESSION_KEY"}
        if not keys.issubset(existing):
            raise ValueError("Existing family-auth is incomplete; recover it deliberately before continuing.")
        matches = existing["FAMILY_USERNAME"] == username and check_password_hash(existing["FAMILY_PASSWORD_HASH"], password)
        if matches:
            return {key: existing[key] for key in sorted(keys)}
        if not payload.get("rotate", False):
            raise ValueError("Credentials differ. Enter the existing password, or explicitly set family_rotate_credentials=true.")
    return {
        "FAMILY_USERNAME": username,
        "FAMILY_PASSWORD_HASH": generate_password_hash(password, method="scrypt:32768:8:1"),
        "FAMILY_SESSION_KEY": secrets.token_urlsafe(48),
    }


if __name__ == "__main__":
    try:
        print(json.dumps(prepare(json.load(sys.stdin)), sort_keys=True))
    except (ValueError, KeyError) as error:
        print(str(error), file=sys.stderr)
        sys.exit(1)
