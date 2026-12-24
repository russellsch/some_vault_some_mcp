"""Check the exact main commit and its latest CI attempt before tagging or upload."""
import json
import os
import re
import subprocess
import tomllib
from pathlib import Path


def api(endpoint):
    return json.loads(subprocess.check_output(["gh", "api", f"repos/{{owner}}/{{repo}}/{endpoint}"]))


def verify(sha, tag):
    version = tomllib.loads(Path("pyproject.toml").read_text())["project"]["version"]
    if tag != f"v{version}" or int(version.partition(".")[0]) < 2:
        raise SystemExit("Require a matching release tag from v2.0.0 onwards")
    if not re.fullmatch("[a-f0-9]{40}", sha) or api("commits/main")["sha"] != sha:
        raise SystemExit("The reviewed commit must still be the main branch tip")
    runs = api(f"actions/workflows/ci.yml/runs?event=push&branch=main&head_sha={sha}")["workflow_runs"]
    if not runs or runs[0]["head_sha"] != sha or runs[0]["conclusion"] != "success":
        raise SystemExit("No successful current CI run for the reviewed commit")
    run = runs[0]
    jobs = api(f"actions/runs/{run['id']}/attempts/{run['run_attempt']}/jobs")["jobs"]
    if not any(job["name"] == "required" and job["conclusion"] == "success" for job in jobs):
        raise SystemExit("Required native checks did not pass")


if __name__ == "__main__":
    verify(subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip(),
           os.environ["GITHUB_REF_NAME"])
