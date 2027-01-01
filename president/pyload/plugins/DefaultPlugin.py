import base64
import hashlib
import json
import os
import re
import urllib.parse

from .Http import Http


class DefaultPlugin(Http):
    """pyLoad's fallback HTTP downloader, overriding the stock DefaultPlugin.

    Stock Http uses the URL path basename as the filename before the response
    Content-Disposition header can rename it. Signed file URLs often put an
    800-character token in the path, which fails with IOError 36 (ENAMETOOLONG)
    before any bytes are downloaded. Detect token-like basenames, recover the
    real filename from a base64 JSON payload (`n`/`name`/`filename`) when
    present, otherwise use a short hash-based placeholder; Content-Disposition
    still renames the finished file when the server provides one.
    """

    __name__ = "DefaultPlugin"
    __type__ = "downloader"
    __version__ = "0.53"
    __status__ = "testing"

    __pattern__ = r"^unmatchable$"
    __config__ = [("enabled", "bool", "Activated", True)]

    __description__ = """Default downloader plugin when any other didnt fit"""
    __license__ = "GPLv3"
    __authors__ = [("Walter Purcaro", "vuolter@gmail.com")]

    MAX_LITERAL_NAME = 120

    def setup(self):
        self.chunk_limit = -1
        self.resume_download = True

        if not self.pyfile.url.startswith("http"):
            self.fail(self._("No plugin matched"))

    @staticmethod
    def _token_name(url):
        path = urllib.parse.urlparse(url).path
        for segment in reversed(path.split("/")):
            if not segment:
                continue
            segment = urllib.parse.unquote(segment)
            candidates = [segment]
            if "." in segment:
                candidates.append(segment.split(".", 1)[0])
            for candidate in candidates:
                if len(candidate) < 24:
                    continue
                if not re.fullmatch(r"[A-Za-z0-9_-]+", candidate):
                    continue
                padded = candidate + "=" * (-len(candidate) % 4)
                try:
                    data = json.loads(base64.urlsafe_b64decode(padded.encode()))
                except Exception:
                    continue
                if not isinstance(data, dict):
                    continue
                for key in ("n", "name", "filename"):
                    name = data.get(key)
                    if not isinstance(name, str):
                        continue
                    name = os.path.basename(name.strip())
                    if name and name not in (".", "..") and len(name.encode()) <= 200:
                        return name
        return None

    def _safe_override_name(self, url):
        path = urllib.parse.urlparse(url).path
        basename = os.path.basename(
            urllib.parse.unquote(path.rstrip("/")).replace("\\", "/")
        )
        if basename:
            token_like = bool(
                re.fullmatch(r"[A-Za-z0-9._~-]+", basename)
                and len(basename) >= 48
                and sum(c.isalnum() for c in basename) / len(basename) > 0.85
            )
            if len(basename.encode()) <= self.MAX_LITERAL_NAME and not token_like:
                return None
        name = self._token_name(url)
        if name:
            return name
        digest = hashlib.sha1(url.encode()).hexdigest()[:10]
        return f"download-{digest}.bin"

    def process(self, pyfile):
        override = self._safe_override_name(pyfile.url)
        if override:
            self.log_info(self._("Using safe filename: {}").format(override))
            pyfile.name = override
        super().process(pyfile)
