#!/usr/bin/env python3
"""Tune pyLoad's generated config after its first start.

Run on president with the container stopped:
    cd president && . ./.env
    docker compose stop pyload-ng
    python3 pyload/configure.py "$APP_ROOT/pyload/config/settings/pyload.cfg"
    docker compose start pyload-ng

- webui.autologin=True: pyLoad is single-user and sits behind authentik
  forward auth, so the browser goes straight to the dashboard with no second
  password prompt (the password set by set-password.py remains a fallback).
- debug_mode=False / debug_level=info: the LinuxServer default enables trace
  logging, which would put URLs and tokens in the logs.
"""

import re
import sys

if len(sys.argv) != 2:
    raise SystemExit(f"usage: {sys.argv[0]} PATH_TO_pyload.cfg")

path = sys.argv[1]
with open(path, encoding="utf-8") as fh:
    lines = fh.readlines()

changes = {
    "bool autologin": (re.compile(r"=\s*False\s*$"), "= True"),
    "bool debug_mode": (re.compile(r"=\s*True\s*$"), "= False"),
    "debug_level": (re.compile(r"=\s*trace\s*$"), "= info"),
}

changed = []
for i, line in enumerate(lines):
    for key, (pattern, replacement) in changes.items():
        if key in line and pattern.search(line):
            lines[i] = pattern.sub(replacement, line)
            changed.append(key)
            break

with open(path, "w", encoding="utf-8") as fh:
    fh.writelines(lines)

print("pyLoad config updated: " + (", ".join(changed) if changed else "already set"))
