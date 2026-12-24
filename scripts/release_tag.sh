#!/usr/bin/env bash
set -euo pipefail

ref="refs/tags/$1"
sha="$2"
remote="$(git ls-remote --refs origin "$ref")"
if [[ -z "$remote" && "${3:-}" != verify ]]; then
    git push origin "$sha:$ref"
fi
# Peel annotated tags without overwriting a local ref.
git fetch --no-tags origin "$ref"
if [[ "$(git rev-parse 'FETCH_HEAD^{commit}')" != "$sha" ]]; then
    echo "Refusing to move $ref from a different commit." >&2
    exit 1
fi
