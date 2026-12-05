#!/usr/bin/env bash
# Tag a release on the four repositories (KuneAgi + the ecreall trio)
# at the commits that were actually deployed, and prove it.
#
# The trio is tagged at the commits uv.lock pins AT THE DEPLOYED
# KuneAgi COMMIT — never at the sibling clones' HEAD, which may have
# moved since. Three phases, and nothing is pushed before the first
# one has passed for all four repositories:
#
#   1. check  — every target commit exists; a tag already present
#               (locally or on the remote) must point at the target,
#               else the run stops;
#   2. push   — any refused push stops the run (non-zero exit);
#   3. verify — the four remote tags are read back and compared.
#
# Usage (from the KuneAgi checkout, siblings in the parent directory):
#   tools/tag-release.sh v2.0.0 <DEPLOYED_KUNEAGI_SHA>
#   REMOTE=origin PARENT=.. tools/tag-release.sh v2.0.0 <SHA>
#   DRY_RUN=1 tools/tag-release.sh v2.0.0 <SHA>     # phase 1 only
set -euo pipefail
cd "$(dirname "$0")/.."

TAG="${1:?usage: tools/tag-release.sh <tag> <deployed KuneAgi sha>}"
KUNEAGI_REF="${2:?usage: tools/tag-release.sh <tag> <deployed KuneAgi sha>}"
REMOTE="${REMOTE:-origin}"
PARENT="${PARENT:-..}"
DRY_RUN="${DRY_RUN:-0}"
MESSAGE="${MESSAGE:-First production cycle survived on the modern stack}"
TRIO="dace pontus daceui"

die() { echo "ERROR: $*" >&2; exit 1; }

# The commit a tag points at on the remote ('' when absent). An
# annotated tag is peeled; a lightweight one is taken as is.
remote_target() {  # <dir>
    local refs
    refs=$(git -C "$1" ls-remote "$REMOTE" "refs/tags/$TAG" "refs/tags/$TAG^{}")
    printf '%s\n' "$refs" | awk -v t="refs/tags/$TAG" '
        $2 == t "^{}" { peeled = $1 }
        $2 == t       { plain = $1 }
        END { print (peeled != "" ? peeled : plain) }'
}

declare -A DIR TARGET
DIR[KuneAgi]="."
TARGET[KuneAgi]=$(git rev-parse --verify --quiet "$KUNEAGI_REF^{commit}") \
    || die "KuneAgi: $KUNEAGI_REF is not a commit of this checkout"
LOCK=$(git show "${TARGET[KuneAgi]}:uv.lock") \
    || die "KuneAgi: no uv.lock at ${TARGET[KuneAgi]}"
for name in $TRIO; do
    DIR[$name]="$PARENT/$name"
    shas=$(printf '%s\n' "$LOCK" \
        | grep -o "/$name\.git[^\"#]*#[0-9a-f]\{40\}" | sed 's/.*#//' | sort -u)
    [ "$(printf '%s\n' "$shas" | grep -c .)" = 1 ] \
        || die "$name: expected exactly one locked commit in uv.lock, got: ${shas:-none}"
    TARGET[$name]="$shas"
done

echo "== 1. check (nothing is pushed yet)"
for name in KuneAgi $TRIO; do
    dir="${DIR[$name]}"; want="${TARGET[$name]}"
    git -C "$dir" rev-parse --git-dir >/dev/null 2>&1 \
        || die "$name: $dir is not a git checkout"
    git -C "$dir" fetch --quiet "$REMOTE" || die "$name: fetch from $REMOTE failed"
    git -C "$dir" cat-file -e "$want^{commit}" 2>/dev/null \
        || die "$name: target commit $want is not in $dir"
    if have=$(git -C "$dir" rev-parse --verify --quiet "refs/tags/$TAG^{commit}"); then
        [ "$have" = "$want" ] \
            || die "$name: local tag $TAG points at $have, target is $want"
    fi
    there=$(remote_target "$dir")
    [ -z "$there" ] || [ "$there" = "$want" ] \
        || die "$name: $REMOTE already has $TAG at $there, target is $want"
    echo "   $name -> $want"
done

if [ "$DRY_RUN" = 1 ]; then
    echo "DRY_RUN=1: checks passed, nothing tagged or pushed."
    exit 0
fi

echo "== 2. tag and push"
for name in KuneAgi $TRIO; do
    dir="${DIR[$name]}"; want="${TARGET[$name]}"
    git -C "$dir" rev-parse --verify --quiet "refs/tags/$TAG" >/dev/null \
        || git -C "$dir" tag -a "$TAG" -m "$MESSAGE" "$want"
    git -C "$dir" push "$REMOTE" "refs/tags/$TAG" \
        || die "$name: push of $TAG refused — the release is INCOMPLETE"
done

echo "== 3. verify the four remote tags"
status=0
for name in KuneAgi $TRIO; do
    there=$(remote_target "${DIR[$name]}")
    if [ "$there" = "${TARGET[$name]}" ]; then
        echo "   ok   $name $TAG -> $there"
    else
        echo "   FAIL $name $TAG -> ${there:-absent} (target ${TARGET[$name]})" >&2
        status=1
    fi
done
[ "$status" = 0 ] || die "remote tags do not match: do NOT announce $TAG"
echo "$TAG is published on the four repositories at the deployed commits."
