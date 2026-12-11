"""Host-only HTTP transport for the typed media adapters."""

from contextlib import closing
from http.cookies import SimpleCookie
import json
import os
from pathlib import Path
import re
import sqlite3
from urllib.error import URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from xml.etree import ElementTree

from .approved_effect import EffectDenied

_PORTS = {
    "sonarr": 8989, "radarr": 7878, "prowlarr": 9696, "sabnzbd": 8081,
    "qbittorrent": 8080, "plex": 32400, "maintainerr": 6246,
}
_MAX_CONFIG = 1024 * 1024
_MAX_RESPONSE = 32 * 1024 * 1024
_DOWNLOAD_CONFIG = Path("/data/docker/sonarr/sonarr.db")


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class LocalMediaHTTP:
    def __init__(self, credentials):
        self._credentials = Path(credentials)
        self._opener = build_opener(ProxyHandler({}), _NoRedirect())
        self._qbit_cookie = None

    def _credential(self, name):
        fd = os.open(self._credentials / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            value = stream.read(_MAX_CONFIG + 1)
        if not value or len(value) > _MAX_CONFIG:
            raise ValueError
        return value

    def _api_key(self, service):
        if service == "sabnzbd":
            config = self._credential("sabnzbd.ini").decode("utf-8")
            misc = re.search(r"(?m)^\[misc\][ \t]*\r?\n((?:(?!^\[).*\n)*)", config)
            keys = re.findall(r"(?m)^api_key[ \t]*=[ \t]*([A-Za-z0-9_-]+)[ \t\r]*$",
                              misc.group(1) if misc else "")
            return keys[0] if len(keys) == 1 else None
        config = ElementTree.fromstring(self._credential(f"{service}.xml"))
        return config.attrib["PlexOnlineToken"] if service == "plex" else config.findtext("ApiKey")

    def _send(self, service, method, path, *, query=None, headers=None, data=None):
        if service not in _PORTS or method not in ("GET", "POST", "PUT"):
            raise ValueError
        if not re.fullmatch(r"/[A-Za-z0-9/_-]+", path) or "//" in path:
            raise ValueError
        origin = f"http://127.0.0.1:{_PORTS[service]}"
        url = origin + path + ("?" + urlencode(query) if query else "")
        headers = {"Accept": "application/json", **(headers or {})}
        # A Prowlarr test waits for its configured external provider. Leave
        # room for that response within the host socket's 85-second service limit.
        timeout = 45 if (service, method, path) == ("prowlarr", "POST", "/api/v1/indexer/test") else 12
        with self._opener.open(Request(url, data=data, headers=headers, method=method), timeout=timeout) as res:
            payload = res.read(_MAX_RESPONSE + 1)
            if len(payload) > _MAX_RESPONSE:
                raise ValueError
            return payload, res.headers

    def _login_qbit(self):
        # ARR's HTTP API deliberately masks the configured password. Read only
        # the enabled download client through the local read-only database.
        with closing(sqlite3.connect(_DOWNLOAD_CONFIG.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
            rows = db.execute(
                "SELECT Settings FROM DownloadClients WHERE Implementation = ? AND Enable = 1",
                ("QBittorrent",),
            ).fetchall()
        if len(rows) != 1:
            raise ValueError
        profile = json.loads(rows[0][0])
        username, password = profile["username"], profile["password"]
        if type(username) is not str or type(password) is not str or not username or not password:
            raise ValueError
        origin = f"http://127.0.0.1:{_PORTS['qbittorrent']}"
        payload, headers = self._send("qbittorrent", "POST", "/api/v2/auth/login", headers={
            "Content-Type": "application/x-www-form-urlencoded", "Referer": origin,
        }, data=urlencode({"username": username, "password": password}).encode("ascii"))
        cookie = SimpleCookie()
        cookie.load(headers.get("Set-Cookie", ""))
        if payload.strip() != b"Ok." or "SID" not in cookie or not cookie["SID"].value:
            raise ValueError
        self._qbit_cookie = cookie["SID"].OutputString(attrs=[])

    def __call__(self, service, method, path, *, query=None, body=None, form=None):
        try:
            headers = {}
            query = dict(query or {})
            if service in ("sonarr", "radarr", "prowlarr", "sabnzbd", "plex"):
                api_key = self._api_key(service)
                if type(api_key) is not str or not re.fullmatch(r"[A-Za-z0-9_-]{12,128}", api_key):
                    raise ValueError
                if service == "sabnzbd":
                    query["apikey"] = api_key
                else:
                    headers["X-Plex-Token" if service == "plex" else "X-Api-Key"] = api_key
            if service == "qbittorrent":
                if self._qbit_cookie is None:
                    self._login_qbit()
                headers["Cookie"] = self._qbit_cookie
                headers["Referer"] = f"http://127.0.0.1:{_PORTS['qbittorrent']}"
            if body is not None and form is not None:
                raise ValueError
            data = None
            if body is not None:
                data = json.dumps(body, separators=(",", ":"), allow_nan=False).encode("utf-8")
                headers["Content-Type"] = "application/json"
            if form is not None:
                data = urlencode(form).encode("ascii")
                headers["Content-Type"] = "application/x-www-form-urlencoded"
            payload, _ = self._send(service, method, path, query=query, data=data, headers=headers)
            return json.loads(payload) if payload.strip() else None
        except (URLError, OSError, TypeError, ValueError, KeyError, sqlite3.Error):
            raise EffectDenied("media_source_unavailable") from None
