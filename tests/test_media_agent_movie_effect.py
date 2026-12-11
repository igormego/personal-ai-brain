import json
from pathlib import Path
from unittest import TestCase
from unittest.mock import Mock, patch
from uuid import uuid4

from personal_ai_brain.approved_effect import EffectDenied
from personal_ai_brain.media_agent import apply_owner_effect, parse_owner_effect


class MediaAgentMovieEffectTests(TestCase):
    def test_exact_film_uses_existing_approval_path(self):
        effect = parse_owner_effect(
            '{"service":"seerr","operation":"request_movie","target_id":256,"value":true}'
        )
        request_id = str(uuid4())
        with patch("personal_ai_brain.movie_request_socket.MovieSocketClient") as factory:
            factory.return_value.request.return_value = {"effect_performed": False}
            ordinary = Mock()
            receipt, performed = apply_owner_effect(ordinary, Path("/fixed-test.sock"), effect, request_id)
            factory.return_value.request.assert_called_once_with({"tmdb_id": 256}, request_id=request_id)
            ordinary.effect.assert_not_called()
        self.assertFalse(performed)
        self.assertFalse(receipt["effect_performed"])

    def test_never_accepts_arbitrary_seerr_action_target_or_arguments(self):
        base = {"service": "seerr", "operation": "request_movie", "target_id": 256, "value": True}
        for change in ({"operation": "delete_movie"}, {"target_id": True}, {"value": False},
                       {"target_id": "256"}, {"additional_option": 1}):
            with self.subTest(change=change), self.assertRaises(EffectDenied):
                parse_owner_effect(json.dumps({**base, **change}))
