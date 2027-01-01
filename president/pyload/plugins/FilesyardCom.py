import base64
import json
import os
import re

from ..base.simple_downloader import SimpleDownloader


class FilesyardCom(SimpleDownloader):
    __name__ = "FilesyardCom"
    __type__ = "downloader"
    __version__ = "0.01"
    __status__ = "testing"

    __pattern__ = r"https?://(?:[a-z0-9-]+\.)*filesyard\.com/d/[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)?"

    __config__ = [
        ("enabled", "bool", "Activated", True),
        ("use_premium", "bool", "Use premium account if available", True),
        ("fallback", "bool", "Fallback to free download if premium fails", True),
        ("chk_filesize", "bool", "Check file size", True),
        ("max_wait", "int", "Reconnect if waiting time is greater than minutes", 10),
    ]

    __description__ = """FilesYard.com downloader plugin"""
    __license__ = "GPLv3"
    __authors__ = [("local", "local")]

    DIRECT_LINK = True
    DISPOSITION = True

    def setup(self):
        self.resume_download = True
        self.multi_dl = True
        self.chunk_limit = -1

    @staticmethod
    def _name_from_url(url):
        match = re.search(r"/d/([A-Za-z0-9_-]+)", url)
        if not match:
            return None
        token = match.group(1)
        token += "=" * (-len(token) % 4)
        try:
            data = json.loads(base64.urlsafe_b64decode(token.encode()))
        except Exception:
            return None
        name = data.get("n") if isinstance(data, dict) else None
        if not isinstance(name, str):
            return None
        name = os.path.basename(name).strip()
        if not name or name in (".", ".."):
            return None
        return name

    def handle_direct(self, pyfile):
        # The URL path is an 800+ char signed token; never use it as a filename
        # (Linux rejects it with ENAMETOOLONG / pyLoad IOError 36). The token's
        # base64 JSON payload carries the real filename in its `n` field.
        pyfile.name = self._name_from_url(pyfile.url) or "filesyard-download.bin"
        self.link = pyfile.url
