import tempfile
from pathlib import Path
from unittest import TestCase
from unittest.mock import Mock
from uuid import uuid4

from personal_ai_brain.approved_effect import EffectDenied, EffectUncertain
from personal_ai_brain.effect_reservation import EffectReservations
from personal_ai_brain.media_stack_runtime import dispatch


class StandingMediaDispatchTests(TestCase):
    def setUp(self):
        self.target = {"service": "sonarr", "operation": "set_monitored",
                       "target_id": 8, "value": False}
        self.request = {"operation": "media.stack_effect", "arguments": self.target,
                        "request_id": str(uuid4())}
        self.adapter = Mock()
        self.adapter.prestate.return_value = {"target_id": 8, "monitored": True}

    def test_denies_effect_without_host_policy(self):
        with self.assertRaises(EffectDenied):
            dispatch(self.request, adapter=self.adapter)
        self.adapter.apply.assert_not_called()

    def test_reserves_before_apply_and_denies_replay(self):
        with tempfile.TemporaryDirectory() as temporary:
            reserve = EffectReservations(Path(temporary))
            self.adapter.apply.side_effect = EffectUncertain("effect_outcome_uncertain")
            with self.assertRaises(EffectUncertain):
                dispatch(self.request, adapter=self.adapter, reserve=reserve)
            with self.assertRaises(EffectUncertain):
                dispatch(self.request, adapter=self.adapter, reserve=reserve)
            self.adapter.apply.assert_called_once_with(self.target, self.adapter.prestate.return_value)
