"""Read and summarize the fixed daily Media Agent report for Control."""
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import stat

from .arr_request_status import valid_request_status_row
from .media_agent import MAX_READS, MODEL, MODEL_FIELDS, RADARR, ROOT_QUERIES, SEERR

RESOURCE_ID = "agents/media-agent"
REPORT_PATH = Path("/media-agent-report/latest.json")
MAX_BYTES = 32_768
REPORT_TTL = timedelta(hours=26)
SOURCE_WINDOW = timedelta(seconds=120)
RUN_STATUSES = {
    "diagnosed", "budget_exhausted", "insufficient_source_evidence",
    "invalid_tool_batch", "unregistered_or_replayed_tool_call",
    "model_input_too_large", "model_response_invalid", "model_response_too_large",
    "model_auth_unavailable", "model_rate_or_budget_limit", "model_http_unavailable",
    "model_timeout", "model_network_unavailable",
}
SELECTOR = re.compile(r"(arr/seerr|arr/radarr)/(requests|movie|queue)(?::([1-9][0-9]{0,9}))?")
STAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:Z|\+00:00)")


def _require(condition):
    if not condition:
        raise ValueError()


def _unique(pairs):
    result = dict(pairs)
    _require(len(result) == len(pairs))
    return result


def _timestamp(value, now):
    _require(type(value) is str and STAMP.fullmatch(value))
    stamp = datetime.fromisoformat(value)
    _require(stamp <= now)
    return stamp


def _bounded_int(value, maximum):
    return type(value) is int and 0 <= value <= maximum


def _evidence(raw, finished, now):
    _require(type(raw) is dict and len(raw) <= MAX_READS)
    allowed = set(ROOT_QUERIES)
    tools, requests, movies, queue = [], [], [], []
    for selector, entry in raw.items():
        match = SELECTOR.fullmatch(selector)
        _require(match and type(entry) is dict)
        resource, view, target = match.groups()
        _require((resource, view) in MODEL_FIELDS and entry["resource_id"] == resource)
        status = entry["status"]
        _require(status in ("available", "source_unavailable"))
        tool = {"resource_id": resource, "view": view, "status": status}
        tools.append(tool)
        if status == "source_unavailable":
            _require(set(entry) == {"status", "resource_id"})
            continue

        _require(set(entry) == {"status", "resource_id", "view", "collected_at",
                                "more_results", "items"} and entry["view"] == view)
        collected = _timestamp(entry["collected_at"], now)
        fresh = abs(finished - collected) <= SOURCE_WINDOW
        items = entry["items"]
        _require(type(entry["more_results"]) is bool and type(items) is list
                 and len(items) <= (1 if view == "movie" else 6))
        tool.update(collected_at=collected.isoformat(), fresh_at_run_completion=fresh,
                    more_results=entry["more_results"], item_count=len(items))
        fields = set(MODEL_FIELDS[resource, view])
        if view != "queue":
            fields.add("follow_up")
        for item in items:
            _require(type(item) is dict and set(item) == fields)
            row = {key: item[key] for key in MODEL_FIELDS[resource, view]}
            if view == "requests":
                _require(valid_request_status_row(resource, view, dict(row, id=1, media_type="movie")))
                for key in ("created_at", "updated_at"):
                    if row[key] is not None:
                        _timestamp(row[key], now)
                follow_up = f'{RADARR}/movie:{row["tmdb_id"]}'
                if fresh:
                    requests.append(row)
            elif view == "movie":
                _require(valid_request_status_row(resource, view, dict(row, quality_profile_id=1))
                         and str(row["tmdb_id"]) == target)
                follow_up = f'{RADARR}/queue:{row["id"]}'
                if fresh:
                    movies.append(row)
            else:
                _require(valid_request_status_row(resource, view, dict(row, id=1))
                         and (target is None or str(row["movie_id"]) == target))
                if fresh:
                    queue.append(row)
                continue
            _require(item["follow_up"] == follow_up)
            allowed.add(follow_up)
    _require(raw.keys() <= allowed)

    requested = {row["tmdb_id"] for row in requests}
    matched = [row for row in movies if row["tmdb_id"] in requested]
    completed = {row["tmdb_id"] for row in requests
                 if row["request_status"] == "completed" and row["media_status"] == "available"}
    completed_with_file = {row["tmdb_id"] for row in matched
                           if row["has_file"] and row["tmdb_id"] in completed}
    missing = {row["id"] for row in matched if not row["has_file"]}
    paused = {row["movie_id"] for row in queue if row["status"] == "paused"} & missing
    observations = {
        "requested_movies_matched_in_radarr": len(matched),
        "matched_movies_without_radarr_file": len(missing),
        "matched_completed_available_requests_with_radarr_file": len(completed_with_file),
        "matched_movies_without_file_with_paused_queue_entry": len(paused),
    }
    diagnosis = "The checked evidence did not establish a matched acquisition problem."
    if paused:
        diagnosis = "A requested movie without a Radarr file had a paused queue entry."
    elif missing:
        diagnosis = "A requested movie matched a Radarr record without a file."
    elif completed_with_file:
        diagnosis = "A checked Seerr request was complete and Radarr had the corresponding file."
    return tools, observations, diagnosis


def _summarize(report, now):
    _require(type(report) is dict and set(report) == {
        "schema_version", "finished_at", "status", "diagnosis", "effect_performed",
        "model", "model_requests", "token_usage", "evidence",
    })
    _require(report["schema_version"] == "0.1" and report["model"] == MODEL
             and report["effect_performed"] is False)
    status, diagnosis = report["status"], report["diagnosis"]
    _require(type(status) is str and status in RUN_STATUSES)
    _require(type(diagnosis) is str and 0 < len(diagnosis) <= 1536
             if status == "diagnosed" else diagnosis is None)
    finished = _timestamp(report["finished_at"], now)
    age = now - finished
    count, usage = report["model_requests"], report["token_usage"]
    _require(_bounded_int(count, MAX_READS + 1)
             and type(usage) is dict and set(usage) == {"input_tokens", "output_tokens"}
             and all(_bounded_int(value, count * 100_000) for value in usage.values()))
    evidence = report["evidence"]
    _require(type(evidence) is dict and len(evidence) <= count)
    tools, observations, summary = _evidence(evidence, finished, now)
    result = {"status": "stale" if age > REPORT_TTL else "available", "run_status": status,
              "generated_at": finished.isoformat(), "report_age_seconds": int(age.total_seconds())}
    if age <= REPORT_TTL:
        result.update(tool_choices=tools, observations=observations, diagnosis=summary,
                      model_requests=count, token_usage=usage)
    return result


def read_latest_report(*, now=None):
    """Only the fixed daily mount is readable. Return fixed codes on failure."""
    result = {"resource_id": RESOURCE_ID, "view": "latest", "effect_performed": False}
    try:
        directory = os.open(REPORT_PATH.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fd = os.open(REPORT_PATH.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                         dir_fd=directory)
        finally:
            os.close(directory)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            _require(stat.S_ISREG(info.st_mode) and info.st_size <= MAX_BYTES)
            raw = stream.read(MAX_BYTES + 1)
        _require(len(raw) <= MAX_BYTES)
        result.update(_summarize(json.loads(raw, object_pairs_hook=_unique),
                                 now or datetime.now(timezone.utc)))
    except (OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError):
        result["status"] = "unavailable"
    return result
