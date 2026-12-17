"""Execution-aware recovery for a terminal monitor that provably never sent.

No clock-based expiry, scheduler pause attestation, game allowlist or Discord API.
This module only produces evidence. The Git writer must separately CAS the exact
reviewed state/head and preserve every receipt before removing a hold.
"""
from __future__ import annotations

import base64
import json
import re
from dataclasses import dataclass
from urllib.error import URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener

# Reviewed predecessor workflows have the same pre-live no-send boundary. Never
# infer compatibility from a filename, step-name prefix or an unknown revision.
_PREVIOUS_PROTOCOLS = frozenset({
    "98da612cc399550f7665b901538cc5f37d60c80814ff7be6a3fedca6902a6c55",  # predecessor with retired kit routes; same pre-live no-send boundary
    "fcb182ced1c2117f74f7ec46bf96821c351cce607327c391d6ea39cdfee0b39f",
    "925dad1bce137aaf943dbb66b3483659b6bd7d1f7b917d425bffc20f0d389774",
})
_TERMINAL_FAILURES = frozenset({"failure", "cancelled", "timed_out"})
_MAX_RESPONSE = 1024 * 1024


@dataclass(frozen=True)
class NoSendProof:
    repository: str
    branch: str
    token: str
    expected_head: str
    protocol: str


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # Never forward the Actions credential to a redirect target.


def _unique_object(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("duplicate evidence key")
        value[key] = item
    return value


def _read_json(path, token):
    request = Request("https://api.github.com/" + path, headers={
        "Authorization": "Bearer " + token,
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    })
    with build_opener(_NoRedirect()).open(request, timeout=8) as response:
        body = response.read(_MAX_RESPONSE + 1)
    if len(body) > _MAX_RESPONSE:
        raise ValueError("evidence response too large")
    return json.loads(body, object_pairs_hook=_unique_object)


def prove_no_send(repository, branch, token, expected_head, api_token, *, read_json=None):
    """Return proof only for an exact, terminal, recognized no-send attempt.

    Reads are bounded (three responses, 1 MiB each, 8-second I/O timeout); unavailable, incomplete,
    mismatched or unrecognized evidence never permits a write. No raw remote
    exception, credential or response is logged or stored in the proof.
    """
    if (not isinstance(repository, str)
            or not re.fullmatch(r"[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}", repository)
            or any(part in (".", "..") for part in repository.split("/"))
            or branch != "main" or not isinstance(token, str)
            or not re.fullmatch(r"[0-9]{1,32}:[0-9]{1,10}", token)
            or not isinstance(expected_head, str) or not re.fullmatch(r"[a-f0-9]{40}", expected_head)
            or not isinstance(api_token, str) or not api_token):
        return None
    read = _read_json if read_json is None else read_json
    run_id, attempt = token.split(":")
    prefix = f"repos/{repository}/"
    attempt_path = f"actions/runs/{run_id}/attempts/{attempt}"
    try:
        from .candidate_news_recovery import SHARED_MONITOR_PROTOCOL_SHA256, _shared_monitor_protocol

        run = read(prefix + attempt_path, api_token)
        if (not isinstance(run, dict) or type(run.get("id")) is not int or str(run["id"]) != run_id
                or type(run.get("run_attempt")) is not int or str(run["run_attempt"]) != attempt
                or run.get("status") != "completed" or run.get("conclusion") not in _TERMINAL_FAILURES
                or run.get("event") not in ("workflow_dispatch", "schedule")
                or run.get("path") != ".github/workflows/game_express.yml"
                or run.get("head_branch") != branch
                or not isinstance(run.get("repository"), dict)
                or run["repository"].get("full_name", "").lower() != repository.lower()
                or not isinstance(run.get("head_sha"), str)
                or not re.fullmatch(r"[a-f0-9]{40}", run["head_sha"])):
            return None
        content = read(prefix + "contents/.github/workflows/game_express.yml?ref=" + run["head_sha"], api_token)
        if not isinstance(content, dict) or content.get("encoding") != "base64":
            return None
        workflow = base64.b64decode("".join(content["content"].split()), validate=True).decode("utf-8")
        protocol = _shared_monitor_protocol(workflow)
        if protocol not in _PREVIOUS_PROTOCOLS | {SHARED_MONITOR_PROTOCOL_SHA256}:
            return None
        # Exact recognized workflow text supplies the complete set, including
        # test-mode sends. A skipped LIVE step alone does not establish no sends.
        required = {line.strip().removeprefix("- name: ") for line in workflow.splitlines()
                    if line.strip().startswith(("- name: LIVE ·", "- name: TEST ·", "- name: DRY RUN ·"))}
        if "LIVE · monitor run" not in required or len(required) < 7:
            return None
        jobs = read(prefix + attempt_path + "/jobs?per_page=100", api_token)
        if (not isinstance(jobs, dict) or type(jobs.get("total_count")) is not int or jobs["total_count"] != 1
                or not isinstance(jobs.get("jobs"), list) or len(jobs["jobs"]) != 1):
            return None
        job = jobs["jobs"][0]
        if (not isinstance(job, dict) or job.get("name") != "monitor"
                or type(job.get("run_id")) is not int or job["run_id"] != run["id"]
                or type(job.get("run_attempt")) is not int or job["run_attempt"] != run["run_attempt"]
                or job.get("head_sha") != run["head_sha"] or job.get("status") != "completed"
                or job.get("conclusion") not in _TERMINAL_FAILURES
                or not isinstance(job.get("steps"), list)):
            return None
        steps = {}
        for step in job["steps"]:
            if not isinstance(step, dict) or not isinstance(step.get("name"), str) or step["name"] in steps:
                return None
            steps[step["name"]] = step
        if any(name not in steps or steps[name].get("status") != "completed"
               or steps[name].get("conclusion") != "skipped" for name in required):
            return None
        guard = steps.get("Guard shared live run before posting", {})
        preflight = steps.get("Check live state storage", {})
        if (guard.get("status") != "completed" or guard.get("conclusion") not in _TERMINAL_FAILURES | {"success"}
                or preflight.get("status") != "completed" or preflight.get("conclusion") != "success"):
            return None
        return NoSendProof(repository, branch, token, expected_head, protocol)
    except (OSError, URLError, ValueError, TypeError, KeyError, AttributeError):
        return None
