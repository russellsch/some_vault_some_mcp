# Releasing

## Release a new version

Keep feature branches unbumped. On a clean, up-to-date main, prepare the first multi-vault release with `./scripts/release.sh major` (2.0.0 removes the split destination argument). Later releases can use `minor` or `patch`. Preparation bumps the version, refreshes the lockfile, commits and pushes main, then prints the commit SHA.

Wait for the push CI on that exact SHA. Review installed-package results on Linux, Windows x64 NTFS and Apple Silicon with both APFS modes. Record the runner, filesystem, revision, skips, crash recovery and restore checks. Qualify each sync provider separately with a local disposable tree, paused sync, interrupted writes, retained evidence and a clean second peer. Keep unverified providers outside the support claim. Verify index and wildcard-search latency and memory on the target laptop.

After approval, run `./scripts/release.sh publish REVIEWED_SHA` using the complete printed SHA. This checks that main is unchanged and the required CI job passed, tags the reviewed commit and creates the release. The publish workflow repeats the check before uploading via PyPI Trusted Publishing. A changed main requires fresh review.

If publication stops after tagging, repeat the publish command with the same SHA. The script reuses a local or remote tag only when it points to the reviewed commit. It stops on a conflicting tag. Never move an existing tag. If the GitHub release already exists, check its publish run before retrying an upload.

## Prerequisites

- `gh` CLI installed and authenticated (`gh auth login`)
- On `main` branch with a clean working tree
- PyPI Trusted Publisher configured (one-time setup below)

## One-time setup

### PyPI Trusted Publisher

1. Go to https://pypi.org/manage/project/some-vault-some-mcp/settings/publishing/
2. Configure owner `russellsch`, repo `some_vault_some_mcp`, workflow `publish.yml`, environment `pypi`.

### GitHub environment

1. Go to https://github.com/russellsch/some_vault_some_mcp/settings/environments
2. Create an environment named `pypi`
