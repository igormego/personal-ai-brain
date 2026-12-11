"""Offline-only minimal image context; never invokes Docker or touches a host.

Input: the two independently verified accepted runtime modules, not a checkout
update. Output: four control-only modules, manifest and a pinned-base Dockerfile.
"""
import argparse
import hashlib
import json
from pathlib import Path

BASE_IMAGE = "sha256:1ca7a20c4de75abe60c2d75037d943a960b438cf2a1c0829f6d501370541f538"
BASE_HASHES = {
    "control.py": "8e55357a7fe578878c981614cbbb0abb5b8c01424e9b959a312c5c3b9f5e8b8e",
    "control_worker.py": "8162440f72aed412ad96849eacbfad97b6ede732b2a4d7f3881416cedff45fff",
}
MODULES = ("control.py", "control_worker.py", "assistant_media_resources.py", "media_snapshot.py")
HOST_MODULES = ("__init__.py", "sonarr_snapshot_runner.py", "sonarr_overview.py",
                "assistant_media_resources.py", "media_snapshot.py")


def replace_once(text, old, new):
    if text.count(old) != 1:
        raise ValueError("candidate_baseline_mismatch")
    return text.replace(old, new, 1)


def without_media_agent_report(text):
    """Project the current registry back to the accepted legacy Media block."""
    if "media_agent_report_provider" not in text:
        return text
    replacements = (
        (", movie_request_provider=None,\n                   media_agent_report_provider=None):",
         ", movie_request_provider=None):"),
        ("""    if media_resource_provider is not None or media_agent_report_provider is not None:
        from .media_agent_report import RESOURCE_ID as report_id
        from .assistant_media_resources import (
            MediaResourceUnavailable, read_media_resource,
            validate_media_selector as validate_legacy_media_selector,
        )
""", """    if media_resource_provider is not None:
        from .assistant_media_resources import (
            MediaResourceUnavailable, read_media_resource, validate_media_selector,
        )
"""),
        ("""        legacy_resources = []
        if media_resource_provider is not None:
            legacy_resources = ["sonarr/overview", "movies/watchlist-overview"]
            visible_views = visible_views or ["items", "profiles"]
        report_resources = []
        if media_agent_report_provider is not None:
            report_resources = [report_id]
            visible_views.append("latest")
""", ""),
        ("""                if type(value) is dict and value.get("resource_id") == report_id:
                    if (media_agent_report_provider is not None
                            and value == {"resource_id": report_id, "view": "latest", "limit": 1}
                            and type(value["limit"]) is int):
                        return value.copy()
                    raise ValueError()
""", ""),
        ("""                if media_resource_provider is None:
                    raise ValueError()
                return validate_legacy_media_selector(value)
            except (MediaResourceUnavailable, ValueError, TypeError):
""", """                return validate_media_selector(value)
            except (MediaResourceUnavailable, ValueError):
"""),
        ("""                if arguments["resource_id"] == report_id:
                    return media_agent_report_provider()
""", ""),
        ("""                                            "enum": legacy_resources + list(visible_queries) + report_resources},
                            "view": {"type": "string", "enum": visible_views},
""", """                                            "enum": ["sonarr/overview", "movies/watchlist-overview"] +
                                                    list(visible_queries)},
                            "view": {"type": "string", "enum": visible_views or ["items", "profiles"]},
"""),
    )
    for current, accepted in replacements:
        text = replace_once(text, current, accepted)
    return text


def without_arr_worker(text):
    """Exclude the newer independent ARR read lane from the pinned Sonarr63 image.

    This restores the *exact* previously accepted worker source before the
    Sonarr63-only synthesis. The original immutable BASE_HASHES gate stays
    authoritative; no ARR code/credentials/owner guard enters that candidate.
    """
    if "media.stack_effect" in text:
        text = replace_once(text,
            '                                              "media.stack_read", "media.stack_effect",\n', "")
        text = replace_once(text,
            '("effect.execute", "media.request_movie", "media.stack_effect")',
            '("effect.execute", "media.request_movie")')
        text = text.replace('capability.id in ("media.request_movie", "media.stack_effect")',
                            'capability.id == "media.request_movie"')
        text = replace_once(text, '''    if os.environ.get("PAB_MEDIA_STACK_ENABLED") == "1":
        from .media_stack_runtime import register_control

        register_control(registry, allow_effects=os.environ.get("PAB_MEDIA_STACK_EFFECTS_ENABLED") == "1")
''', "")
    if "MEDIA_AGENT_REPORT_ID" in text:
        text = replace_once(text,
            "from personal_ai_brain.media_agent_report import RESOURCE_ID as MEDIA_AGENT_REPORT_ID, read_latest_report\n", "")
        text = replace_once(text, """
        media_agent_report_provider=(read_latest_report
                                     if os.environ.get("PAB_MEDIA_AGENT_REPORT_ENABLED") == "1"
                                     else None),""", "")
        text = replace_once(text,
            '("arr/radarr", "arr/sonarr", "arr/seerr",\n                                                               MEDIA_AGENT_REPORT_ID))',
            '("arr/radarr", "arr/sonarr", "arr/seerr"))')
        text = replace_once(text, "Owner-scoped reads are persistently disclosed in private\n"
                                 "                # Issues and the durable ledger.",
                                 "Title-level ARR inventory is persistently disclosed in private\n"
                                 "                # Issues + the durable ledger.")
    authorization = """                # Title-level ARR inventory is persistently disclosed in private
                # Issues + the durable ledger. requested_by is user-controlled
                # metadata, never proof of owner identity. Bind to GitHub's
                # authenticated issue author on every newly admitted request.
                if ((capability.id == "media.resource_read"
                        and arguments.get("resource_id") in ("arr/radarr", "arr/sonarr", "arr/seerr"))
                        or capability.id in ("homelab.resource_read", "effect.execute",
                                              "media.plan_movie", "media.request_movie",
                                              "work.submit", "work.status", "work.cancel")):
                    author = issue.get("user")
                    if (type(author) is not dict
                            or type(author.get("id")) is not int
                            or author["id"] != 55916200
                            or author.get("login") != "igormego"):
                        raise Rejected("owner_auth_required")
"""
    arr_injection_start = "        # ARR item/title disclosure is an independent, OFF-by-default"
    arr_injection_end = "\n    registry = build_registry("
    if text.count(authorization) != 1 or text.count(arr_injection_start) != 1:
        raise ValueError("candidate_baseline_mismatch")
    text = text.replace(authorization, "", 1)
    # The source-only effect lane is absent from the immutable Sonarr63
    # candidate. Never weaken its previously accepted BASE_HASHES.
    effect_import = "from personal_ai_brain.approved_effect import EffectDenied, EffectUncertain\n"
    if text.count(effect_import) != 1:
        raise ValueError("candidate_baseline_mismatch")
    text = text.replace(effect_import, "", 1)
    effect_call = '''                            elif capability.id in ("effect.execute", "media.request_movie"):
                                result = capability.handler(arguments, request_id=correlation)
'''
    if text.count(effect_call) != 1:
        raise ValueError("candidate_baseline_mismatch")
    text = text.replace(effect_call, "", 1)
    effect_errors = '''                    except EffectDenied:
                        record.update(status="capability_execution_failed", error="effect_denied")
                    except EffectUncertain:
                        record.update(status="capability_execution_failed", error="effect_outcome_uncertain_needs_review")
'''
    if text.count(effect_errors) != 1:
        raise ValueError("candidate_baseline_mismatch")
    text = text.replace(effect_errors, "", 1)
    # Strip #38's result classification when reproducing the old image.
    text = replace_once(text,
        '''                            error = ("effect_outcome_uncertain_needs_review"
                                     if capability.id == "media.request_movie"
                                     else "interrupted_execution_not_retried")
                            existing.update(status="capability_execution_failed",
                                            error=error,
''',
        '''                            existing.update(status="capability_execution_failed",
                                            error="interrupted_execution_not_retried",
''')
    text = replace_once(text, '''                        if capability.id == "media.request_movie":
                            record["error"] = existing.get("error")
''', "")
    text = replace_once(text,
        '''                        error = ("effect_outcome_uncertain_needs_review"
                                 if capability.id == "media.request_movie" else "execution_timeout")
                        record.update(status="capability_execution_failed", error=error)
''',
        '''                        record.update(status="capability_execution_failed", error="execution_timeout")
''')
    storage = ('    storage_file = (Path("/storage-audit/storage.json")\n'
               '                    if os.environ.get("PAB_HOST_STORAGE_ENABLED") == "1" else None)\n')
    if text.count(storage) != 1:
        raise ValueError("candidate_baseline_mismatch")
    text = text.replace(storage, "", 1)
    # The independent release/effect lane is not part of the historical image.
    effect_arg = '        approved_effect_provider=effect_provider,\n'
    if effect_arg in text:
        text = replace_once(text, effect_arg, '')
    text = replace_once(text,
        '        media_plan_provider=movie_plan_provider, movie_request_provider=movie_request_provider,\n',
        '')
    storage_arg = '        media_resource_provider=media_provider, host_storage_snapshot=storage_file,\n'
    if text.count(storage_arg) != 1:
        raise ValueError("candidate_baseline_mismatch")
    text = text.replace(storage_arg, '        media_resource_provider=media_provider,\n', 1)
    start = text.index(arr_injection_start)
    end = text.index(arr_injection_end, start)
    # The ARR splice was inserted after an existing blank line; remove
    # its trailing newline too so the accepted baseline is byte-identical.
    return text[:start] + text[end + 1:]


def sources(baseline, current):
    result = {}
    for name, expected in BASE_HASHES.items():
        raw = (baseline / name).read_bytes()
        if hashlib.sha256(raw).hexdigest() != expected:
            raise ValueError("candidate_baseline_mismatch")
        result[name] = raw.decode()
    control = without_media_agent_report((current / "control.py").read_text())
    start = control.index("    # Source-only opt-in:")
    end = control.index("    if media_plan_provider is not None:", start)
    result["control.py"] = replace_once(
        result["control.py"],
        "*, host_audit_snapshot: Path | None = None):",
        "*, host_audit_snapshot: Path | None = None, media_resource_provider=None):")
    result["control.py"] = replace_once(result["control.py"],
        "    if work_client is not None:\n", control[start:end] + "    if work_client is not None:\n")
    worker = without_arr_worker((current / "control_worker.py").read_text())
    start = worker.index("    # Explicitly opted-in, fixed, read-only mount.")
    end = worker.index("    def pulse():", start)
    result["control_worker.py"] = replace_once(result["control_worker.py"],
        '    registry = build_registry(Path("/core-state"), lambda: RunReader(core_token),\n'
        '                              redactor, Client(), host_audit_snapshot=audit_file)\n',
        worker[start:end])
    for name in MODULES[2:]:
        result[name] = (current / name).read_text()
    if "media.plan_movie" in result["control.py"]:
        raise ValueError("unrelated_capability")
    for text in result.values():
        compile(text, "candidate", "exec")
    return result


def prepare(baseline, current, output):
    files = sources(baseline, current)
    output.mkdir(mode=0o700)  # Never overwrite an earlier candidate/evidence.
    for name, text in files.items():
        (output / name).write_text(text, encoding="utf-8", newline="\n")
    dockerfile = f"FROM {BASE_IMAGE}\nCOPY --chown=0:0 --chmod=0644 " + " ".join(MODULES)
    dockerfile += " /usr/local/lib/python3.14/site-packages/personal_ai_brain/\n"
    (output / "Dockerfile").write_text(dockerfile, encoding="utf-8", newline="\n")
    manifest = {"base_image": BASE_IMAGE, "base_modules": BASE_HASHES,
                "candidate_image": None,
                "files": {name: hashlib.sha256((output / name).read_bytes()).hexdigest()
                          for name in (*MODULES, "Dockerfile")}}
    (output / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    return manifest


def prepare_host(current, entrypoint, output):
    output.mkdir(mode=0o700)
    package = output / "lib/personal_ai_brain"
    package.mkdir(parents=True)
    for name in HOST_MODULES:
        (package / name).write_text((current / name).read_text(), encoding="utf-8", newline="\n")
    (output / "run.py").write_text(entrypoint.read_text(), encoding="utf-8", newline="\n")
    paths = [output / "run.py", *(package / name for name in HOST_MODULES)]
    manifest = {p.relative_to(output).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest() for p in paths}
    (output / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    return manifest


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--baseline", type=Path, required=True)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--runner-output", type=Path)
    args = parser.parse_args()
    prepare(args.baseline, args.source, args.output)
    if args.runner_output:
        prepare_host(args.source, Path(__file__).resolve().parents[1] / "ops/sonarr63/run.py", args.runner_output)
