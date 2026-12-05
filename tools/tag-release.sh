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
#               (locally or on the remote) must point at the target
#               COMMIT, else the run stops. A remote that cannot be
#               read is an error, never "no tag there";
#   2. push   — a repository whose remote tag already points at the
#               target is left alone (a re-run completes a partial
#               release); any refused push stops the run;
#   3. verify — the four remote tags are read back and compared.
#
# "The remote" always means every PUSH destination of $REMOTE
# (`git remote get-url --push --all`): with a pushurl, the repository
# read by fetch is not the one a push publishes to. Only the release
# tag is sent (--no-follow-tags), whatever push.followTags says.
#
# A push URL may embed a token: destinations are named by repository
# and rank ("pontus, destination 2"), never by URL, and whatever git
# itself prints goes through a filter that masks URL credentials.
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

# Mask the credentials of any URL in git's own messages.
scrub() { sed -u -E 's#([A-Za-z][A-Za-z0-9+.-]*://)[^/@[:space:]]+@#\1***@#g'; }

# The object a tag points at on the remote ('' when absent). An
# annotated tag is peeled; a lightweight one is taken as is. Fails
# when the remote cannot be read: only a SUCCESSFUL empty listing
# means "absent".
remote_target() {  # <dir> <url>
    local refs
    refs=$(git -C "$1" ls-remote "$2" "refs/tags/$TAG" "refs/tags/$TAG^{}" \
           2> >(scrub >&2)) || return 1
    printf '%s\n' "$refs" | awk -v t="refs/tags/$TAG" '
        $2 == t "^{}" { peeled = $1 }
        $2 == t       { plain = $1 }
        END { print (peeled != "" ? peeled : plain) }'
}

# Every destination a push to $REMOTE publishes to, one per line.
push_urls() {  # <dir>
    git -C "$1" remote get-url --push --all "$REMOTE"
}

declare -A DIR TARGET URLS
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
    git -C "$dir" fetch --quiet "$REMOTE" 2> >(scrub >&2) \
        || die "$name: fetch from $REMOTE failed"
    git -C "$dir" cat-file -e "$want^{commit}" 2>/dev/null \
        || die "$name: target commit $want is not in $dir"
    # existence first, then the peel: a tag on a tree or a blob does
    # not peel to a commit and must not pass for "no local tag"
    if git -C "$dir" rev-parse --verify --quiet "refs/tags/$TAG" >/dev/null; then
        have=$(git -C "$dir" rev-parse --verify --quiet "refs/tags/$TAG^{commit}") \
            || die "$name: local tag $TAG does not point at a commit"
        [ "$have" = "$want" ] \
            || die "$name: local tag $TAG points at $have, target is $want"
    fi
    URLS[$name]=$(push_urls "$dir") && [ -n "${URLS[$name]}" ] \
        || die "$name: $REMOTE has no push destination"
    n=0
    while IFS= read -r url; do
        n=$((n + 1)); dest="$name, destination $n"
        there=$(remote_target "$dir" "$url") \
            || die "$dest: cannot read the tags"
        [ -z "$there" ] || [ "$there" = "$want" ] \
            || die "$dest: already has $TAG at $there, target is $want"
    done <<< "${URLS[$name]}"
    echo "   $name -> $want ($n push destination(s))"
done

if [ "$DRY_RUN" = 1 ]; then
    echo "DRY_RUN=1: checks passed, nothing tagged or pushed."
    exit 0
fi

echo "== 2. tag and push"
for name in KuneAgi $TRIO; do
    dir="${DIR[$name]}"; want="${TARGET[$name]}"
    n=0
    while IFS= read -r url; do
        n=$((n + 1)); dest="$name, destination $n"
        there=$(remote_target "$dir" "$url") \
            || die "$dest: cannot read the tags — the release is INCOMPLETE"
        if [ "$there" = "$want" ]; then
            # already published at the target (a local annotation that
            # differs from the remote one would only make the push fail)
            echo "   $dest: already has $TAG at the target, left alone"
            continue
        fi
        git -C "$dir" rev-parse --verify --quiet "refs/tags/$TAG" >/dev/null \
            || git -C "$dir" tag -a "$TAG" -m "$MESSAGE" "$want"
        git -C "$dir" push --quiet --no-follow-tags "$url" "refs/tags/$TAG" \
            2> >(scrub >&2) \
            || die "$dest: push of $TAG refused — the release is INCOMPLETE"
        echo "   $dest: $TAG pushed"
    done <<< "${URLS[$name]}"
done

echo "== 3. verify the remote tags, on every push destination"
status=0
for name in KuneAgi $TRIO; do
    n=0
    while IFS= read -r url; do
        n=$((n + 1)); dest="$name, destination $n"
        there=$(remote_target "${DIR[$name]}" "$url") || there="unreadable"
        if [ "$there" = "${TARGET[$name]}" ]; then
            echo "   ok   $dest: $TAG -> $there"
        else
            echo "   FAIL $dest: $TAG -> ${there:-absent} (target ${TARGET[$name]})" >&2
            status=1
        fi
    done <<< "${URLS[$name]}"
done
[ "$status" = 0 ] || die "remote tags do not match: do NOT announce $TAG"
echo "$TAG is published on the four repositories at the deployed commits."
