#!/usr/bin/env python3
"""Set the pyLoad `pyload` account password from PYLOAD_ADMIN_PASSWORD.

The LinuxServer image creates the pyLoad user `pyload` with password `pyload`
on first start. Run this on president with the container stopped so sqlite has
no active writer:

    . ./.env && export PYLOAD_ADMIN_PASSWORD
    docker compose stop pyload-ng
    python3 pyload/set-password.py "$APP_ROOT/pyload/config/data/pyload.db"
    docker compose start pyload-ng

The hash format matches pyLoad 0.5.0b3.dev102's user_database.py:
PBKDF2-HMAC-SHA256, 100000 iterations, 16-byte hex salt + 32-byte key.
"""

import hashlib
import os
import sqlite3
import sys

PASSWORD = os.environ.get("PYLOAD_ADMIN_PASSWORD")
if not PASSWORD:
    raise SystemExit("PYLOAD_ADMIN_PASSWORD is not set; source president/.env and export it first")
if len(sys.argv) != 2:
    raise SystemExit(f"usage: {sys.argv[0]} PATH_TO_pyload.db")

db_path = sys.argv[1]
if not os.path.isfile(db_path):
    raise SystemExit(f"database not found: {db_path} (start pyload-ng once first)")

salt = os.urandom(16).hex()
derived = hashlib.pbkdf2_hmac(
    "sha256", PASSWORD.encode(), bytes.fromhex(salt), 100000, 32
).hex()
hashed = salt + derived

con = sqlite3.connect(db_path)
try:
    cur = con.execute(
        "UPDATE users SET password=? WHERE name='pyload'", (hashed,)
    )
    if cur.rowcount == 0:
        con.execute(
            "INSERT INTO users (name, email, password, role, permission, template) "
            "VALUES ('pyload', '', ?, 0, 0, 'default')",
            (hashed,),
        )
    con.commit()
finally:
    con.close()

print("pyLoad password updated")
