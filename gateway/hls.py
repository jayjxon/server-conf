#!/usr/bin/env python3
"""Shared HLS plumbing for the gateway's sources.

A source adapter that hands a player a playlist does the same work whether the
media comes from CNO or from KotoPlay: mint a tamper-proof token carrying an
upstream URL (plus the Referer its CDN insists on), rewrite every URI in the
playlist to point at that token instead of at the upstream, and leave the rest
of the playlist's structure alone. This module is that common part, so a new
source only has to say how it fetches and what its tokens have to carry.

Only the Python standard library is used.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
from pathlib import Path
from urllib.parse import urljoin, urlsplit

URI_ATTR_RE = re.compile(r"""URI=(?:"([^"]+)"|'([^']+)')""")
# the type attribute is quoted in the spec but LE-Embed writes it bare
# (`TYPE=SUBTITLES`), and a rendition named `.m3u8` while it serves WEBVTT is
# the extension mismatch that failed ffmpeg's probe of the whole master
SUBTITLES_ATTR_RE = re.compile(r"""TYPE=["']?SUBTITLES["']?""")
SUBTITLES_GROUP_RE = re.compile(r',?SUBTITLES="[^"]*"')
MEDIA_AUDIO_RE = re.compile(r"""TYPE=["']?AUDIO["']?""")


class Signer:
    """Tamper-proof tokens carrying an upstream URL and its Referer."""

    def __init__(self, secret_path: Path):
        self.path = Path(secret_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            secret = self.path.read_bytes()
        except OSError:
            secret = b""
        if not secret:
            secret = secrets.token_bytes(32)
            temp = self.path.with_name(self.path.name + ".tmp")
            temp.write_bytes(secret)
            os.replace(temp, self.path)
            try:
                os.chmod(self.path, 0o600)
            except OSError:
                pass
        self.secret = secret

    def dumps(self, payload: dict) -> str:
        raw = json.dumps(payload, separators=(",", ":"), sort_keys=True)
        body = base64.urlsafe_b64encode(raw.encode("utf-8")).decode().rstrip("=")
        signature = hmac.new(
            self.secret, body.encode("ascii"), hashlib.sha256
        ).digest()
        return body + "." + base64.urlsafe_b64encode(signature).decode().rstrip("=")

    def loads(self, token: str) -> dict:
        try:
            body, encoded = token.split(".", 1)
            expected = hmac.new(
                self.secret, body.encode("ascii"), hashlib.sha256
            ).digest()
            actual = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
            if not hmac.compare_digest(expected, actual):
                raise ValueError("bad signature")
            raw = base64.urlsafe_b64decode(body + "=" * (-len(body) % 4))
            payload = json.loads(raw.decode("utf-8"))
        except (ValueError, TypeError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("invalid proxy token") from exc
        if not isinstance(payload, dict) or not isinstance(payload.get("u"), str):
            raise ValueError("invalid proxy token")
        return payload


def referer_for(player_link: str, manifest: str) -> str:
    """The Referer a media host expects: the player page, when it is not the CDN.

    A source that serves its playlist from one host and its segments from
    another wants the player's own origin; when both are the same host the
    manifest URL is the honest answer, because a CDN that checks the referer
    rejects its own playlist URL only some of the time and the player page is
    what its own site sends.
    """
    try:
        player = urlsplit(player_link)
        upstream = urlsplit(manifest)
        if player.scheme and player.netloc and player.netloc != upstream.netloc:
            return f"{player.scheme}://{player.netloc}/"
    except ValueError:
        pass
    return player_link or manifest


_RESOLUTION_RE = re.compile(r"\bRESOLUTION=(\d+)x(\d+)\b", re.I)


def pin_variant(text: str, height: int) -> str:
    """Keep only the rung closest to `height` (the highest one under it)."""
    if "#EXT-X-STREAM-INF" not in text:
        return text
    lines = text.splitlines()
    blocks = []
    index = 0
    while index < len(lines):
        if not lines[index].startswith("#EXT-X-STREAM-INF:"):
            index += 1
            continue
        end = index
        scan = index + 1
        while scan < len(lines):
            stripped = lines[scan].strip()
            if stripped and not stripped.startswith("#"):
                end = scan
                break
            if lines[scan].startswith("#EXT-X-STREAM-INF:"):
                break
            scan += 1
        resolution = _RESOLUTION_RE.search(lines[index])
        rung = int(resolution.group(2)) if resolution else 0
        blocks.append((rung, index, end))
        index = end + 1
    if not blocks:
        return text

    def distance(entry):
        rung = entry[0] or 10 ** 6
        return (rung > height, abs(rung - height))

    keep = min(blocks, key=distance)
    dropped = set()
    for _rung, start, end in blocks:
        if start != keep[1]:
            dropped.update(range(start, end + 1))
    return "\n".join(
        line for position, line in enumerate(lines) if position not in dropped
    )


def cap_master(lines: list, max_height: int) -> list:
    """Drop renditions above `max_height`, keeping the smallest if none fit.

    The ladder is passed to the player whole (bar the cap) so it can switch
    quality on its own; a single surviving rendition means no switching.
    """
    if not max_height:
        return lines
    entries = []
    index = 0
    while index < len(lines):
        if not lines[index].startswith("#EXT-X-STREAM-INF:"):
            index += 1
            continue
        start = index
        resolution = _RESOLUTION_RE.search(lines[start])
        height = int(resolution.group(2)) if resolution else 0
        end = start
        scan = start + 1
        while scan < len(lines):
            stripped = lines[scan].strip()
            if stripped and not stripped.startswith("#"):
                end = scan
                break
            if lines[scan].startswith("#EXT-X-STREAM-INF:"):
                break
            scan += 1
        entries.append((start, end, height))
        index = end + 1
    if not entries:
        return lines
    keep = [entry for entry in entries if not entry[2] or entry[2] <= max_height]
    if not keep:
        keep = [min(entries, key=lambda entry: entry[2] or 10 ** 6)]
    keep_starts = {entry[0] for entry in keep}
    drop = set()
    for start, end, _height in entries:
        if start not in keep_starts:
            drop.update(range(start, end + 1))
    return [line for index, line in enumerate(lines) if index not in drop]


def line_suffix(line: str) -> str:
    """The extension a proxied URI carries.

    ffmpeg refuses a segment URL without a recognised media extension, so a
    token URL says what it actually serves: a playlist, an init section, a
    key, or a subtitle track.
    """
    if line.startswith("#EXT-X-KEY"):
        return ""
    if line.startswith("#EXT-X-MAP"):
        return ".mp4"
    if line.startswith("#EXT-X-MEDIA"):
        return ".vtt" if SUBTITLES_ATTR_RE.search(line) else ".m3u8"
    return ".m3u8"


def rewrite_manifest(
    text: str,
    base_url: str,
    *,
    public_url: str,
    signer: Signer,
    token_for=None,
    cap=None,
    audio: str = "all",
    segment_suffix=None,
    on_segment=None,
    normalize=None,
) -> str:
    """Point every URI in a playlist at `/p/<token>` on `public_url`.

    `token_for(absolute_url, suffix)` builds the signed token; by default it
    signs the URL alone, which is what a source with one CDN and one referer
    needs. `audio` decides which `#EXT-X-MEDIA` audio renditions survive:
    `default` keeps only the provider's `DEFAULT=YES` track (a six-language
    master otherwise makes every probe fetch six ~1.4 MB playlists), `all`
    keeps them all. Caption renditions are always dropped: they are not media.
    `cap(lines)` may drop lines before rewriting (a rendition ceiling),
    `segment_suffix(text)` decides what a media segment's proxied URL ends in,
    and `on_segment(url)` is called for every segment so a caller can prefetch
    it. Values are resolved against `base_url`, so a relative playlist works
    wherever the player fetched it from.
    """
    public = public_url.rstrip("/")
    master = "#EXT-X-STREAM-INF" in text
    source_lines = cap(text.splitlines()) if cap else text.splitlines()
    keep_audio = None
    if audio != "all":
        tracks = [
            line
            for line in source_lines
            if line.startswith("#EXT-X-MEDIA") and MEDIA_AUDIO_RE.search(line)
        ]
        if tracks:
            marked = [line for line in tracks if "DEFAULT=YES" in line]
            # a master that marks no default still needs one track to play
            keep_audio = set(marked or tracks[:1])
    if segment_suffix is None:
        suffix = ".m4s" if "#EXT-X-MAP" in text else ".ts"
        segment_suffix = lambda _text: suffix  # noqa: E731 - one constant

    def absolute_url(value: str) -> str:
        url = urljoin(base_url, value)
        return normalize(url) if normalize is not None else url

    def proxy_url(value: str, suffix: str) -> str:
        absolute = absolute_url(value)
        if token_for is None:
            token = signer.dumps({"u": absolute})
        else:
            token = token_for(absolute, suffix)
        return f"{public}/p/{token}{suffix}"

    output = []
    for line in source_lines:
        if not line:
            output.append(line)
            continue
        if line.startswith("#"):
            if line.startswith("#EXT-X-MEDIA") and SUBTITLES_ATTR_RE.search(line):
                # A caption rendition is not media: its segments are WEBVTT, and
                # ffmpeg refuses a master where one is named like a segment
                # (`detected format webvtt ... mismatches allowed extensions`).
                # LE-Embed declares up to 13 of them, so every probe walked each
                # playlist for ~10 s and then failed the whole source. Captions
                # are served as their own tracks (the library's /api/subtitles),
                # so the group is dropped here rather than advertised.
                continue
            if (
                keep_audio is not None
                and line.startswith("#EXT-X-MEDIA")
                and MEDIA_AUDIO_RE.search(line)
                and line not in keep_audio
            ):
                # every audio rendition costs a client a playlist fetch, and
                # LE-Embed's are ~1.4 MB each
                continue
            if line.startswith("#EXT-X-STREAM-INF"):
                # the rendition group is gone, so its reference must go too
                line = SUBTITLES_GROUP_RE.sub("", line).replace(":,", ":")
            output.append(
                URI_ATTR_RE.sub(
                    lambda match: 'URI="'
                    + proxy_url(
                        match.group(1) or match.group(2),
                        line_suffix(line),
                    )
                    + '"',
                    line,
                )
            )
            continue
        value = line.strip()
        if master:
            # a variant URI: /p/ answers with that rendition's own playlist so
            # the player can switch between them
            output.append(proxy_url(value, ".m3u8"))
        else:
            if on_segment is not None:
                on_segment(absolute_url(value))
            output.append(proxy_url(value, segment_suffix(text)))
    return "\n".join(output) + "\n"
