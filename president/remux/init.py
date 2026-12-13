#!/usr/bin/env python3
"""One-shot configuration for Remux.

The dashboard is the normal way to do this, but nothing here is clickable from
a compose file. This script speaks the same API the dashboard does:

  * complete the startup wizard and create the admin account;
  * enable the built-in TMDB addon's catalogues, which is where the library
    comes from;
  * register PenguPlay (when PENGUPLAY_URL is set) as the preferred stream
    source, and the gateway behind it as the fallback;
  * restrict subtitles to the languages in REMUX_SUBTITLE_LANGS;
  * register captiond's M3U playlist as the Live TV source (it wraps
    Dispatcharr's streams with caption renditions, guide still from Dispatcharr);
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
    or "http://catalog:8791/manifest.json"
)
CATALOG_MAX_MOVIES = int(os.environ.get("CATALOG_MAX_MOVIES") or 5000)
CATALOG_MAX_SERIES = int(os.environ.get("CATALOG_MAX_SERIES") or 2000)
# Addons are tried in ascending priority, and the first source in the list is
# the one PlaybackInfo probes. PenguPlay used to lead; its streams are now
# pengu.uk `/play/<token>` relays that answer 428 without a referring page and
# 429 when a probe asks for a playlist and its segments in a burst, so the
# probe failed and the client hit its 10 s limit. The gateway answers first
# and PenguPlay's sources stay in the list, after it, for a manual pick.
PENGUPLAY_PRIORITY = int(os.environ.get("PENGUPLAY_PRIORITY") or 30)
GATEWAY_PRIORITY = int(os.environ.get("REMUX_GATEWAY_PRIORITY") or 20)
PENGUPLAY_URL = (os.environ.get("PENGUPLAY_URL") or "").strip()
PENGUPLAY_NAME = os.environ.get("PENGUPLAY_NAME") or "PenguPlay"
# remux's client is refused by Cloudflare, so it talks to the addon container
# and the addon talks to pengu.uk with a normal User-Agent
PENGUPLAY_MANIFEST = (
    os.environ.get("PENGUPLAY_MANIFEST_URL")
    or "http://catalog:8791/penguplay/manifest.json"
)
SUBTITLE_LANGS = [
    lang.strip()
    for lang in (os.environ.get("REMUX_SUBTITLE_LANGS") or "en,es").split(",")
    if lang.strip()
]
# the default is 5s, which cuts our own metadata replies mid-body while the
# catalogue imports and every meta request costs a Seerr round trip
ADDON_TIMEOUT_SECS = int(os.environ.get("REMUX_ADDON_TIMEOUT_SECS") or 30)
# 24/7 IPTV channels answer slowly before ffprobe can read stream info (the
# provider takes ~8s to connect and the analysis another ~12s, typically
# E-AC3 plus a private-data track). At the 20s default the first play after
# idle dies with "stream probe failed - no usable streams"; 60s covers it
PROBE_TIMEOUT_SECS = int(os.environ.get("REMUX_PROBE_TIMEOUT_SECS") or 60)
# A stream list only describes a title, and asking again on every view spends a
# PenguPlay request that answers 428/429 in a burst (which reads as "no
# streams"). The server clamps this to 10..3600 s; upstream made it a setting
# (#826), so the 300 s the fork used to compile in is now set here instead.
STREAM_TTL_SECS = int(os.environ.get("REMUX_STREAM_TTL_SECS") or 300)
# PlaybackInfo probes only the first source before it answers (playback/probe.rs:
# `probe_candidates`), and a client gives up after 10 s. Every ranking mode reads
# the probe cache before quality, so the source probed last keeps winning;
# `Disabled` leaves the order the addon sent, which is 1080p-first, so the one
# probe that runs is a cheap one
SORT_MEDIA_SOURCES = os.environ.get("REMUX_SORT_MEDIA_SOURCES") or "Disabled"
# Remux keeps one addon subtitle per language by default (`deduplicate_subtitle_tracks`),
# so a player's menu shows a single English line and the list order decides which
# source's file it gets. Off, and with a cap above one, every source's own track is
# listed and named (CNO's cut for the encode that plays, the mirrors', the searched
# ones), which is the only way to pick a file timed to the stream being watched.
# Embedding a track is not capped by this: a source carries one per language.
DEDUPLICATE_SUBTITLES = False
MAX_EXTERNAL_SUBTITLES = int(os.environ.get("REMUX_MAX_EXTERNAL_SUBTITLES") or 4)
# the built-in TMDB addon ships fixed discover lists; a large max_items walks
# the popularity pages instead of stopping at its 100-item default
TMDB_CATALOG_ITEMS = {
    "popular_movies": CATALOG_MAX_MOVIES,
    "popular_tv": CATALOG_MAX_SERIES,
    "top_rated_movies": min(1000, CATALOG_MAX_MOVIES),
    "top_rated_tv": min(500, CATALOG_MAX_SERIES),
    "trending_movies_week": 200,
    "trending_tv_week": 200,
}
XC_URL = (os.environ.get("DISPATCHARR_XC_URL") or "http://dispatcharr:9191").rstrip("/")
XC_USER = os.environ.get("REMUX_XC_USER") or "remux"
XC_PASSWORD = os.environ.get("REMUX_XC_PASSWORD") or ""
# captiond proxies the same Dispatcharr streams and adds WebVTT caption
# renditions; it is the Live TV source now (the Xtream credentials stay for
# the XMLTV guide)
CAPTIOND_URL = (os.environ.get("CAPTIOND_URL") or "http://captiond:9192").rstrip("/")
CAPTIOND_TOKEN = os.environ.get("CAPTIOND_TOKEN") or ""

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


def create_addon(
    token: str,
    kind: str,
    name: str,
    config: dict,
    resources=(),
    priority: int = 0,
):
    status, payload = request(
        "POST",
        "/addons",
        {
            "preset": {"kind": kind, "config": config},
            "name": name,
            "resources": list(resources),
            "types": [],
            "priority": priority,
            "isDefault": True,
        },
        token=token,
    )
    if status not in (200, 201):
        raise SystemExit(f"could not create {name}: {status} {payload}")
    log(f"created addon {name} ({kind}) at priority {priority}")
    return payload


def update_addon(token: str, addon_id: str, **fields):
    return request("POST", f"/addons/{addon_id}", fields, token=token)


def disable_catalogs(token: str, addon_id: str) -> None:
    """Turn every catalogue on the addon off, leaving its other resources."""
    catalogs = load_catalogs(token, addon_id)
    payload = [
        {"catalogId": field(catalog, "catalogId", "catalog_id"), "enabled": False}
        for catalog in catalogs
    ]
    if not payload:
        return
    status, body = request(
        "POST", f"/addons/{addon_id}/catalogs", payload, token=token
    )
    log(f"catalogues disabled on the addon: {status} {body or ''}")


def configure_gateway(token: str) -> bool:
    """Register the gateway as the fallback stream source and subtitle proxy.

    TMDB has the catalogue and the metadata, PenguPlay has preferred streams,
    so ours carries `stream` and `subtitles` only. Any catalogue it imported
    before is switched off so it cannot import a second time.
    """
    wanted = ["stream", "subtitles"]
    addon = by_name(addons(token), "Gateway")
    if addon is None:
        addon = create_addon(
            token,
            "stremio",
            "Gateway",
            {"manifest_url": CATALOG_MANIFEST},
            resources=wanted,
            priority=GATEWAY_PRIORITY,
        )
        disable_catalogs(token, field(addon, "id", "Id"))
        return True
    addon_id = field(addon, "id", "Id")
    current = [str(resource).lower() for resource in field(addon, "resources") or []]
    priority = int(field(addon, "priority") or 0)
    if current != wanted or priority != GATEWAY_PRIORITY:
        status, body = update_addon(
            token, addon_id, resources=wanted, priority=GATEWAY_PRIORITY
        )
        log(f"Gateway is the fallback at {GATEWAY_PRIORITY}: {status} {body or ''}")
    disable_catalogs(token, addon_id)
    return False


def configure_penguplay(token: str) -> bool:
    """Register the personal PenguPlay addon URL as the preferred stream source."""
    if not PENGUPLAY_URL:
        log("PENGUPLAY_URL is empty: PenguPlay not registered")
        return False
    wanted = ["stream"]
    addon = by_name(addons(token), PENGUPLAY_NAME)
    if addon is None:
        addon = create_addon(
            token,
            "stremio",
            PENGUPLAY_NAME,
            {"manifest_url": PENGUPLAY_MANIFEST},
            resources=wanted,
            priority=PENGUPLAY_PRIORITY,
        )
        # the stream URLs point at the in-stack proxy, so remux must relay them
        # itself: redirecting a client to catalog would not resolve
        update_addon(token, field(addon, "id", "Id"), httpRedirectStream=False)
        return True
    addon_id = field(addon, "id", "Id")
    current = [str(resource).lower() for resource in field(addon, "resources") or []]
    priority = int(field(addon, "priority") or 0)
    registered = str(field(field(addon, "config") or {}, "manifest_url") or "")
    redirect = bool(field(addon, "httpRedirectStream"))
    if (
        current != wanted
        or priority != PENGUPLAY_PRIORITY
        or registered != PENGUPLAY_MANIFEST
        or redirect
    ):
        status, body = update_addon(
            token,
            addon_id,
            config={"manifest_url": PENGUPLAY_MANIFEST},
            resources=wanted,
            priority=PENGUPLAY_PRIORITY,
            httpRedirectStream=False,
        )
        log(f"{PENGUPLAY_NAME} is preferred at {PENGUPLAY_PRIORITY}: {status} {body or ''}")
    return False


def configure_tmdb(token: str) -> bool:
    """Enable the built-in TMDB catalogues and their import limits."""
    addon = by_name(addons(token), "TMDB")
    if addon is None:
        log("TMDB addon not found: leaving catalogues alone")
        return False
    addon_id = field(addon, "id", "Id")
    before = {
        str(field(catalog, "catalogId", "catalog_id")): (
            bool(field(catalog, "enabled")),
            field(catalog, "maxItems", "max_items"),
        )
        for catalog in load_catalogs(token, addon_id)
    }
    enabled = enable_catalogs(token, addon_id, TMDB_CATALOG_ITEMS)
    after = {
        str(field(catalog, "catalogId", "catalog_id")): (
            bool(field(catalog, "enabled")),
            field(catalog, "maxItems", "max_items"),
        )
        for catalog in load_catalogs(token, addon_id)
    }
    log(f"TMDB catalogues enabled: {enabled}")
    return before != after


def configure_server(token: str) -> None:
    """Set the server settings this stack needs.

    `subtitle_languages` is an allow-list: a track whose language is not in it
    is dropped, from every addon, before the client sees it. The dashboard
    writes the same field.     `addon_fetch_timeout_secs` defaults to 5 s, which is
    short enough that our own metadata replies were truncated mid-body during
    an import; 30 s covers a metadata addon round trip per item.
    """
    status, config = request("GET", "/system/configuration", token=token)
    if status != 200 or not isinstance(config, dict):
        log(f"cannot read system configuration: {status} {config}")
        return
    changed = False
    current = [
        str(lang).strip().lower()
        for lang in field(config, "subtitleLanguages", "SubtitleLanguages") or []
    ]
    if current != [lang.lower() for lang in SUBTITLE_LANGS]:
        config["SubtitleLanguages"] = SUBTITLE_LANGS
        changed = True
    timeout = int(field(config, "addonFetchTimeoutSecs", "AddonFetchTimeoutSecs") or 0)
    if timeout < ADDON_TIMEOUT_SECS:
        config["AddonFetchTimeoutSecs"] = ADDON_TIMEOUT_SECS
        changed = True
    probe_timeout = int(field(config, "probeTimeoutSecs", "ProbeTimeoutSecs") or 0)
    if probe_timeout < PROBE_TIMEOUT_SECS:
        config["ProbeTimeoutSecs"] = PROBE_TIMEOUT_SECS
        changed = True
    sort_mode = str(field(config, "sortMediaSources", "SortMediaSources") or "")
    if sort_mode != SORT_MEDIA_SOURCES:
        config["SortMediaSources"] = SORT_MEDIA_SOURCES
        changed = True
    stream_ttl = int(field(config, "streamTtlSecs", "StreamTtlSecs") or 0)
    if stream_ttl != STREAM_TTL_SECS:
        config["StreamTtlSecs"] = STREAM_TTL_SECS
        changed = True
    dedupe = field(
        config, "deduplicateSubtitleTracks", "DeduplicateSubtitleTracks"
    )
    if dedupe is not DEDUPLICATE_SUBTITLES:
        config["DeduplicateSubtitleTracks"] = DEDUPLICATE_SUBTITLES
        changed = True
    per_language = int(
        field(
            config,
            "maxExternalSubtitlesPerLanguage",
            "MaxExternalSubtitlesPerLanguage",
        )
        or 0
    )
    if per_language != MAX_EXTERNAL_SUBTITLES:
        config["MaxExternalSubtitlesPerLanguage"] = MAX_EXTERNAL_SUBTITLES
        changed = True
    if not changed:
        log(
            f"server settings already {SUBTITLE_LANGS}, {timeout}s addon timeout, "
            f"{probe_timeout}s probe timeout, {stream_ttl}s stream TTL, "
            f"{sort_mode} source order, dedupe {dedupe}, {per_language} external "
            "subtitles per language"
        )
        return
    status, body = request("POST", "/system/configuration", config, token=token)
    if status not in (200, 204):
        log(f"could not update server settings: {status} {body}")
        return
    log(
        f"server settings -> subtitles {SUBTITLE_LANGS}, addon timeout "
        f"{ADDON_TIMEOUT_SECS}s, probe timeout {PROBE_TIMEOUT_SECS}s, "
        f"stream TTL {STREAM_TTL_SECS}s, source order {SORT_MEDIA_SOURCES}, "
        f"subtitle dedupe {DEDUPLICATE_SUBTITLES}, {MAX_EXTERNAL_SUBTITLES} "
        "external subtitles per language"
    )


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
        # an explicit limit enables a catalogue and caps its import; without one
        # the catalogue stays off, which is what the gateway wants now that TMDB
        # is the source
        enabled = local in limits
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
    created = configure_gateway(token) or created
    created = configure_penguplay(token) or created
    created = configure_tmdb(token) or created
    configure_server(token)

    items = addons(token)
    # Live TV now comes from captiond, not from Dispatcharr's Xtream endpoint:
    # it serves the same channels as HLS with WebVTT caption renditions. Drop
    # the old addon first so the channel list is not imported twice.
    old = by_name(items, "Dispatcharr Live TV")
    if old is not None:
        addon_id = field(old, "Id", "id")
        status, body = request("DELETE", f"/addons/{addon_id}", token=token)
        log(f"removed the old Dispatcharr Live TV source: {status}")

    if by_name(addons(token), "Captiond Live TV") is None:
        playlist = f"{CAPTIOND_URL}/playlist.m3u"
        if CAPTIOND_TOKEN:
            playlist += "?" + urllib.parse.urlencode({"token": CAPTIOND_TOKEN})
        source = {"url": playlist, "enable_new_channels": True}
        if XC_PASSWORD:
            # the guide still comes from Dispatcharr's XMLTV; only the stream
            # URLs move to captiond
            query = urllib.parse.urlencode(
                {"username": XC_USER, "password": XC_PASSWORD}
            )
            source["epg_url"] = f"{XC_URL}/xmltv.php?{query}"
        create_addon(token, "iptv-m3u", "Captiond Live TV", source)
        created = True
    else:
        log("Live TV addon already registered")

    if created:
        run_tasks(token)
    log("done")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
