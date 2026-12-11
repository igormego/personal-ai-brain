import unittest
from unittest.mock import Mock, call

from personal_ai_brain.approved_effect import EffectDenied, EffectUncertain
from personal_ai_brain.media_stack import MediaStackAdapter, validate_effect, validate_read


HASH = "a" * 40
JOB = "SABnzbd_nzo_abc_1234"


def effect(service, operation, value, target_id=7):
    return dict(service=service, operation=operation, target_id=target_id, value=value)


def read(service, view, limit=1, **kwargs):
    return dict(service=service, view=view, limit=limit, **kwargs)


def arr_item(monitored=False, profile=2):
    return dict(id=7, monitored=monitored, qualityProfileId=profile,
                path="/private", title="private")


def sab_page(view, *rows):
    return {view: {"slots": list(rows)}}


def plex_page(field, *rows):
    return {"MediaContainer": {"size": len(rows), field: list(rows)}}


class MediaStackTests(unittest.TestCase):
    def setUp(self):
        self.request = Mock()
        self.adapter = MediaStackAdapter(self.request)

    def test_strict_argument_allowlist(self):
        valid = effect("sonarr", "set_monitored", False)
        self.assertEqual(validate_effect(valid), valid)
        self.assertIsNot(validate_effect(valid), valid)
        for args in (
            dict(valid, value=0), dict(valid, target_id=True), dict(valid, target_id="7"),
            dict(valid, target_id=0), dict(valid, method="PUT"),
            effect("radarr", "set_quality_profile", True),
            effect("radarr", "set_quality_profile", -1),
            effect("prowlarr", "test", False),
            effect("plex", "refresh", 1),
            effect("plex", "refresh", True, "7/refresh"),
            effect("sabnzbd", "set_paused", True, JOB + "&value=all"),
            effect("sabnzbd", "set_paused", True, "all"),
            effect("qbittorrent", "set_stopped", True, "all"),
            effect("qbittorrent", "set_stopped", True, HASH + "|" + HASH),
            effect("qbittorrent", "set_stopped", True, HASH.upper()),
            effect("qbittorrent", "delete", True, HASH),
            effect("seerr", "request", True),
            effect("maintainerr", "configure", True),
        ):
            with self.subTest(args=args), self.assertRaises(EffectDenied):
                self.adapter.apply(args, {})
        for args in (
            read("sonarr", "series"), read("sonarr", "items", target_id=7),
            read("plex", "metadata", target_id="7"),
            read("plex", "sessions", limit=True), read("plex", "sessions", limit=0),
            read("sabnzbd", "history", limit=7), read("sabnzbd", "search"),
            read("prowlarr", "health", query={}), read([], "items"),
        ):
            with self.subTest(args=args), self.assertRaises(EffectDenied):
                self.adapter.read(args)
        self.assertEqual(validate_read(read("qbittorrent", "torrent", target_id="b" * 64))["limit"], 1)
        self.request.assert_not_called()

    def test_arr_editor_only_writes_one_field_and_one_id(self):
        for service, resource, ids, operation, field, before, after in (
            ("sonarr", "series", "seriesIds", "set_monitored", "monitored",
             arr_item(), arr_item(monitored=True)),
            ("radarr", "movie", "movieIds", "set_quality_profile", "qualityProfileId",
             arr_item(), arr_item(profile=3)),
        ):
            with self.subTest(service=service):
                self.request.reset_mock()
                profile = [dict(id=3, name="private")] if service == "radarr" else []
                self.request.side_effect = [before, *profile, before, None, after]
                args = effect(service, operation, after[field])
                expected = self.adapter.prestate(args)
                self.assertEqual(expected, {"target_id": 7, field: before[field]})
                self.assertEqual(self.adapter.apply(args, expected), {
                    "status": "verified", "target_id": 7,
                    "readback": {"target_id": 7, field: after[field]},
                })
                get_item = call(service, "GET", f"/api/v3/{resource}/7")
                profile_call = [call(service, "GET", "/api/v3/qualityprofile/3")] if profile else []
                self.assertEqual(self.request.call_args_list, [
                    get_item, *profile_call, get_item,
                    call(service, "PUT", f"/api/v3/{resource}/editor",
                         body={ids: [7], field: after[field]}),
                    get_item,
                ])

    def test_precondition_denials_perform_no_write(self):
        args = effect("sonarr", "set_monitored", True)
        for response, expected in (
            (arr_item(monitored=True), {"target_id": 7, "monitored": False}),
            (arr_item(), {"target_id": 7, "monitored": 0}),
            (arr_item(monitored=True), {"target_id": 7, "monitored": True}),
            (dict(arr_item(), id=8), {"target_id": 7, "monitored": False}),
            (RuntimeError("private"), {"target_id": 7, "monitored": False}),
        ):
            self.request.reset_mock()
            self.request.side_effect = [response]
            with self.assertRaisesRegex(EffectDenied, "^effect_denied$"):
                self.adapter.apply(args, expected)
            self.request.assert_called_once_with("sonarr", "GET", "/api/v3/series/7")

        self.request.reset_mock()
        self.request.side_effect = [{"id": 4}]
        with self.assertRaises(EffectDenied):
            self.adapter.apply(effect("radarr", "set_quality_profile", 3),
                               {"target_id": 7, "qualityProfileId": 2})
        self.request.assert_called_once_with("radarr", "GET", "/api/v3/qualityprofile/3")

    def test_post_attempt_errors_and_readback_mismatch_are_uncertain(self):
        args = effect("sonarr", "set_monitored", True)
        for results, calls in (
            ([arr_item(), RuntimeError("private")], 2),
            ([arr_item(), None, RuntimeError("private")], 3),
            ([arr_item(), None, arr_item()], 3),
        ):
            self.request.reset_mock()
            self.request.side_effect = results
            with self.assertRaisesRegex(EffectUncertain, "^effect_outcome_uncertain$"):
                self.adapter.apply(args, {"target_id": 7, "monitored": False})
            self.assertEqual(self.request.call_count, calls)
            self.assertEqual([entry.args[1] for entry in self.request.call_args_list].count("PUT"), 1)

    def test_prowlarr_test_passes_only_the_fresh_provider_and_checks_identity(self):
        old = {"id": 7, "fields": [{"value": "old-private"}]}
        current = {"id": 7, "fields": [{"value": "current-private"}]}
        get = call("prowlarr", "GET", "/api/v1/indexer/7")
        args = effect("prowlarr", "test", True)
        self.request.side_effect = [old, current, {}, current]
        expected = self.adapter.prestate(args)
        self.assertEqual(expected, {"target_id": 7})
        self.assertEqual(self.adapter.apply(args, expected), {
            "status": "acknowledged", "target_id": 7, "readback": {"target_id": 7},
        })
        self.assertEqual(self.request.call_args_list, [
            get, get, call("prowlarr", "POST", "/api/v1/indexer/test", body=current), get,
        ])
        self.request.reset_mock()
        self.request.side_effect = [current, {"error": "private"}]
        with self.assertRaises(EffectUncertain):
            self.adapter.apply(args, expected)
        self.assertEqual(self.request.call_count, 2)

    def test_sab_looks_up_exact_job_in_bounded_pages_and_verifies_pause_resume(self):
        before = {"nzo_id": JOB, "status": "Downloading", "filename": "private"}
        after = dict(before, status="Paused")
        preceding = [{"nzo_id": f"SABnzbd_nzo_{i:08d}", "status": "Queued"} for i in range(6)]
        page = sab_page("queue", *preceding)
        get = lambda start: call("sabnzbd", "GET", "/api", query={
            "mode": "queue", "output": "json", "start": start, "limit": 6,
        })
        for value, initial, final in ((True, before, after), (False, after, before)):
            self.request.reset_mock()
            self.request.side_effect = [
                page, sab_page("queue", initial), {"status": True}, page, sab_page("queue", final),
            ]
            self.assertEqual(self.adapter.apply(effect("sabnzbd", "set_paused", value, JOB),
                                               {"target_id": JOB, "paused": not value}), {
                "status": "verified", "target_id": JOB, "readback": {"target_id": JOB, "paused": value},
            })
            self.assertEqual(self.request.call_args_list, [
                get(0), get(6), call("sabnzbd", "GET", "/api", query={
                    "mode": "queue", "name": "pause" if value else "resume",
                    "output": "json", "value": JOB,
                }), get(0), get(6),
            ])

        self.request.reset_mock()
        self.request.side_effect = [page] * 6
        with self.assertRaises(EffectDenied):
            self.adapter.prestate(effect("sabnzbd", "set_paused", True, JOB))
        self.assertEqual(self.request.call_args_list, [get(start) for start in range(0, 36, 6)])

        self.request.reset_mock()
        self.request.side_effect = [sab_page("queue", before), {"status": False, "error": "private"}]
        with self.assertRaises(EffectUncertain):
            self.adapter.apply(effect("sabnzbd", "set_paused", True, JOB),
                               {"target_id": JOB, "paused": False})
        self.assertEqual(self.request.call_count, 2)

    def test_qbittorrent_exact_stop_start_and_ambiguous_state(self):
        get = call("qbittorrent", "GET", "/api/v2/torrents/info", query={"hashes": HASH})
        for stopped, before, after in (
            (True, "uploading", "stoppedUP"), (False, "stoppedDL", "queuedDL"),
            (True, "downloading", "checkingDL"),
        ):
            self.request.reset_mock()
            self.request.side_effect = [
                [{"hash": HASH, "state": before}], None, [{"hash": HASH, "state": after}],
            ]
            args = effect("qbittorrent", "set_stopped", stopped, HASH)
            expected = {"target_id": HASH, "stopped": not stopped}
            if after == "checkingDL":
                with self.assertRaises(EffectUncertain):
                    self.adapter.apply(args, expected)
            else:
                self.assertEqual(self.adapter.apply(args, expected)["readback"],
                                 {"target_id": HASH, "stopped": stopped})
            action = "stop" if stopped else "start"
            self.assertEqual(self.request.call_args_list, [
                get, call("qbittorrent", "POST", f"/api/v2/torrents/{action}", form={"hashes": HASH}), get,
            ])

        self.request.reset_mock()
        self.request.side_effect = [[{"hash": "b" * 40, "state": "uploading"}]]
        with self.assertRaises(EffectDenied):
            self.adapter.prestate(effect("qbittorrent", "set_stopped", True, HASH))
        self.assertEqual(self.request.call_args_list, [get])

    def test_plex_refresh_checks_identity_and_acknowledgement(self):
        metadata = plex_page("Metadata", {"ratingKey": "7", "title": "private"})
        get = call("plex", "GET", "/library/metadata/7")
        self.request.side_effect = [metadata, metadata, None, metadata]
        args = effect("plex", "refresh", True)
        expected = self.adapter.prestate(args)
        self.assertEqual(self.adapter.apply(args, expected), {
            "status": "acknowledged", "target_id": 7, "readback": {"target_id": 7},
        })
        self.assertEqual(self.request.call_args_list, [
            get, get, call("plex", "PUT", "/library/metadata/7/refresh"), get,
        ])
        self.request.reset_mock()
        self.request.side_effect = [metadata, None, plex_page("Metadata", {"ratingKey": "8"})]
        with self.assertRaises(EffectUncertain):
            self.adapter.apply(args, expected)
        self.assertEqual(self.request.call_count, 3)

    def test_read_views_project_only_allowlisted_data(self):
        cases = [
            (read("sonarr", "items"), [arr_item(), arr_item()],
             call("sonarr", "GET", "/api/v3/series"),
             [{"target_id": 7, "monitored": False, "qualityProfileId": 2}]),
            (read("radarr", "movie", target_id=7), arr_item(),
             call("radarr", "GET", "/api/v3/movie/7"),
             [{"target_id": 7, "monitored": False, "qualityProfileId": 2}]),
            (read("radarr", "profiles"), [{"id": 2, "name": "private"}],
             call("radarr", "GET", "/api/v3/qualityprofile"), [{"target_id": 2}]),
            (read("prowlarr", "indexer", target_id=7), {"id": 7, "fields": ["private"]},
             call("prowlarr", "GET", "/api/v1/indexer/7"), [{"target_id": 7}]),
            (read("prowlarr", "indexers"), [{"id": 7, "fields": ["private"]}],
             call("prowlarr", "GET", "/api/v1/indexer"), [{"target_id": 7}]),
            (read("prowlarr", "indexer_status"), [{"indexerId": 7, "source": "private"}],
             call("prowlarr", "GET", "/api/v1/indexerstatus"), [{"target_id": 7}]),
            (read("prowlarr", "applications"), [{"id": 7, "fields": ["private"]}],
             call("prowlarr", "GET", "/api/v1/applications"), [{"target_id": 7}]),
            (read("prowlarr", "health"), [{"type": "warning", "message": "private"}],
             call("prowlarr", "GET", "/api/v1/health"), [{"severity": "warning"}]),
            (read("sabnzbd", "queue"), sab_page("queue", {"nzo_id": JOB, "status": "private"}),
             call("sabnzbd", "GET", "/api", query={"mode": "queue", "start": 0, "limit": 1, "output": "json"}),
             [{"target_id": JOB, "state": "unknown"}]),
            (read("sabnzbd", "history"), sab_page("history", {"nzo_id": JOB, "status": "Completed"}),
             call("sabnzbd", "GET", "/api", query={"mode": "history", "start": 0, "limit": 1, "output": "json"}),
             [{"target_id": JOB, "state": "Completed"}]),
            (read("qbittorrent", "torrents"), [{"hash": HASH, "state": "stoppedUP", "tracker": "private"}],
             call("qbittorrent", "GET", "/api/v2/torrents/info", query={"limit": 1}),
             [{"target_id": HASH, "state": "stoppedUP"}]),
            (read("plex", "sections"), plex_page("Directory", {"key": "7", "Location": ["private"]}),
             call("plex", "GET", "/library/sections"), [{"target_id": 7}]),
            (read("plex", "sessions"), plex_page("Metadata", {"User": {"title": "private"}}, {}),
             call("plex", "GET", "/status/sessions"), [{"session_count": 2}]),
        ]
        for args, response, request, items in cases:
            with self.subTest(args=args):
                self.request.reset_mock()
                self.request.return_value = response
                self.assertEqual(self.adapter.read(args), {
                    "service": args["service"], "view": args["view"], "items": items,
                })
                self.assertEqual(self.request.call_args_list, [request])

    def test_plex_section_items_checks_section_and_sets_container_size(self):
        args = read("plex", "section_items", target_id=7)
        self.request.side_effect = [
            plex_page("Directory", {"key": "7"}), plex_page("Metadata", {"ratingKey": "3"}, {"ratingKey": "4"}),
        ]
        self.assertEqual(self.adapter.read(args)["items"], [{"target_id": 3}])
        self.assertEqual(self.request.call_args_list, [
            call("plex", "GET", "/library/sections"),
            call("plex", "GET", "/library/sections/7/all",
                 query={"X-Plex-Container-Start": 0, "X-Plex-Container-Size": 1}),
        ])


class DiagnosticViewsTests(unittest.TestCase):
    def test_plex_checks_exact_parts_without_disclosing_paths(self):
        request = Mock(return_value=plex_page("Metadata", {
            "ratingKey": "7", "title": "PRIVATE_TITLE", "Media": [{
                "id": "8", "width": 1920, "videoCodec": "h264", "Part": [
                    {"id": 9, "exists": "0", "accessible": "0", "file": "/PRIVATE_PATH"},
                    {"id": 10, "exists": 1, "accessible": 1},
                    {"id": 11, "exists": True, "accessible": False},
                    {"id": 12, "accessible": False},
                    {"id": 13},
                ],
            }],
        }))
        result = MediaStackAdapter(request).read(read("plex", "versions", 4, target_id=7))
        request.assert_called_once_with("plex", "GET", "/library/metadata/7", query={"checkFiles": 1})
        version, = result["items"][0]["versions"]
        self.assertEqual((version["target_id"], version["width"]), (8, 1920))
        self.assertEqual([p["availability"] for p in version["parts"]],
                         ["missing", "accessible", "unknown", "unknown"])
        self.assertTrue(version["more_parts"])
        self.assertNotIn("PRIVATE", repr(result))

    def test_radarr_current_file_quality_constraints_and_sanitized_history(self):
        request = Mock(side_effect=[
            dict(arr_item(), hasFile=True, movieFileId=30, runtime=120),
            {"id": 2, "name": "PRIVATE_PROFILE", "cutoff": 7, "minFormatScore": 100,
             "items": [{"quality": {"id": 7}, "allowed": False}],
             "formatItems": [{"format": n, "score": 0} for n in range(1, 50)]
                            + [{"format": 55, "score": -200, "name": "PRIVATE_FORMAT"}]},
            {"id": 30, "movieId": 7, "path": "/PRIVATE_PATH", "customFormatScore": -20,
             "quality": {"quality": {"id": 7, "source": "bluray", "resolution": 1080}},
             "mediaInfo": {"runTime": "02:00:01.5", "videoCodec": "PRIVATE_CODEC"},
             "languages": [{"id": 1, "name": "PRIVATE_LANGUAGE"}]},
            [{"movieId": 7, "eventType": "grabbed", "customFormatScore": 120,
              "sourceTitle": "PRIVATE_RELEASE"},
             {"movieId": 7, "eventType": "PRIVATE_EVENT", "customFormatScore": "PRIVATE_SCORE"}],
        ])
        result = MediaStackAdapter(request).read(read("radarr", "selection", 2, target_id=7))
        selection, = result["items"]
        self.assertEqual(selection["movie_file_id"], 30)
        self.assertEqual(selection["file"]["run_time_seconds"], 7201)
        self.assertEqual(selection["file"]["language_ids"], [1])
        self.assertEqual(selection["file"]["format_score"], -20)
        profile = selection["profile"]
        self.assertEqual(profile["cutoff_id"], 7)
        self.assertEqual(profile["min_format_score"], 100)
        self.assertEqual(profile["qualities_low_to_high"], [["quality", 7, False]])
        self.assertEqual(profile["format_scores"], [{"format_id": 55, "score": -200}])
        self.assertEqual(selection["history"], [
            {"event": "grabbed", "format_score": 120}, {"event": "unknown", "format_score": None},
        ])
        self.assertNotIn("PRIVATE", repr(result))
        self.assertEqual(request.call_args_list, [
            call("radarr", "GET", "/api/v3/movie/7"),
            call("radarr", "GET", "/api/v3/qualityprofile/2"),
            call("radarr", "GET", "/api/v3/moviefile/30"),
            call("radarr", "GET", "/api/v3/history/movie", query={"movieId": 7}),
        ])

    def test_large_diagnostic_responses_fit_existing_socket(self):
        import json
        from personal_ai_brain.host_effect_socket import MAX_RESPONSE

        max_id = 2147483647
        max_value = 2**53 - 1
        part = dict(id=max_id, size=max_value, duration=max_value, exists=True, accessible=True)
        version = dict(id=max_id, width=max_value, height=max_value, bitrate=max_value,
                       duration=max_value, audioChannels=max_value, Part=[part] * 30)
        live = plex_page("Metadata", {"ratingKey": "7", "Media": [version] * 30})
        quality = dict(id=max_id, allowed=False, items=[
            dict(quality=dict(id=max_id, resolution=2160), allowed=False) for _ in range(40)
        ])
        profile = dict(id=2, cutoff=max_id, upgradeAllowed=False, minFormatScore=100,
                       cutoffFormatScore=max_id, minUpgradeFormatScore=max_id, items=[quality] * 50,
                       formatItems=[dict(format=max_id, score=-max_id)] * 60, language=dict(id=-2))
        file = dict(id=max_id, movieId=7, size=max_value, customFormatScore=max_id,
                    quality=dict(quality=dict(id=max_id, resolution=2160, source="bluray")),
                    languages=[dict(id=max_id)] * 30, mediaInfo={
                        "runTime": "12:01:32.5", "videoBitrate": max_value, "audioBitrate": max_value,
                        "videoCodec": "MPEG-2", "audioCodec": "TrueHD Atmos", "audioChannels": 7.1,
                        "videoDynamicRangeType": "DV HDR10Plus",
                    })
        history = [dict(movieId=7, eventType="downloadFolderImported", customFormatScore=-max_id)] * 30
        for service, view, responses in (
            ("plex", "versions", [live]),
            ("radarr", "selection", [dict(arr_item(), hasFile=True, movieFileId=max_id, runtime=max_value),
                                     profile, file, history]),
        ):
            with self.subTest(service=service):
                value = MediaStackAdapter(Mock(side_effect=responses)).read(read(service, view, 6, target_id=7))
                envelope = json.dumps({"status": "ok", "result": value}, separators=(",", ":")).encode()
                self.assertLess(len(envelope), MAX_RESPONSE - 128)

    def test_wrong_primary_identity_fails_closed_before_following(self):
        for service, view, response in (
            ("plex", "versions", plex_page("Metadata", {"ratingKey": "8"})),
            ("radarr", "selection", dict(arr_item(), id=8, hasFile=True, movieFileId=30)),
        ):
            with self.subTest(service=service):
                request = Mock(return_value=response)
                with self.assertRaises(EffectDenied):
                    MediaStackAdapter(request).read(read(service, view, target_id=7))
                self.assertEqual(request.call_count, 1)

    def test_wrong_related_identities_leave_evidence_unavailable(self):
        request = Mock(side_effect=[
            dict(arr_item(), hasFile=True, movieFileId=30),
            {"id": 3},
            {"id": 30, "movieId": 9},
            [{"movieId": 9, "eventType": "grabbed", "customFormatScore": 120}],
        ])
        selection, = MediaStackAdapter(request).read(read("radarr", "selection", target_id=7))["items"]
        for field in ("file", "profile", "history", "more_history"):
            self.assertIsNone(selection[field])


if __name__ == "__main__":
    unittest.main()
