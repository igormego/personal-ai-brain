"""Fixed vendor adapters for an operator-supplied JSON request function.

Read results contain bounded, allowlisted items. Effect prestate is the
operation-specific readback dictionary, including target_id. The operator
supplies a previously observed prestate as expected to apply().

The check immediately before a write is best-effort: a concurrent writer can
still change vendor state between requests. These adapters do not implement
the atomic CAS contract of ApprovedEffectBroker. The request function must
raise on unsuccessful HTTP responses. Prowlarr tests the configuration
fetched immediately before the action, with identity as its precondition.
Test and refresh confirm acknowledgement plus item identity. Refresh
completion is asynchronous.
"""
from __future__ import annotations

import re

from .approved_effect import EffectDenied, EffectUncertain


_ARR = {"sonarr": "series", "radarr": "movie"}
_ARR_FIELDS = {
    "set_monitored": "monitored",
    "set_quality_profile": "qualityProfileId",
}
_STATE_FIELDS = {
    **_ARR_FIELDS, "set_paused": "paused", "set_stopped": "stopped", "stop_rule_run": "stopped",
}
_READS = {
    **{service: {"items": False, resource: True, "profiles": False}
       for service, resource in _ARR.items()},
    "radarr": {"items": False, "movie": True, "profiles": False, "selection": True},
    "prowlarr": dict.fromkeys(("indexers", "indexer_status", "applications", "health"), False)
    | {"indexer": True},
    "sabnzbd": {"queue": False, "history": False, "job": True},
    "qbittorrent": {"torrents": False, "torrent": True},
    "plex": {"sections": False, "section_items": True, "metadata": True, "versions": True, "sessions": False},
    "maintainerr": {"rules": False, "collections": False, "rule": True},
}
_EFFECTS = {
    **{service: {"set_monitored": bool, "set_quality_profile": int} for service in _ARR},
    "prowlarr": {"test": bool},
    "sabnzbd": {"set_paused": bool},
    "qbittorrent": {"set_stopped": bool},
    "plex": {"refresh": bool},
    "maintainerr": {"stop_rule_run": bool},
}
_SAB_STATES = ("Paused", "Queued", "Downloading", "Grabbing")
_SAB_HISTORY_STATES = ("Completed", "Failed", "Extracting", "Verifying", "Repairing", "Moving")
_QBIT_STOPPED = ("stoppedDL", "stoppedUP")
_QBIT_ACTIVE = (
    "uploading", "stalledUP", "queuedUP", "forcedUP", "downloading", "stalledDL",
    "queuedDL", "forcedDL", "metaDL", "forcedMetaDL",
)
_QBIT_OTHER = (
    "error", "missingFiles", "checkingUP", "checkingDL", "checkingResumeData",
    "allocating", "moving", "unknown",
)


def _deny():
    raise EffectDenied("effect_denied")


def _positive(value):
    return type(value) is int and 1 <= value <= 2147483647


def _target_ok(service, value):
    if service == "sabnzbd":
        return type(value) is str and re.fullmatch(
            r"(?:SABnzbd_nzo_[a-z0-9_]{8}|[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12})",
            value,
        ) is not None
    if service == "qbittorrent":
        return type(value) is str and re.fullmatch(r"[a-f0-9]{40}(?:[a-f0-9]{24})?", value) is not None
    return _positive(value)


def validate_read(args):
    """Validate and copy the fixed read arguments."""
    if type(args) is not dict:
        _deny()
    service, view, limit = (args.get(key) for key in ("service", "view", "limit"))
    if (type(service) is not str or type(view) is not str or view not in _READS.get(service, {})
            or type(limit) is not int or not 1 <= limit <= 6):
        _deny()
    keys = {"service", "view", "limit"}
    if _READS[service][view]:
        keys.add("target_id")
        if not _target_ok(service, args.get("target_id")):
            _deny()
    if set(args) != keys:
        _deny()
    return dict(args)


def validate_effect(args):
    """Validate and copy an exact-target effect with an explicit desired value."""
    if type(args) is not dict or set(args) != {"service", "operation", "target_id", "value"}:
        _deny()
    service, operation, target, value = (args[key] for key in (
        "service", "operation", "target_id", "value"
    ))
    if type(service) is not str or type(operation) is not str:
        _deny()
    if (type(value) is not _EFFECTS.get(service, {}).get(operation)
            or not _target_ok(service, target)
            or (type(value) is int and not _positive(value))
            or (operation in ("test", "refresh", "stop_rule_run") and value is not True)):
        _deny()
    return dict(args)


def _rows(data):
    if type(data) is not list:
        _deny()
    return data


def _identity(service, row, field, target=None):
    value = row.get(field)
    # Plex emits numeric keys as strings in its JSON representation.
    if service == "plex" and type(value) is str and re.fullmatch(r"[1-9][0-9]{0,9}", value):
        value = int(value)
    if not _target_ok(service, value) or (target is not None and value != target):
        _deny()
    return {"target_id": value}


def _exact(rows, key, target):
    matches = [row for row in rows if row[key] == target]
    if len(matches) > 1:
        _deny()
    return matches[0] if matches else None


def _arr_item(service, row, target=None):
    item = _identity(service, row, "id", target)
    monitored, profile = row["monitored"], row["qualityProfileId"]
    if type(monitored) is not bool or not _positive(profile):
        _deny()
    return {**item, "monitored": monitored, "qualityProfileId": profile}


def _job(service, row, states):
    key, state_key = ("nzo_id", "status") if service == "sabnzbd" else ("hash", "state")
    return {**_identity(service, row, key), "state": _label(row.get(state_key), states)}


def _label(value, allowed):
    return value if type(value) is str and value in allowed else "unknown"


def _plex_rows(data, field):
    container = data["MediaContainer"]
    if field in container:
        return _rows(container[field])
    if type(container.get("size")) is int and container["size"] == 0:
        return []
    _deny()


class MediaStackAdapter:
    """Expose fixed reads and one-attempt writes through the injected request."""

    def __init__(self, request):
        self._request = request

    def _sab_page(self, view, limit, start=0):
        response = self._request("sabnzbd", "GET", "/api", query={
            "mode": view, "output": "json", "start": start, "limit": limit,
        })
        rows = _rows(response[view]["slots"])
        if len(rows) > limit:
            _deny()
        return rows

    def _sab_job(self, target):
        # Bound exact-job lookup to six pages of six slots per observation.
        for start in range(0, 36, 6):
            rows = [_job("sabnzbd", row, _SAB_STATES)
                    for row in self._sab_page("queue", 6, start)]
            match = _exact(rows, "target_id", target)
            if match is not None:
                return match
            if len(rows) < 6:
                break
        _deny()

    def _torrent_rows(self, limit, target=None):
        query = {"limit": limit} if target is None else {"hashes": target}
        return _rows(self._request("qbittorrent", "GET", "/api/v2/torrents/info", query=query))

    def _torrent(self, target):
        rows = self._torrent_rows(1, target)
        if len(rows) != 1:
            _deny()
        _identity("qbittorrent", rows[0], "hash", target)
        return _job("qbittorrent", rows[0], _QBIT_STOPPED + _QBIT_ACTIVE + _QBIT_OTHER)

    def _plex_metadata(self, target):
        rows = _plex_rows(self._request("plex", "GET", f"/library/metadata/{target}"), "Metadata")
        if len(rows) != 1:
            _deny()
        return _identity("plex", rows[0], "ratingKey", target)

    def _plex_versions(self, target, limit):
        rows = _plex_rows(self._request(
            "plex", "GET", f"/library/metadata/{target}", query={"checkFiles": 1},
        ), "Metadata")
        if len(rows) != 1:
            _deny()
        item = _identity("plex", rows[0], "ratingKey", target)
        media = rows[0].get("Media")
        if type(media) is not list:
            return {**item, "versions": None, "more_versions": None}
        # Cap parts across all versions so a multi-part item fits the socket.
        remaining_parts = 6
        versions = []
        for row in media[:limit]:
            version = _version(row, min(limit, remaining_parts))
            remaining_parts -= len(version["parts"] or ())
            versions.append(version)
        return {**item, "versions": versions, "more_versions": len(media) > limit}

    def _radarr_selection(self, target, limit):
        movie = self._request("radarr", "GET", f"/api/v3/movie/{target}")
        item = _arr_item("radarr", movie, target)
        file_id = _integer(movie.get("movieFileId"), 1, 2147483647)
        if "movieFileId" not in movie:
            nested_file = _nested_id(movie.get("movieFile"))
            file_id = nested_file if _positive(nested_file) else None
        has_file = _flag(movie.get("hasFile"))
        result = {
            **item, "has_file": has_file, "movie_file_id": file_id,
            "runtime_minutes": _integer(movie.get("runtime")),
            "original_language_id": _nested_id(movie.get("originalLanguage")),
            "profile": None, "file": None, "history": None, "more_history": None,
        }
        profile_id = item["qualityProfileId"]
        try:
            profile = self._request("radarr", "GET", f"/api/v3/qualityprofile/{profile_id}")
            _identity("radarr", profile, "id", profile_id)
            result["profile"] = _profile(profile)
        except (EffectDenied, TypeError, AttributeError, KeyError):
            pass
        if has_file is True and file_id is not None:
            try:
                file = self._request("radarr", "GET", f"/api/v3/moviefile/{file_id}")
                _identity("radarr", file, "id", file_id)
                _identity("radarr", file, "movieId", target)
                result["file"] = _movie_file(file)
            except (EffectDenied, TypeError, AttributeError, KeyError):
                pass
        try:
            # This existing endpoint is movie-scoped, but returns an unpaged array.
            # The transport caps the response bytes and projection caps the records.
            history = _rows(self._request(
                "radarr", "GET", "/api/v3/history/movie", query={"movieId": target},
            ))
            for row in history[:limit]:
                _identity("radarr", row, "movieId", target)
            result.update(_bounded(history, limit, "history", _history_event))
        except (EffectDenied, TypeError, AttributeError, KeyError):
            pass
        return result

    def _maintainerr_rule(self, target):
        row = self._request("maintainerr", "GET", f"/api/rules/{target}")
        return _identity("maintainerr", row, "id", target)

    def read(self, args):
        args = validate_read(args)
        service, view, limit = (args[key] for key in ("service", "view", "limit"))
        try:
            items = self._read(service, view, limit, args.get("target_id"))
        except Exception:
            raise EffectDenied("effect_denied") from None
        return {"service": service, "view": view, "items": items}

    def _read(self, service, view, limit, target):
        if service == "radarr" and view == "selection":
            return [self._radarr_selection(target, limit)]
        if service in _ARR:
            base = f"/api/v3/{_ARR[service]}"
            if target is not None:
                return [_arr_item(service, self._request(service, "GET", f"{base}/{target}"), target)]
            if view == "profiles":
                rows = _rows(self._request(service, "GET", "/api/v3/qualityprofile"))
                return [_identity(service, row, "id") for row in rows[:limit]]
            return [_arr_item(service, row)
                    for row in _rows(self._request(service, "GET", base))[:limit]]
        if service == "prowlarr":
            if target is not None:
                row = self._request(service, "GET", f"/api/v1/indexer/{target}")
                return [_identity(service, row, "id", target)]
            path, field = {
                "indexers": ("indexer", "id"), "indexer_status": ("indexerstatus", "indexerId"),
                "applications": ("applications", "id"), "health": ("health", None),
            }[view]
            rows = _rows(self._request(service, "GET", f"/api/v1/{path}"))[:limit]
            if field is None:
                return [{"severity": _label(row.get("type"), ("ok", "notice", "warning", "error"))}
                        for row in rows]
            return [_identity(service, row, field) for row in rows]
        if service == "sabnzbd":
            if target is not None:
                return [self._sab_job(target)]
            states = _SAB_STATES if view == "queue" else _SAB_HISTORY_STATES
            return [_job(service, row, states) for row in self._sab_page(view, limit)]
        if service == "qbittorrent":
            if target is not None:
                return [self._torrent(target)]
            return [_job(service, row, _QBIT_STOPPED + _QBIT_ACTIVE + _QBIT_OTHER)
                    for row in self._torrent_rows(limit)[:limit]]
        if service == "maintainerr":
            if target is not None:
                return [self._maintainerr_rule(target)]
            path = "/api/rules" if view == "rules" else "/api/collections/overlay-data"
            rows = _rows(self._request(service, "GET", path))
            return [_identity(service, row, "id") for row in rows[:limit]]
        if view == "versions":
            return [self._plex_versions(target, limit)]
        if view == "metadata":
            return [self._plex_metadata(target)]
        if view == "sessions":
            rows = _plex_rows(self._request(service, "GET", "/status/sessions"), "Metadata")
            return [{"session_count": len(rows)}]
        if view == "sections":
            rows = _plex_rows(self._request(service, "GET", "/library/sections"), "Directory")
            return [_identity(service, row, "key") for row in rows[:limit]]
        # Establish the section ID separately: an empty listing alone cannot
        # distinguish an empty section from an unverified target.
        sections = _plex_rows(self._request(service, "GET", "/library/sections"), "Directory")
        if _exact([_identity(service, row, "key") for row in sections], "target_id", target) is None:
            _deny()
        data = self._request(service, "GET", f"/library/sections/{target}/all", query={
            "X-Plex-Container-Start": 0, "X-Plex-Container-Size": limit,
        })
        return [_identity(service, row, "ratingKey") for row in _plex_rows(data, "Metadata")[:limit]]

    def _observe(self, service, operation, target):
        """Return safe prestate and any private object needed for the action."""
        if service in _ARR:
            base = f"/api/v3/{_ARR[service]}"
            item = _arr_item(service, self._request(service, "GET", f"{base}/{target}"), target)
            field = _ARR_FIELDS[operation]
            return {"target_id": target, field: item[field]}, None
        if service == "prowlarr":
            provider = self._request(service, "GET", f"/api/v1/indexer/{target}")
            return _identity(service, provider, "id", target), provider
        if service == "plex":
            return self._plex_metadata(target), None
        if service == "maintainerr":
            item = self._maintainerr_rule(target)
            status = self._request("maintainerr", "GET", "/api/rules/execute/status")
            active = status["executingRuleGroupId"] == target or any(
                target in _rows(status[key]) for key in ("pendingRuleGroupIds", "queue")
            )
            return {**item, "stopped": not active}, None
        if service == "sabnzbd":
            state = self._sab_job(target)["state"]
            if state not in _SAB_STATES:
                _deny()
            return {"target_id": target, "paused": state == "Paused"}, None
        state = self._torrent(target)["state"]
        if state not in _QBIT_STOPPED + _QBIT_ACTIVE:
            _deny()
        return {"target_id": target, "stopped": state in _QBIT_STOPPED}, None

    def prestate(self, args):
        args = validate_effect(args)
        try:
            observed, _ = self._observe(args["service"], args["operation"], args["target_id"])
        except Exception:
            raise EffectDenied("effect_denied") from None
        return observed

    def _write(self, service, operation, target, value, provider):
        if service in _ARR:
            resource = _ARR[service]
            ids = "seriesIds" if resource == "series" else "movieIds"
            self._request(service, "PUT", f"/api/v3/{resource}/editor",
                          body={ids: [target], _ARR_FIELDS[operation]: value})
        elif service == "prowlarr":
            response = self._request(service, "POST", "/api/v1/indexer/test", body=provider)
            # Prowlarr returns an empty JSON object on successful validation.
            if response not in (None, {}, "{}"):
                _deny()
        elif service == "plex":
            if self._request(service, "PUT", f"/library/metadata/{target}/refresh") is not None:
                _deny()
        elif service == "sabnzbd":
            response = self._request(service, "GET", "/api", query={
                "mode": "queue", "name": "pause" if value else "resume",
                "value": target, "output": "json",
            })
            if response["status"] is not True or response.get("error"):
                _deny()
        elif service == "maintainerr":
            if self._request(service, "POST", f"/api/rules/{target}/execute/stop") is not None:
                _deny()
        else:
            action = "stop" if value else "start"
            if self._request(service, "POST", f"/api/v2/torrents/{action}",
                             form={"hashes": target}) is not None:
                _deny()

    def apply(self, args, expected):
        args = validate_effect(args)
        service, operation, target, value = (args[key] for key in (
            "service", "operation", "target_id", "value"
        ))
        field = _STATE_FIELDS.get(operation)
        try:
            if operation == "set_quality_profile":
                profile = self._request(service, "GET", f"/api/v3/qualityprofile/{value}")
                _identity(service, profile, "id", value)
            before, provider = self._observe(service, operation, target)
            if (type(expected) is not dict or expected.keys() != before.keys()
                    or any(type(expected[key]) is not type(observed) or expected[key] != observed
                           for key, observed in before.items())):
                _deny()
            if field is not None and before[field] == value:
                _deny()
        except Exception:
            raise EffectDenied("effect_denied") from None

        try:
            self._write(service, operation, target, value, provider)
            after, _ = self._observe(service, operation, target)
            desired = before if field is None else {**before, field: value}
            if after != desired:
                _deny()
        except Exception:
            raise EffectUncertain("effect_outcome_uncertain") from None
        return {"status": "acknowledged" if field is None else "verified",
                "target_id": target, "readback": after}


def _integer(value, low=0, high=2**53 - 1):
    return value if type(value) is int and low <= value <= high else None


def _score(value):
    return _integer(value, -(2**31), 2**31 - 1)


def _flag(value):
    return value if type(value) is bool else None


def _plex_flag(value):
    if type(value) in (str, int) and value in ("0", "1", 0, 1):
        return value in ("1", 1)
    return _flag(value)


def _part(row):
    exists, accessible = (_plex_flag(row.get(key)) for key in ("exists", "accessible"))
    availability = "unknown"
    if exists is False:
        availability = "missing"
    elif exists is True and accessible is True:
        availability = "accessible"
    return {
        **_identity("plex", row, "id"), "availability": availability,
        "exists": exists, "accessible": accessible,
        "size_bytes": _integer(row.get("size")), "duration_ms": _integer(row.get("duration")),
    }


def _version(row, limit):
    return {
        **_identity("plex", row, "id"),
        **_bounded(row.get("Part"), limit, "parts", _part),
        **{key: _integer(row.get(key)) for key in ("width", "height", "bitrate", "duration", "audioChannels")},
        "container": _label(row.get("container"), ("mkv", "mp4", "mpegts", "avi", "mov", "m4v")),
        "video_codec": _label(row.get("videoCodec"), ("h264", "hevc", "av1", "mpeg2video", "vp9", "vc1")),
        "audio_codec": _label(row.get("audioCodec"), ("aac", "ac3", "eac3", "dts", "truehd", "flac", "mp3", "opus")),
    }


def _bounded(rows, limit, field, project):
    if type(rows) is not list:
        return {field: None, f"more_{field}": None}
    return {field: [project(row) for row in rows[:limit]], f"more_{field}": len(rows) > limit}


def _nested_id(row):
    return _integer(row.get("id"), 0, 2147483647) if type(row) is dict else None


def _qualities(rows):
    # The wire order is lowest to highest. Groups and qualities share the same
    # ID space as the profile cutoff, and are explicitly tagged.
    if type(rows) is not list:
        return None, None
    entries = []
    remaining_members = 28
    truncated = len(rows) > 32
    for row in rows[:32]:
        group = row.get("items")
        if type(group) is list and group:
            members = [[_nested_id(member.get("quality")), _flag(member.get("allowed"))]
                       for member in group[:remaining_members]]
            truncated |= len(members) < len(group)
            remaining_members -= len(members)
            entries.append(["group", _integer(row.get("id"), 1, 2147483647),
                            _flag(row.get("allowed")), members])
        else:
            entries.append(["quality", _nested_id(row.get("quality")), _flag(row.get("allowed"))])
    return entries, truncated


def _format_score(row):
    return {"format_id": _integer(row.get("format"), 1, 2147483647), "score": _score(row.get("score"))}


def _profile(row):
    formats = row.get("formatItems")
    scored_formats = None
    if type(formats) is list:
        scored_formats = [fmt for fmt in formats if _score(fmt.get("score")) not in (0, None)]
    language = row.get("language")
    qualities, more_qualities = _qualities(row.get("items"))
    return {
        "cutoff_id": _integer(row.get("cutoff"), 0, 2147483647),
        "upgrade_allowed": _flag(row.get("upgradeAllowed")),
        "min_format_score": _score(row.get("minFormatScore")),
        "cutoff_format_score": _score(row.get("cutoffFormatScore")),
        "min_upgrade_format_score": _score(row.get("minUpgradeFormatScore")),
        "language_id": _integer(language.get("id") if type(language) is dict else None, -2, 2147483647),
        "qualities_low_to_high": qualities,
        "more_qualities": more_qualities,
        **_bounded(scored_formats, 18, "format_scores", _format_score),
    }


def _movie_file(row):
    media = row.get("mediaInfo")
    if type(media) is not dict:
        media = {}
    quality = row.get("quality")
    if type(quality) is not dict:
        quality = {}
    source = quality.get("quality")
    if type(source) is not dict:
        source = {}
    runtime = media.get("runTime")
    seconds = None
    if type(runtime) is str and re.fullmatch(r"[0-9]{2}:[0-5][0-9]:[0-5][0-9](?:\.[0-9]{1,7})?", runtime):
        hours, minutes, seconds = map(int, runtime[:8].split(":"))
        seconds += hours * 3600 + minutes * 60
    return {
        "quality_id": _nested_id(source),
        "source": _label(source.get("source"), ("television", "telecine", "telesync", "cam", "dvd", "webdl", "webrip", "bluray")),
        "resolution": _integer(source.get("resolution")),
        "format_score": _score(row.get("customFormatScore")), "size_bytes": _integer(row.get("size")),
        **_bounded(row.get("languages"), 12, "language_ids", _nested_id),
        "run_time_seconds": seconds,
        "video_bitrate": _integer(media.get("videoBitrate")),
        "audio_bitrate": _integer(media.get("audioBitrate")),
        "dynamic_range": _label(media.get("videoDynamicRangeType"), (
            "SDR", "HDR10", "HDR10Plus", "HLG", "DV", "DV HDR10", "DV HDR10Plus", "DV HLG",
        )),
        "video_codec": _label(media.get("videoCodec"), ("x264", "x265", "h264", "h265", "AV1", "HEVC", "MPEG-2", "VC-1")),
        "audio_codec": _label(media.get("audioCodec"), ("AAC", "AC3", "EAC3", "EAC3 Atmos", "DTS", "DTS-HD MA", "TrueHD", "TrueHD Atmos", "FLAC", "MP3", "Opus")),
        "audio_channels": _label(str(media.get("audioChannels")), ("1", "2", "5.1", "7.1", "2.0", "7.1.4")),
    }


def _history_event(row):
    return {
        "event": _label(row.get("eventType"), (
            "grabbed", "downloadFolderImported", "downloadFailed", "movieFileDeleted",
            "movieFileRenamed", "movieFileImported", "downloadIgnored",
        )),
        "format_score": _score(row.get("customFormatScore")),
    }
