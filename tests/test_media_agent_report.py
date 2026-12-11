import copy
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from personal_ai_brain import media_agent_report as report
from personal_ai_brain.control import Redactor, Rejected, build_registry
from personal_ai_brain.control_worker import Worker
from personal_ai_brain.github_issues import TITLE
from personal_ai_brain.media_agent import RADARR, SEERR, diagnose
from test_media_agent import Broker, COLLECTED, Provider, answer, tool

FINISHED = datetime.fromisoformat(COLLECTED) + timedelta(seconds=10)
NOW = FINISHED + timedelta(hours=4)
SELECTOR = {"resource_id": report.RESOURCE_ID, "view": "latest", "limit": 1}


def daily_report():
    broker = Broker({
        (SEERR, "requests"): [{"tmdb_id": 71329, "request_status": "approved",
                               "media_status": "processing", "is_4k": False,
                               "created_at": COLLECTED, "updated_at": COLLECTED}],
        (RADARR, "movie"): [{"id": 74861, "tmdb_id": 71329, "monitored": True,
                            "has_file": False, "status": "released"}],
        (RADARR, "queue"): [{"movie_id": 74861, "status": "paused",
                            "download_status": "ok", "download_state": "downloading"}],
    })
    provider = Provider(tool(f"{SEERR}/requests", 1), tool(f"{RADARR}/movie:71329", 2),
                        tool(f"{RADARR}/queue:74861", 3), answer("PRIVATE /path title 71329"))
    return dict(diagnose(broker, provider), finished_at=FINISHED.isoformat())


class ReportTest(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(directory) / "latest.json"
        self.enterContext(patch.object(report, "REPORT_PATH", self.path))

    def test_existing_daily_report_is_summarized_without_identifiers(self):
        self.path.write_text(json.dumps(daily_report(), sort_keys=True))
        result = report.read_latest_report(now=NOW)
        self.assertEqual(result["status"], "available")
        self.assertEqual(result["report_age_seconds"], 14400)
        self.assertEqual(result["run_status"], "diagnosed")
        self.assertEqual(result["token_usage"], {"input_tokens": 40, "output_tokens": 20})
        self.assertFalse(result["effect_performed"])
        self.assertEqual(result["generated_at"], FINISHED.isoformat())
        self.assertTrue(all(tool["fresh_at_run_completion"] for tool in result["tool_choices"]))
        self.assertEqual(result["observations"]["matched_movies_without_file_with_paused_queue_entry"], 1)
        for private in ("71329", "74861", "PRIVATE", "/path", "title"):
            self.assertNotIn(private, json.dumps(result))

    def test_independent_source_freshness_and_unrelated_queue_entry(self):
        value = daily_report()
        queue = value["evidence"].pop(f"{RADARR}/queue:74861")
        queue["items"][0]["movie_id"] = 99999
        value["evidence"][f"{RADARR}/queue"] = queue
        self.path.write_text(json.dumps(value))
        result = report.read_latest_report(now=NOW)
        self.assertEqual(result["observations"]["matched_movies_without_file_with_paused_queue_entry"], 0)
        value["evidence"][f"{SEERR}/requests"]["collected_at"] = (
            FINISHED - timedelta(minutes=3)).isoformat()
        self.path.write_text(json.dumps(value))
        result = report.read_latest_report(now=NOW)
        self.assertEqual(result["status"], "available")
        self.assertFalse(result["tool_choices"][0]["fresh_at_run_completion"])
        self.assertEqual(result["observations"]["requested_movies_matched_in_radarr"], 0)

    def test_stale_is_explicit(self):
        self.path.write_text(json.dumps(daily_report()))
        result = report.read_latest_report(now=FINISHED + timedelta(hours=26, seconds=1))
        self.assertEqual(result["status"], "stale")
        self.assertEqual(result["report_age_seconds"], 93601)
        self.assertNotIn("observations", result)

    def test_absent_symlink_malformed_and_oversized(self):
        self.assertEqual(report.read_latest_report(now=NOW)["status"], "unavailable")
        target = self.path.with_name("private.json")
        target.write_text(json.dumps(daily_report()))
        self.path.symlink_to(target)
        self.assertEqual(report.read_latest_report(now=NOW)["status"], "unavailable")
        self.path.unlink()
        for malformed in ("{", "[]", '{"status": 1, "status": 2}', " " * (report.MAX_BYTES + 1)):
            with self.subTest(length=len(malformed)):
                self.path.write_text(malformed)
                self.assertEqual(report.read_latest_report(now=NOW)["status"], "unavailable")

    def test_invalid_shapes_types_and_timestamps(self):
        valid = daily_report()
        for key, invalid in (("finished_at", "yesterday"), ("finished_at", "2026-12-11T12:00:00"),
                             ("finished_at", (NOW + timedelta(seconds=1)).isoformat()),
                             ("status", "PRIVATE"), ("diagnosis", {}), ("model_requests", True),
                             ("token_usage", {"input_tokens": 800000, "output_tokens": 0}),
                             ("effect_performed", 0), ("evidence", [])):
            with self.subTest(key=key):
                self.path.write_text(json.dumps(dict(valid, **{key: invalid})))
                self.assertEqual(report.read_latest_report(now=NOW)["status"], "unavailable")
        value = copy.deepcopy(valid)
        value["evidence"][f"{RADARR}/queue:74861"]["items"][0]["status"] = "PRIVATE"
        self.path.write_text(json.dumps(value))
        self.assertEqual(report.read_latest_report(now=NOW)["status"], "unavailable")


class ControlReportTest(unittest.TestCase):
    def test_exact_opt_in_and_authenticated_issue_owner(self):
        redactor = Redactor(())
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory)
            base = build_registry(state, None, redactor)
            with self.assertRaises(Rejected):
                base.resolve("media.resource_read", SELECTOR)
            calls = []

            def read_report():
                calls.append(True)
                return {"status": "available"}

            registry = build_registry(state, None, redactor, media_agent_report_provider=read_report)
            for bad in (dict(SELECTOR, limit=True), dict(SELECTOR, view="items"),
                        dict(SELECTOR, path="/any"), {"resource_id": report.RESOURCE_ID}):
                with self.assertRaises(Rejected):
                    registry.resolve("media.resource_read", bad)

            class Transport:
                def get_issue(self, number):
                    return {"number": number, "state": "open", "title": TITLE,
                            "user": {"id": 55916200 if number == 2 else 1, "login": "igormego"},
                            "body": json.dumps({"schema_version": "0.1", "request_id": str(uuid4()),
                                                "capability": "media.resource_read",
                                                "requested_at": datetime.now(timezone.utc).isoformat(),
                                                "requested_by": "igormego", "arguments": SELECTOR})}

                def post_result(self, number, result):
                    results.append(result)

                def close_issue(self, number):
                    pass

            results = []
            worker = Worker(state, Transport(), registry, redactor)
            worker.process({"number": 1})
            worker.process({"number": 2})
            self.assertEqual(results[0]["error"], "owner_auth_required")
            self.assertEqual(results[1]["result"], {"status": "available"})
            self.assertEqual(calls, [True])
