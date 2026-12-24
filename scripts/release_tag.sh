#!/usr/bin/env bash
set -euo pipefail

ref="refs/tags/$1"
sha="$2"
check_tag_target() {
    if [[ "$(git rev-parse "$1^{commit}")" != "$sha" ]]; then
        echo "Refusing to move $ref from a different commit." >&2
        exit 1
    fi
}

source="$sha"
if git show-ref --verify --quiet "$ref"; then
    check_tag_target "$ref"
    source="$ref"
fi
remote="$(git ls-remote --refs origin "$ref")"
if [[ -z "$remote" && "${3:-}" != verify ]]; then
    git push origin "$source:$ref"
fi
# Peel annotated tags without overwriting a local ref.
git fetch --no-tags origin "$ref"
check_tag_target FETCH_HEAD
