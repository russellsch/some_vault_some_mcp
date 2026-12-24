#!/usr/bin/env bash
set -euo pipefail

PART="${1:?Usage: $0 <major|minor|patch|publish REVIEWED_SHA>}"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

if ! command -v gh &>/dev/null; then
    echo "Error: gh CLI is not installed. Install it: https://cli.github.com" >&2
    exit 1
fi

if ! gh auth status &>/dev/null; then
    echo "Error: not logged in to GitHub. Run: gh auth login" >&2
    exit 1
fi

if [[ -n "$(git status --porcelain)" ]]; then
    echo "Error: working tree is dirty. Commit or stash changes first." >&2
    exit 1
fi

BRANCH="$(git branch --show-current)"
if [[ "$BRANCH" != "main" ]]; then
    echo "Error: must be on main branch (currently on '$BRANCH')." >&2
    exit 1
fi

git pull --ff-only origin main

if [[ "$PART" == publish ]]; then
    SHA="${2:?Supply the reviewed main SHA after native and manual checks pass}"
    [[ "$(git rev-parse HEAD)" == "$SHA" ]] || { echo "main changed. Review the new commit."; exit 1; }
    TAG="$(uv run --no-sync python -c 'import tomllib; print("v"+tomllib.load(open("pyproject.toml","rb"))["project"]["version"])')"
    GITHUB_REF_NAME="$TAG" uv run --no-sync python scripts/verify_release.py
    REF="refs/tags/$TAG"
    check_tag_target() {
        [[ "$(git rev-parse "$1^{commit}")" == "$SHA" ]] || {
            echo "Tag $TAG points to a different commit. Refusing to move it." >&2
            exit 1
        }
    }
    if git show-ref --verify --quiet "$REF"; then
        check_tag_target "$REF"
    fi
    REMOTE_TAG="$(git ls-remote --refs origin "$REF")"
    if [[ -n "$REMOTE_TAG" ]]; then
        git fetch --no-tags origin "$REF"
        check_tag_target FETCH_HEAD
    else
        git show-ref --verify --quiet "$REF" || git tag "$TAG" "$SHA"
        git push origin "$REF"
    fi
    gh release create "$TAG" --verify-tag --title "$TAG" --generate-notes
    exit 0
fi

VERSION="$(uv run python scripts/bump_version.py "$PART")"
echo "Bumped to: v${VERSION}"

uv lock

git add pyproject.toml uv.lock
git commit -m "release: v${VERSION}"

git push origin main
echo "Review native CI and manual evidence for $(git rev-parse HEAD) before running release.sh publish with that SHA."
