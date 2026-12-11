from collections import deque
import json
import unittest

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


if __name__ == "__main__":
    unittest.main()
