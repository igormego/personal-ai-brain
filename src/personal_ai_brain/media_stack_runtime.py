"""Typed reads and explicitly owner-directed effects on the fixed media socket."""

from functools import partial
from hashlib import sha256
import json
from pathlib import Path

from .approved_effect import EffectDenied
from .media_stack import MediaStackAdapter, validate_effect, validate_read
from .movie_request_socket import MovieSocketClient, movie_request_id

READ = "media.stack_read"
EFFECT = "media.stack_effect"
HOST_SOCKET = Path("/run/pab-movie-control/movie.sock")
CONTROL_SOCKET = Path("/movie-control/movie.sock")


class MediaStackClient:
    def __init__(self, path):
        self._client = MovieSocketClient(path)

    def read(self, arguments):
        return self._client._exchange(READ, validate_read(arguments))

    def effect(self, arguments, *, request_id):
        return self._client._exchange(EFFECT, validate_effect(arguments), movie_request_id(request_id))


def dispatch(request, *, adapter, reserve=None):
    operation, arguments, request_id = (request[key] for key in ("operation", "arguments", "request_id"))
    if operation == READ and request_id is None:
        return adapter.read(arguments)
    if operation != EFFECT or reserve is None:
        raise EffectDenied("effect_denied")
    effect = validate_effect(arguments)
    prestate = adapter.prestate(effect)
    fingerprint = sha256(json.dumps({"effect": effect, "prestate": prestate},
                                    sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    reserve(movie_request_id(request_id), fingerprint)
    # This vendor path deliberately does not claim atomic compare-and-swap.
    # An ambiguous write is left reserved for manual reconciliation.
    return adapter.apply(effect, prestate)


def register_control(registry, *, allow_effects=False):
    from .control import Capability, Rejected

    client = MediaStackClient(CONTROL_SOCKET)
    schemas = (
        (READ, "Read typed media evidence for the authenticated owner",
         "read_only", "none", validate_read, client.read,
         {"service": "string", "view": "string", "limit": "integer"},
         {"target_id": {"type": ["integer", "string"]}}),
        (EFFECT, "Perform one standing-scope effect on an exact existing media object",
         "approved_effect", "standing_media_effect", validate_effect, client.effect,
         {"service": "string", "operation": "string", "target_id": ["integer", "string"],
          "value": ["integer", "boolean"]}, {}),
    )

    def validate(validator, value):
        try:
            return validator(value)
        except EffectDenied:
            raise Rejected("invalid_media_stack_arguments") from None

    for name, description, risk, side_effect, validator, handler, required, optional in schemas:
        if name == EFFECT and not allow_effects:
            continue
        schema = {
            "type": "object", "additionalProperties": False, "required": list(required),
            "properties": {**{key: {"type": kind} for key, kind in required.items()}, **optional},
        }
        registry.register(Capability(name, description, risk, schema,
                                     partial(validate, validator), handler, side_effect))


def host_dispatch(credentials, *, allow_effects=False):
    from .media_stack_http import LocalMediaHTTP

    reserve = partial(_reserve, directory=Path("/var/lib/pab-media-stack")) if allow_effects else None
    return partial(dispatch, adapter=MediaStackAdapter(LocalMediaHTTP(credentials)), reserve=reserve)


def _reserve(request_id, fingerprint, *, directory):
    from .effect_reservation import EffectReservations

    EffectReservations(directory)(request_id, fingerprint)
