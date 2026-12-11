from collections import deque
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from personal_ai_brain import media_agent
from personal_ai_brain.media_agent import RADARR, SEERR, diagnose
from personal_ai_brain.resource_query import QueryUnavailable

COLLECTED = "2026-12-11T12:00:00Z"


def tool(resource, sequence):
    return {"type": "function_call", "name": "resource_read", "call_id": f"call_{sequence}",
            "arguments": json.dumps({"resource_id": resource})}


def answer(text):
    return {"type": "message", "role": "assistant", "status": "completed",
            "content": [{"type": "output_text", "text": text}]}


class Provider:
    def __init__(self, *steps):
        self.steps = deque(steps)
        self.requests = []

    def __call__(self, raw):
        self.requests.append(json.loads(raw))
        return json.dumps({
            "status": "completed", "output": [self.steps.popleft()],
            "usage": {"input_tokens": 10, "output_tokens": 5},
        }).encode()


class Broker:
    def __init__(self, items):
        self.items = items
        self.reads = []

    def read(self, query, *, principal):
        assert principal == "owner"
        self.reads.append(query)
        key = query["resource_id"], query["view"]
        if key not in self.items:
            raise QueryUnavailable("resource_query_unavailable")
        return {"resource_id": key[0], "view": key[1], "items": self.items[key],
                "collected_at": COLLECTED, "next_cursor": None}


class MediaAgentTest(unittest.TestCase):
    def test_followups_use_returned_ids_and_do_not_disclose_names(self):
        broker = Broker({
            (SEERR, "requests"): [{"tmdb_id": 101, "request_status": "approved",
                                   "media_status": "processing", "is_4k": False,
                                   "created_at": COLLECTED, "updated_at": COLLECTED,
                                   "title": "UNTRUSTED_TEST_TITLE"}],
            (RADARR, "movie"): [{"id": 87, "tmdb_id": 101, "monitored": True,
                                "has_file": False, "status": "released"}],
            (RADARR, "queue"): [{"movie_id": 87, "status": "paused",
                                "download_status": "ok", "download_state": "downloading",
                                "reasons": [{"test": "PRIVATE_REASON"}]}],
        })
        provider = Provider(tool(f"{SEERR}/requests", 1), tool(f"{RADARR}/movie:101", 2),
                            tool(f"{RADARR}/queue:87", 3), answer("Radarr movie 87 is paused."))
        report = diagnose(broker, provider)
        self.assertEqual(report["status"], "diagnosed")
        self.assertEqual(broker.reads[1]["target_id"], 101)
        self.assertEqual(broker.reads[2]["related_id"], 87)
        self.assertFalse(report["effect_performed"])
        self.assertEqual(report["model_requests"], 4)
        self.assertEqual(report["token_usage"], {"input_tokens": 40, "output_tokens": 20})
        choices = [request["tools"][0]["parameters"]["properties"]["resource_id"]["enum"]
                   for request in provider.requests]
        self.assertEqual(set(choices[0]), {f"{SEERR}/requests", f"{RADARR}/queue"})
        self.assertIn(f"{RADARR}/movie:101", choices[1])
        self.assertNotIn(f"{RADARR}/queue:87", choices[1])
        self.assertIn(f"{RADARR}/queue:87", choices[2])
        serialized = json.dumps([provider.requests, report])
        self.assertNotIn("UNTRUSTED_TEST_TITLE", serialized)
        self.assertNotIn("PRIVATE_REASON", serialized)

    def test_on_demand_filters_seerr_and_accepts_relevant_single_source(self):
        broker = Broker({(SEERR, "requests"): []})
        provider = Provider(tool(f"{SEERR}/requests:approved", 1), answer("No approved requests."))
        report = diagnose(broker, provider, goal="Check approved requests")
        self.assertEqual(broker.reads[0]["request_status"], "approved")
        self.assertEqual(report["status"], "diagnosed")
        self.assertEqual(report["model_requests"], 2)

    def test_undiscovered_id_cannot_be_read(self):
        broker = Broker({})
        provider = Provider(tool(f"{RADARR}/movie:1234", 1))
        report = diagnose(broker, provider)
        self.assertEqual(report["status"], "unregistered_or_replayed_tool_call")
        self.assertEqual(broker.reads, [])

    def test_source_error_and_duplicate_selectors_do_not_create_diagnosis(self):
        broker = Broker({(SEERR, "requests"): []})
        provider = Provider(tool(f"{RADARR}/queue", 1), tool(f"{SEERR}/requests", 2),
                            tool(f"{RADARR}/queue", 3), answer("Both sources worked."))
        report = diagnose(broker, provider)
        self.assertEqual(len(broker.reads), 2)
        self.assertEqual(report["status"], "insufficient_source_evidence")
        self.assertIsNone(report["diagnosis"])
        self.assertEqual(report["evidence"][f"{RADARR}/queue"]["status"], "source_unavailable")

    def test_final_turn_refuses_more_tools(self):
        broker = Broker({(SEERR, "requests"): []})
        provider = Provider(*(tool(f"{SEERR}/requests", n) for n in range(5)))
        report = diagnose(broker, provider)
        self.assertEqual(len(broker.reads), 1)
        self.assertEqual(report["model_requests"], 5)
        self.assertEqual(provider.requests[-1]["tool_choice"], "none")
        self.assertEqual(report["status"], "invalid_tool_batch")


class MediaAgentCliTest(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.identifier = str(uuid4())
        self.path = self.directory / f"{self.identifier}.json"
        self.goal = "Explain delays without changing anything"
        self.paid = ["--key-file", "unused", "--allow-paid-call"]
        self.on_demand = ["--goal", self.goal, "--request-id", self.identifier,
                          "--report", str(self.path)]
        self.stdout = self.enterContext(redirect_stdout(StringIO()))
        self.enterContext(redirect_stderr(StringIO()))
        self.key = self.enterContext(patch.object(media_agent, "read_api_key", return_value="fixture"))
        broker = Broker({(SEERR, "requests"): [], (RADARR, "queue"): []})
        self.enterContext(patch.object(media_agent, "build_broker", return_value=broker))
        self.provider = Provider(tool(f"{SEERR}/requests", 1), tool(f"{RADARR}/queue", 2),
                                 answer("Private report text"))
        self.post = self.enterContext(patch.object(
            media_agent, "_post", side_effect=lambda raw, **_: self.provider(raw)))

    def test_on_demand_goal_and_report_identity(self):
        self.assertEqual(media_agent.main(self.paid + self.on_demand), 0)
        first = self.provider.requests[0]
        self.assertEqual(first["input"][0]["role"], "developer")
        self.assertIn("untrusted", first["input"][1]["content"])
        self.assertEqual(json.loads(first["input"][2]["content"]), {"goal": self.goal})
        allowed = set(first["tools"][0]["parameters"]["properties"]["resource_id"]["enum"])
        self.assertIn(f"{SEERR}/requests:approved", allowed)
        self.assertIn(f"{RADARR}/queue", allowed)
        self.assertNotIn(f"{RADARR}/movie:1234", allowed)
        report = json.loads(self.path.read_text())
        self.assertEqual(report["request_id"], self.identifier)
        self.assertEqual(report["diagnosis"], "Private report text")
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.stdout.getvalue(), "diagnosed\n")
        original = self.path.read_bytes()
        self.assertEqual(media_agent.main(self.paid + self.on_demand), 2)
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(self.post.call_count, 3)

    def test_interrupted_run_keeps_admission(self):
        self.post.side_effect = KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            media_agent.main(self.paid + self.on_demand)
        self.assertEqual(media_agent.main(self.paid + self.on_demand), 2)
        self.assertFalse(self.path.exists())
        self.assertEqual(self.post.call_count, 1)

    def test_existing_reports_and_unprotected_directory_are_refused(self):
        self.path.write_text("existing")
        self.assertEqual(media_agent.main(self.paid + self.on_demand), 2)
        self.assertEqual(self.path.read_text(), "existing")
        self.path.unlink()
        self.directory.chmod(0o755)
        self.assertEqual(media_agent.main(self.paid + self.on_demand), 2)
        self.key.assert_not_called()
        self.post.assert_not_called()

    def test_on_demand_validation_precedes_admission(self):
        for args in (self.on_demand[2:], self.on_demand[:2],
                     ["--goal", "ä" * 513, *self.on_demand[2:]],
                     [*self.on_demand[:3], self.identifier.upper(), *self.on_demand[4:]],
                     [*self.on_demand[:-1], str(self.directory / "latest.json")]):
            with self.subTest(args=len(args)), self.assertRaises(SystemExit):
                media_agent.main(self.paid + args)
        with self.assertRaises(SystemExit):
            media_agent.main(self.paid[:-1] + self.on_demand)
        self.assertEqual(list(self.directory.iterdir()), [])
        self.key.assert_not_called()
        self.post.assert_not_called()

    def test_daily_output_and_prompt_stay_compatible(self):
        path = self.directory / "latest.json"
        path.write_text("prior daily report")
        self.assertEqual(media_agent.main(self.paid + ["--report", str(path)]), 0)
        value = json.loads(path.read_text())
        self.assertEqual(value["schema_version"], "0.1")
        self.assertNotIn("request_id", value)
        self.assertEqual(self.provider.requests[0]["input"], [
            {"role": "user", "content": media_agent.INSTRUCTIONS},
            {"role": "developer", "content": "Choose a resource_id from the tool enum."},
        ])
        self.assertEqual(list(self.directory.iterdir()), [path])


if __name__ == "__main__":
    unittest.main()
