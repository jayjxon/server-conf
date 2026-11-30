#!/usr/bin/env python3
"""One-shot configuration for Remux.

The dashboard is the normal way to do this, but nothing here is clickable from
a compose file. This script speaks the same API the dashboard does:

  * complete the startup wizard and create the admin account;
  * register the PressPlayZ catalogue addon and enable its two catalogues;
  * register Dispatcharr's Xtream endpoint as the Live TV source;
  * run the library and IPTV refresh tasks.

Every step is idempotent: an addon is matched by name, the wizard refuses to
run twice, and the tasks only run on the pass that created something. Failures
are logged and the script exits non-zero so `docker compose ps` shows it.
"""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

BASE = (os.environ.get("REMUX_URL") or "http://remux:3000").rstrip("/")
ADMIN_USER = os.environ.get("REMUX_ADMIN_USER") or "admin"
ADMIN_PASSWORD = os.environ.get("REMUX_ADMIN_PASSWORD") or ""
SERVER_NAME = os.environ.get("REMUX_SERVER_NAME") or "Remux"
CATALOG_MANIFEST = (
    os.environ.get("CATALOG_MANIFEST_URL")
    or "http://pressplayz-catalog:8791/manifest.json"
)
CATALOG_MAX_MOVIES = int(os.environ.get("CATALOG_MAX_MOVIES") or 5000)
CATALOG_MAX_SERIES = int(os.environ.get("CATALOG_MAX_SERIES") or 2000)
XC_URL = (os.environ.get("DISPATCHARR_XC_URL") or "http://dispatcharr:9191").rstrip("/")
XC_USER = os.environ.get("REMUX_XC_USER") or "remux"
XC_PASSWORD = os.environ.get("REMUX_XC_PASSWORD") or ""

AUTH_CLIENT = (
    'MediaBrowser Client="remux-init", Device="remux-init", '
    'DeviceId="remux-init", Version="1.0"'
)


def log(message: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {message}", flush=True)


def request(method: str, path: str, body=None, token: str = "", timeout: float = 40):
    """Return (status, payload). Never raises for an HTTP error status."""
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    if token:
        headers["Authorization"] = f'MediaBrowser Token="{token}"'
    req = urllib.request.Request(BASE + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            raw = response.read()
            return response.status, json.loads(raw) if raw else None
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        try:
            payload = json.loads(raw) if raw else None
        except ValueError:
            payload = raw.decode("utf-8", "replace")
        return exc.code, payload
    except (urllib.error.URLError, OSError) as exc:
        return 0, str(exc)


def field(payload, *names):
    """Read a field whatever the API's casing is."""
    if not isinstance(payload, dict):
        return None
    lowered = {str(key).lower(): value for key, value in payload.items()}
    for name in names:
        value = lowered.get(name.lower())
        if value is not None:
            return value
    return None


def wait_for_server() -> bool:
    for attempt in range(60):
        status, payload = request("GET", "/startup/configuration", timeout=10)
        if status in (200, 403):
            return True
        if attempt % 5 == 0:
            log(f"waiting for remux ({status or 'unreachable'})")
        time.sleep(2)
    return False


def complete_wizard() -> None:
    status, _ = request("GET", "/startup/configuration", timeout=10)
    if status != 200:
        log("startup wizard already completed")
        return
    # PascalCase: these DTOs use `rename_all = "PascalCase"`, and an ignored
    # field is accepted silently, which would complete the wizard with no user
    request(
        "POST",
        "/startup/configuration",
        {
            "ServerName": SERVER_NAME,
            "PreferredMetadataLanguage": "en",
            "MetadataCountryCode": "US",
        },
    )
    status, payload = request(
        "POST",
        "/startup/user",
        {
            "Name": ADMIN_USER,
            "Password": ADMIN_PASSWORD,
            "PasswordConfirm": ADMIN_PASSWORD,
        },
    )
    if status not in (200, 204):
        raise SystemExit(f"could not create the admin account: {status} {payload}")
    request("POST", "/startup/complete")
    log(f"wizard completed, admin is {ADMIN_USER}")


def login() -> str:
    for attempt in range(30):
        status, payload = request(
            "POST",
            "/users/authenticatebyname",
            {"Username": ADMIN_USER, "Pw": ADMIN_PASSWORD},
            token="",
        )
        token = field(payload, "AccessToken", "accessToken")
        if status == 200 and token:
            log("authenticated")
            return token
        if status and status not in (401, 403, 404):
            raise SystemExit(f"authentication failed: {status} {payload}")
        time.sleep(2)
    raise SystemExit("authentication never succeeded")


def addons(token: str) -> list:
    status, payload = request("GET", "/addons", token=token)
    if status != 200:
        # older builds expose the dashboard API under /api
        status, payload = request("GET", "/api/addons", token=token)
    if status != 200:
        raise SystemExit(f"cannot list addons: {status} {payload}")
    if isinstance(payload, list):
        return payload
    items = field(payload, "Items", "items")
    return items if isinstance(items, list) else []


def by_name(items: list, name: str):
    for item in items:
        if str(field(item, "name") or "").lower() == name.lower():
            return item
    return None


def disable_other_catalogs(token: str, keep: set) -> None:
    """Stop sources other than the Seerr catalogue from importing.

    Remux ships its TMDB addon with catalogues enabled. It stays enabled for
    metadata, but its own popular/trending imports would duplicate the Seerr
    catalogue and answer 429 from TMDB at the same time.
    """
    for item in addons(token):
        name = str(field(item, "name") or "")
        if not name or name in keep:
            continue
        addon_id = field(item, "Id", "id")
        if not addon_id:
            continue
        status, catalogs = request("GET", f"/addons/{addon_id}/catalogs", token=token)
        if status != 200 or not isinstance(catalogs, list) or not catalogs:
            continue
        payload = [
            {
                "catalogId": field(catalog, "catalogId", "catalog_id"),
                "enabled": False,
            }
            for catalog in catalogs
        ]
        status, body = request(
            "POST", f"/addons/{addon_id}/catalogs", payload, token=token
        )
        log(f"disabled {len(payload)} catalog(s) on {name}: {status}")


def create_addon(token: str, kind: str, name: str, config: dict):
    status, payload = request(
        "POST",
        "/addons",
        {
            "preset": {"kind": kind, "config": config},
            "name": name,
            "resources": [],
            "types": [],
            "priority": 0,
            "isDefault": True,
        },
        token=token,
    )
    if status not in (200, 201):
        raise SystemExit(f"could not create {name}: {status} {payload}")
    log(f"created addon {name} ({kind})")
    return payload


def load_catalogs(token: str, addon_id: str) -> list:
    status, payload = request("GET", f"/addons/{addon_id}/catalogs", token=token)
    if status != 200:
        raise SystemExit(f"cannot list catalogs: {status} {payload}")
    return payload if isinstance(payload, list) else []


def enable_catalogs(token: str, addon_id: str, limits: dict) -> int:
    catalogs = load_catalogs(token, addon_id)
    if not catalogs:
        log("addon reports no catalogs")
        return 0
    payload = []
    for catalog in catalogs:
        catalog_id = str(field(catalog, "catalogId", "catalog_id") or "")
        local = catalog_id.rsplit(":", 1)[-1]
        enabled = local in limits or not limits
        payload.append(
            {
                "catalogId": catalog_id,
                "enabled": enabled,
                "maxItems": limits.get(local),
            }
        )
        log(f"catalog {local}: {'enabled' if enabled else 'disabled'}")
    status, body = request("POST", f"/addons/{addon_id}/catalogs", payload, token=token)
    if status not in (200, 204):
        raise SystemExit(f"cannot enable catalogs: {status} {body}")
    return sum(1 for entry in payload if entry["enabled"])


def run_tasks(token: str) -> None:
    status, payload = request("GET", "/scheduledtasks", token=token)
    if status != 200:
        log(f"cannot list tasks: {status} {payload}")
        return
    items = payload if isinstance(payload, list) else field(payload, "Items", "items") or []
    started = []
    for task in items:
        name = str(field(task, "Name", "name", "Key", "key") or "")
        task_id = field(task, "Id", "id")
        if not task_id:
            continue
        if "refresh" not in name.lower():
            continue
        status, body = request("POST", f"/scheduledtasks/running/{task_id}", token=token)
        log(f"task {name}: {status}")
        if status in (200, 204):
            started.append((task_id, name))
    for task_id, name in started:
        for _ in range(60):
            time.sleep(5)
            status, info = request("GET", f"/scheduledtasks/{task_id}", token=token)
            state = str(field(info, "State", "state") or "")
            if state.lower() not in ("running", "queued", ""):
                log(f"task {name} finished: {state or 'unknown'}")
                break
        else:
            log(f"task {name} still running after 5 minutes")


def main() -> int:
    if not ADMIN_PASSWORD:
        log("REMUX_ADMIN_PASSWORD is required")
        return 1
    if not wait_for_server():
        log("remux never answered")
        return 1
    complete_wizard()
    token = login()

    created = False
    items = addons(token)
    if by_name(items, "PressPlayZ") is None:
        addon = create_addon(
            token,
            "stremio",
            "PressPlayZ",
            {"manifest_url": CATALOG_MANIFEST},
        )
        addon_id = field(addon, "Id", "id")
        enabled = enable_catalogs(
            token,
            addon_id,
            {
                "pressplayz-movies": CATALOG_MAX_MOVIES,
                "pressplayz-series": CATALOG_MAX_SERIES,
            },
        )
        disable_other_catalogs(token, {"PressPlayZ"})
        created = created or enabled > 0
    else:
        log("PressPlayZ addon already registered")

    items = addons(token)
    if XC_PASSWORD and by_name(items, "Dispatcharr Live TV") is None:
        query = urllib.parse.urlencode({"username": XC_USER, "password": XC_PASSWORD})
        create_addon(
            token,
            "iptv-xtream",
            "Dispatcharr Live TV",
            {
                "server_url": XC_URL,
                "username": XC_USER,
                "password": XC_PASSWORD,
                "epg_url": f"{XC_URL}/xmltv.php?{query}",
                "sync_vod": False,
                "sync_series": False,
                "enable_new_channels": True,
            },
        )
        created = True
    elif not XC_PASSWORD:
        log("REMUX_XC_PASSWORD is empty: skipping Live TV")
    else:
        log("Live TV addon already registered")

    if created:
        run_tasks(token)
    log("done")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
