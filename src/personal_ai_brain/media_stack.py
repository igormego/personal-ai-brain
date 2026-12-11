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
    "prowlarr": dict.fromkeys(("indexers", "indexer_status", "applications", "health"), False)
    | {"indexer": True},
    "sabnzbd": {"queue": False, "history": False, "job": True},
    "qbittorrent": {"torrents": False, "torrent": True},
    "plex": {"sections": False, "section_items": True, "metadata": True, "sessions": False},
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
