import pytest

from scripts import verify_release


@pytest.mark.parametrize("case", ["ok", "stale", "absent", "missing", "skipped", "cancelled", "failure",
                                   "older", "wrong_tag", "earlier_attempt"])
def test_release_requires_matching_native_ci(tmp_path, monkeypatch, case):
    monkeypatch.chdir(tmp_path)
    version = "1.2.0" if case == "older" else "2.0.0"
    (tmp_path / "pyproject.toml").write_text(f'[project]\nversion = "{version}"')
    sha = "a" * 40
    run = dict(head_sha=sha, conclusion="success", id=11, run_attempt=2)
    jobs = [dict(name="required", conclusion=case if case in {"skipped", "cancelled", "failure"} else "success")]

    def api(endpoint):
        if endpoint == "commits/main":
            return {"sha": "b" * 40 if case == "stale" else sha}
        if endpoint.startswith("actions/workflows/ci.yml/runs?"):
            return {"workflow_runs": [] if case == "absent" else [run]}
        assert endpoint == "actions/runs/11/attempts/2/jobs"
        return {"jobs": [] if case in {"missing", "earlier_attempt"} else jobs}

    monkeypatch.setattr(verify_release, "api", api)
    if case == "ok":
        verify_release.verify(sha, "v2.0.0")
    else:
        with pytest.raises(SystemExit):
            verify_release.verify(sha, "v9.0.0" if case == "wrong_tag" else "v" + version)
