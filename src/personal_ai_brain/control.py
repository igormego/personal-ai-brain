"""Transport-independent request policy and explicitly bound read-only capabilities."""
from dataclasses import dataclass
from datetime import datetime, timezone, timedelta
import json
from pathlib import Path
import re
from typing import Callable
from uuid import UUID

from personal_ai_brain import runtime
from personal_ai_brain.machine_snapshot import build_machine_snapshot
from personal_ai_brain.assistant_project_os import StatusRejected, select_project_status, validate_selector


class Rejected(ValueError):
    """Messages are fixed policy codes, never input or exception text."""


class CapabilityFailed(RuntimeError):
    pass


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise Rejected("duplicate_json_key")
        result[key] = value
    return result


def parse_request(body, now=None):
    if not isinstance(body, str) or len(body.encode()) > 8192:
        raise Rejected("request_size")
    try:
        data = json.loads(body, object_pairs_hook=unique_object,
                          parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
        fields = {"schema_version", "request_id", "capability", "arguments", "requested_by", "requested_at"}
        if not isinstance(data, dict) or set(data) != fields or data["schema_version"] != "0.1":
            raise Rejected("request_schema")
        if not isinstance(data["request_id"], str) or str(UUID(data["request_id"])) != data["request_id"]:
            raise Rejected("request_id")
        for key in ("capability", "requested_by"):
            if not isinstance(data[key], str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", data[key]):
                raise Rejected("request_schema")
        if not isinstance(data["arguments"], dict):
            raise Rejected("arguments")
        date = data["requested_at"]
        if not isinstance(date, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-]\d{2}:\d{2})", date):
            raise Rejected("requested_at")
        when = datetime.fromisoformat(date.replace("Z", "+00:00"))
        age = (now or datetime.now(timezone.utc)) - when
        if not -timedelta(minutes=5) <= age <= timedelta(days=7):
            raise Rejected("request_expired_or_future")
        return data
    except Rejected:
        raise
    except (ValueError, TypeError, OverflowError, RecursionError):
        raise Rejected("malformed_request") from None


class Redactor:
    def __init__(self, secrets=()):
        self.secrets = tuple(value for value in secrets if value)

    def text(self, text):
        for secret in self.secrets:
            text = text.replace(secret, "[REDACTED]")
        text = re.sub(r"(?:github_pat_|gh[pousr]_)[A-Za-z0-9_]+", "[REDACTED]", text)
        text = re.sub(r"(?i)(?:bearer\s+|(?:token|password|secret|api[_-]?key)\s*[:=]\s*)[^\s,\"}]+", "[REDACTED]", text)
        return text

    def clean(self, value):
        if isinstance(value, dict):
            return {self.text(str(k)): self.clean(v) for k, v in value.items()}
        if isinstance(value, list):
            return [self.clean(v) for v in value]
        return self.text(value) if isinstance(value, str) else value


def no_arguments(arguments):
    if arguments != {}:
        raise Rejected("invalid_arguments")
    return {}


def log_arguments(arguments):
    if set(arguments) - {"lines"}:
        raise Rejected("invalid_arguments")
    lines = arguments.get("lines", 30)
    if type(lines) is not int or not 1 <= lines <= 100:
        raise Rejected("invalid_arguments")
    return {"lines": lines}


@dataclass(frozen=True)
class Capability:
    id: str
    description: str
    risk_level: str
    argument_schema: dict
    validate: Callable
    handler: Callable
    side_effect_class: str = "none"


class Registry:
    def __init__(self, capabilities=()):
        self.capabilities = {}
        for capability in capabilities:
            self.register(capability)

    def register(self, capability):
        if capability.id in self.capabilities:
            raise Rejected("duplicate_capability")
        bounded_work = (capability.id in {'work.submit', 'work.cancel'}
                        and capability.risk_level == 'bounded_work'
                        and capability.side_effect_class == 'local_work_handoff')
        approved_effect = (capability.id == 'effect.execute'
                           and capability.risk_level == 'approved_effect'
                           and capability.side_effect_class == 'trusted_host_effect')
        movie_request = (capability.id == 'media.request_movie'
                         and capability.risk_level == 'approved_effect'
                         and capability.side_effect_class == 'seerr_movie_request')
        standing_media = (capability.id == 'media.stack_effect'
                          and capability.risk_level == 'approved_effect'
                          and capability.side_effect_class == 'standing_media_effect')
        if not (bounded_work or approved_effect or movie_request or standing_media) and (
                capability.risk_level != "read_only" or capability.side_effect_class != "none"):
            raise Rejected("capability_policy_denied")
        self.capabilities[capability.id] = capability

    def resolve(self, name, arguments):
        capability = self.capabilities.get(name)
        if capability is None:
            raise Rejected("unknown_capability")
        return capability, capability.validate(arguments)


def build_registry(core_state: Path, reader_factory, redactor, work_client=None,
                   media_plan_provider=None, host_audit_snapshot: Path | None = None,
                   *, media_resource_provider=None, host_storage_snapshot: Path | None = None,
                   approved_effect_provider=None, movie_request_provider=None,
                   media_agent_report_provider=None):
    def runtime_health(_):
        health, code = runtime.health(core_state, core_state / "heartbeat.json")
        last = health.get("last_run", {})
        return {"runtime": health["runtime"], "last_manual_run_status": last.get("status"),
                "last_manual_run_at": last.get("finished_at"), "health_exit": code}

    def core_result(kind):
        def handler(_):
            reader = reader_factory()
            agent, snapshot, proposals = runtime.collect(reader)
            status, _ = runtime.classify(snapshot, reader.read_failures)
            if status == "source_read_failure":
                raise CapabilityFailed("source_read_failure")
            machine = build_machine_snapshot(snapshot, proposals)
            result = {"source_status": status, "health": machine["health"]}
            if kind == "snapshot":
                result["snapshot"] = machine
            elif kind == "report":
                result["report"] = agent.render_markdown(snapshot)
            elif kind == "rollup_proposals":
                result["proposals"] = [p.to_dict() for p in proposals]
            return result
        return handler

    def project_status(arguments):
        # The existing Core reader owns GitHub source access; the selector has
        # no repository/ref/path input and can never invoke coding or writes.
        reader = reader_factory()
        _agent, snapshot, _proposals = runtime.collect(reader)
        # Reuse the same source-read failure gate as core.snapshot: a partially
        # collected snapshot must never be presented as a fresh project status.
        status, _ = runtime.classify(snapshot, reader.read_failures)
        if status == "source_read_failure":
            raise CapabilityFailed("source_read_failure")
        try:
            return select_project_status(snapshot, arguments)
        except StatusRejected:
            raise CapabilityFailed("source_read_failure") from None

    def project_status_selector(arguments):
        try:
            return validate_selector(arguments)
        except StatusRejected:
            raise Rejected("invalid_project_selector") from None

    def logs_tail(arguments):
        path = core_state / "service.log"  # Fixed file, never a request argument.
        with path.open("rb") as source:
            size = source.seek(0, 2)
            source.seek(max(0, size - 8192))
            text = source.read(8192).decode("utf-8", errors="replace")
        if size > 8192:
            text = text.partition("\n")[2]
        text = redactor.text(text)
        text = "\n".join(text.splitlines()[-arguments["lines"]:])
        return {"log": "core.service", "text": text.encode()[-4096:].decode("utf-8", errors="ignore"),
                "bounded": True, "max_bytes": 4096}

    empty_schema = {"type": "object", "additionalProperties": False, "properties": {}}
    caps = [Capability("runtime.health", "Core process liveness and last manual run", "read_only", empty_schema, no_arguments, runtime_health)]
    for kind in ("health", "snapshot", "report", "rollup_proposals"):
        caps.append(Capability("core." + kind, "Fresh read-only Core " + kind, "read_only", empty_schema, no_arguments, core_result(kind)))
    caps.append(Capability("project_os.status", "Read-only one-project or workstream status",
                           "read_only",
                           {"type": "object", "additionalProperties": False,
                            "required": ["project_id"],
                            "properties": {"project_id": {"type": "string"},
                                           "workstream_id": {"type": "string"}}},
                           project_status_selector, project_status))
    caps.append(Capability("runtime.logs_tail", "Bounded redacted Core lifecycle log", "read_only",
                           {"type": "object", "additionalProperties": False, "properties": {"lines": {"type": "integer", "minimum": 1, "maximum": 100}}},
                           log_arguments, logs_tail))
    # The LLM/transport never receives Docker socket, SSH or a snapshot path.
    # This handler is absent unless the operator explicitly mounted a fixed
    # collector-produced file and enabled the capability at service startup.
    if host_audit_snapshot is not None:
        from .host_audit import AuditUnavailable, read_snapshot

        def homelab_audit(_):
            try:
                return read_snapshot(host_audit_snapshot)
            except AuditUnavailable:
                raise CapabilityFailed("host_audit_unavailable") from None

        caps.append(Capability(
            "homelab.audit", "Read recent sanitized Ubuntu inventory snapshot",
            "read_only", empty_schema, no_arguments, homelab_audit,
        ))
    # Opt-in generic host resource read. Only one registered storage resource
    # exists in this version; future host resources reuse this same broker
    # contract. No arbitrary device, filesystem path or command is accepted.
    if host_storage_snapshot is not None:
        from .host_storage import RESOURCE_ID, StorageUnavailable, read_snapshot as read_storage

        def host_resource_selector(arguments):
            if (type(arguments) is not dict or set(arguments) != {"resource_id"}
                    or arguments["resource_id"] != RESOURCE_ID):
                raise Rejected("invalid_host_resource")
            return {"resource_id": RESOURCE_ID}

        def host_resource_read(_):
            try:
                return read_storage(host_storage_snapshot)
            except StorageUnavailable:
                raise CapabilityFailed("host_resource_unavailable") from None

        caps.append(Capability(
            "homelab.resource_read", "Read an approved sanitized host resource",
            "read_only", {"type": "object", "additionalProperties": False,
                          "required": ["resource_id"],
                          "properties": {"resource_id": {"type": "string",
                                                       "enum": [RESOURCE_ID]}}},
            host_resource_selector, host_resource_read,
        ))
    # Source-only opt-in: an explicitly trusted Media operator must supply the
    # sanitized, complete, timestamped read provider. Production does not wire it.
    if media_resource_provider is not None or media_agent_report_provider is not None:
        from .media_agent_report import RESOURCE_ID as report_id
        from .assistant_media_resources import (
            MediaResourceUnavailable, read_media_resource,
            validate_media_selector as validate_legacy_media_selector,
        )
        media_query_broker = getattr(media_resource_provider, "query_broker", None)
        visible_queries = {}
        if media_query_broker is not None:
            from .resource_query import RESOURCE_SCHEMAS, validate_query
            for resource_id in sorted(RESOURCE_SCHEMAS):
                views = media_query_broker.available_views(resource_id)
                if views:
                    visible_queries[resource_id] = sorted(views)
        visible_views = sorted({view for views in visible_queries.values() for view in views})
        legacy_resources = []
        if media_resource_provider is not None:
            legacy_resources = ["sonarr/overview", "movies/watchlist-overview"]
            visible_views = visible_views or ["items", "profiles"]
        report_resources = []
        if media_agent_report_provider is not None:
            report_resources = [report_id]
            visible_views.append("latest")

        def media_selector(value):
            try:
                if type(value) is dict and value.get("resource_id") == report_id:
                    if (media_agent_report_provider is not None
                            and value == {"resource_id": report_id, "view": "latest", "limit": 1}
                            and type(value["limit"]) is int):
                        return value.copy()
                    raise ValueError()
                if (media_query_broker is not None and type(value) is dict
                        and value.get("resource_id") in RESOURCE_SCHEMAS):
                    return validate_query(value)
                if media_resource_provider is None:
                    raise ValueError()
                return validate_legacy_media_selector(value)
            except (MediaResourceUnavailable, ValueError, TypeError):
                raise Rejected("invalid_media_resource") from None

        def media_read(arguments):
            try:
                if arguments["resource_id"] == report_id:
                    return media_agent_report_provider()
                if (media_query_broker is not None
                        and arguments["resource_id"] in RESOURCE_SCHEMAS):
                    return media_query_broker.read(arguments, principal="owner")
                return read_media_resource(arguments, media_resource_provider)
            except (MediaResourceUnavailable, ValueError):
                raise CapabilityFailed("media_resource_unavailable") from None

        caps.append(Capability(
            "media.resource_read",
            "Read one approved, sanitized Media snapshot resource (source-only)",
            "read_only",
            {"type": "object", "additionalProperties": False,
             "required": ["resource_id"],
             "properties": {"resource_id": {"type": "string",
                                            "enum": legacy_resources + list(visible_queries) + report_resources},
                            "view": {"type": "string", "enum": visible_views},
                            "limit": {"type": "integer", "minimum": 1, "maximum": 10},
                            "target_id": {"type": "integer", "minimum": 1, "maximum": 2147483647,
                                          "description": "Exact Sonarr series ID, Radarr TMDb ID or Seerr request ID, with limit 1."},
                            "title": {"type": "string", "maxLength": 200,
                                      "description": "Optional title substring for Radarr items or Seerr requests."},
                            "related_id": {"type": "integer", "minimum": 1, "maximum": 2147483647,
                                           "description": "For Radarr queue, movie ID. For Seerr requests, TMDb ID."},
                            "request_status": {"type": "string",
                                               "enum": ["pending", "approved", "declined", "failed", "completed", "unknown"]},
                            "media_type": {"type": "string", "enum": ["movie", "tv"]},
                            "cursor": {"type": "string", "maxLength": 512}}},
            media_selector, media_read,
        ))
    if media_plan_provider is not None:
        # An operator must provide a trusted plan-only adapter; the existing
        # production worker does not wire one. This registry cannot request,
        # download, reacquire, write Seerr data or alter ARR configuration.
        from .assistant_media_selector import MovieSelectorRejected, validate_movie_selector
        from .assistant_media_plan import MediaPlanUnavailable, get_media_plan

        def validate_media_selector(value):
            try:
                return validate_movie_selector(value)
            except (MovieSelectorRejected, ValueError, TypeError, RecursionError):
                raise Rejected("invalid_movie_selector") from None

        def media_plan(arguments):
            try:
                return get_media_plan(arguments, media_plan_provider)
            except MediaPlanUnavailable:
                raise CapabilityFailed("media_plan_unavailable") from None

        caps.append(Capability(
            "media.plan_movie",
            "Read-only fixed movie request preflight; never submits a film",
            "read_only",
            {"oneOf": [
                {"type": "object", "additionalProperties": False,
                 "required": ["tmdb_id"], "properties": {
                     "tmdb_id": {"type": "integer", "minimum": 1}}},
                {"type": "object", "additionalProperties": False,
                 "required": ["title", "year"], "properties": {
                     "title": {"type": "string"}, "year": {"type": "integer"}}},
            ]},
            validate_media_selector, media_plan,
        ))
    if movie_request_provider is not None:
        from .approved_effect import EffectDenied
        from .movie_request_socket import movie_target

        def request_selector(value):
            try:
                return movie_target(value)
            except EffectDenied:
                raise Rejected("invalid_movie_selector") from None

        caps.append(Capability(
            "media.request_movie", "Submit one separately approved Seerr movie request",
            "approved_effect",
            {"type": "object", "additionalProperties": False, "required": ["tmdb_id"],
             "properties": {"tmdb_id": {"type": "integer", "minimum": 1}}},
            request_selector, movie_request_provider, "seerr_movie_request",
        ))
    # No model argument or private Issue can activate this lane. Only a
    # separately deployed operator-wired trusted adapter provides authority;
    # the normal registry has no effect capability without that provider.
    if approved_effect_provider is not None:
        from .approved_effect import EffectDenied, validate_arguments as effect_arguments

        if not callable(getattr(approved_effect_provider, "execute", None)):
            raise Rejected("effect_provider_invalid")

        def effect_selector(value):
            try:
                return effect_arguments(value)
            except EffectDenied:
                raise Rejected("invalid_effect_arguments") from None

        def effect_execute(value, request_id):
            return approved_effect_provider.execute(value, request_id=request_id)

        caps.append(Capability(
            "effect.execute", "Execute one separately approved, registered effect",
            "approved_effect",
            {"type": "object", "additionalProperties": False,
             "required": ["plan", "approval"],
             "properties": {"plan": {"type": "object"}, "approval": {"type": "object"}}},
            effect_selector, effect_execute, "trusted_host_effect",
        ))
    if work_client is not None:
        from .work_handoff import arguments as work_arguments
        from .work_contract import Rejected as WorkRejected
        for operation in ('work.submit', 'work.status', 'work.cancel'):
            def validate(value, operation=operation):
                try:
                    return work_arguments(operation, value)
                except (WorkRejected, ValueError, TypeError, RecursionError):
                    raise Rejected('invalid_work_arguments') from None
            def handle(value, request_id, operation=operation):
                return work_client.invoke(operation, value, request_id)
            field = 'contract' if operation == 'work.submit' else 'task_id'
            caps.append(Capability(operation, 'Bounded local Work Runner operation',
                'read_only' if operation == 'work.status' else 'bounded_work',
                {'type': 'object', 'additionalProperties': False, 'required': [field],
                 'properties': {field: {'type': 'object' if field == 'contract' else 'string'}}},
                validate, handle, 'none' if operation == 'work.status' else 'local_work_handoff'))
    return Registry(caps)
