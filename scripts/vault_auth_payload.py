"""Prompt locally and emit Vault KV JSON to stdout; pipe directly to vault kv put.

Never redirect the output to a tracked file. Passwords are never printed.
Re-running rotates both users' hashes and the session signing key.
"""
import getpass
import json
import secrets
import sys
from werkzeug.security import generate_password_hash


def main():
    users = {}
    for user in ("mmtktl", "selisko"):
        password = getpass.getpass(f"New password for {user}: ")
        if not 16 <= len(password) <= 128:
            raise ValueError("Passwords must contain 16–128 characters.")
        if password != getpass.getpass("Confirm password: "):
            raise ValueError("Passwords did not match.")
        users[user] = generate_password_hash(password, method="scrypt:32768:8:1")
    json.dump(dict(FAMILY_USERS_JSON=json.dumps(users), FAMILY_SESSION_KEY=secrets.token_urlsafe(48)), sys.stdout)


if __name__ == '__main__':
    try:
        main()
    except ValueError as error:
        sys.exit(str(error))
