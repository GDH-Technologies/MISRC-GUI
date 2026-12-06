#!/usr/bin/env bash
# Carry a PR's tested build to the merge run, so a tree is built and tested once (fork-only).
#
# Usage:
#   scripts/gdh-ci/promote-build.sh save    <build-dir>   # PR run, after build + guards + smoke
#   scripts/gdh-ci/promote-build.sh restore <build-dir>   # push-to-main run; exit 0 = hit, 1 = miss
#   scripts/gdh-ci/promote-build.sh prune
#
# Why: selfhosted-deploy.yml built and tested every PR on wm and win0, then built and tested the
# same tree again when it merged. A merge result and the PR's merge ref have the same git TREE
# when main has not moved (the repo requires up-to-date branches), whichever merge method is
# used, so the tree hash is the key: a build of that tree is the build of what landed.
#
# The one thing that differs is the version. misrc_tools/meson.build bakes it into version.h
# (vcs_tag, always stale) from an exact tag that bump-tag mints only after the merge. So restore
# hands back the tested build dir with every tracked source older than its objects; the caller
# then runs `meson compile`, which rewrites version.h with the real tag and rebuilds only what
# includes it. restore never runs the build itself.
#
# Fail-closed: any mismatch (tree, runner, workspace path, deps prefix, binary checksums) is a
# MISS and the caller does the full build it did before. A miss costs time, never correctness.
#
# Env:
#   PROMOTE_STORE   store root (default ~/.cache/misrc/promote), per machine
#   PROMOTE_RUNNER  runner name that owns the entry (wm, win0); required
#   MISRC_DEPS_PREFIX  the deps prefix the build linked; its .build-stamp is recorded
#   EXE             ".exe" on Windows, empty elsewhere
#   PROMOTE_KEEP_DAYS / PROMOTE_KEEP_COUNT  prune limits (14 / 20)
set -euo pipefail

export GIT_CONFIG_GLOBAL=/dev/null
export GIT_CONFIG_NOSYSTEM=1

STORE="${PROMOTE_STORE:-$HOME/.cache/misrc/promote}"
EXE="${EXE:-}"
BINARIES=(misrc_gui misrc_capture misrc_extract)

die() { echo "promote-build: $*" >&2; exit 2; }
miss() { echo "promote-build: MISS: $*"; exit 1; }

tree_of_head() { git rev-parse 'HEAD^{tree}'; }

# The workspace path as the build dir recorded it. cygpath makes Git for Windows' bash and the
# MSYS2 shell agree; it is absent elsewhere.
workspace_path() {
  local p
  p="$(pwd -P)"
  if command -v cygpath >/dev/null 2>&1; then p="$(cygpath -m "$p")"; fi
  printf '%s' "$p"
}

sha256_of() {
  if command -v sha256sum >/dev/null 2>&1; then sha256sum "$1" | cut -d' ' -f1
  else shasum -a 256 "$1" | cut -d' ' -f1; fi
}

deps_stamp() {
  local f="${MISRC_DEPS_PREFIX:-}/.build-stamp"
  if [ -n "${MISRC_DEPS_PREFIX:-}" ] && [ -f "$f" ]; then sha256_of "$f"; else printf 'none'; fi
}

# One "key=value" per line: the manifest is plain text so bash can read it back without jq
# (win0's MSYS2 has none by default).
write_manifest() {
  local build_dir="$1" out="$2" b
  {
    echo "tree=$(tree_of_head)"
    echo "runner=${PROMOTE_RUNNER}"
    echo "workspace=$(workspace_path)"
    echo "deps_prefix=${MISRC_DEPS_PREFIX:-}"
    echo "deps_stamp=$(deps_stamp)"
    for b in "${BINARIES[@]}"; do
      echo "sha256.$b=$(sha256_of "$build_dir/$b$EXE")"
    done
  } > "$out"
}

manifest_get() { sed -n "s/^$2=//p" "$1" | head -n1; }

cmd_save() {
  local build_dir="${1:?build dir}" tree dest tmp b
  : "${PROMOTE_RUNNER:?PROMOTE_RUNNER}"
  for b in "${BINARIES[@]}"; do
    [ -f "$build_dir/$b$EXE" ] || die "missing $build_dir/$b$EXE; refusing to save an incomplete build"
  done
  tree="$(tree_of_head)"
  dest="$STORE/$tree/$PROMOTE_RUNNER"
  tmp="$STORE/.incoming.$$"
  rm -rf "$tmp"
  mkdir -p "$tmp"
  cp -a "$build_dir" "$tmp/build"
  write_manifest "$tmp/build" "$tmp/manifest"
  mkdir -p "$STORE/$tree"
  rm -rf "$dest.old"
  [ -e "$dest" ] && mv "$dest" "$dest.old"
  mv "$tmp" "$dest"
  rm -rf "$dest.old"
  echo "promote-build: saved tree $tree for $PROMOTE_RUNNER ($(du -sh "$dest" | cut -f1))"
}

cmd_restore() {
  local build_dir="${1:?build dir}" tree src m want got b
  : "${PROMOTE_RUNNER:?PROMOTE_RUNNER}"
  tree="$(tree_of_head)"
  src="$STORE/$tree/$PROMOTE_RUNNER"
  m="$src/manifest"
  [ -f "$m" ] && [ -d "$src/build" ] || miss "no tested build of tree $tree for $PROMOTE_RUNNER"

  [ "$(manifest_get "$m" tree)" = "$tree" ] || miss "manifest tree differs"
  [ "$(manifest_get "$m" runner)" = "$PROMOTE_RUNNER" ] || miss "manifest runner differs"
  [ "$(manifest_get "$m" workspace)" = "$(workspace_path)" ] || miss "workspace path differs (build.ninja holds absolute paths)"
  [ "$(manifest_get "$m" deps_prefix)" = "${MISRC_DEPS_PREFIX:-}" ] || miss "deps prefix differs"
  [ "$(manifest_get "$m" deps_stamp)" = "$(deps_stamp)" ] || miss "deps were rebuilt since the PR run"
  for b in "${BINARIES[@]}"; do
    want="$(manifest_get "$m" "sha256.$b")"
    [ -f "$src/build/$b$EXE" ] || miss "stored $b$EXE is gone"
    got="$(sha256_of "$src/build/$b$EXE")"
    [ -n "$want" ] && [ "$want" = "$got" ] || miss "stored $b$EXE does not match its recorded checksum"
  done

  rm -rf "$build_dir"
  cp -a "$src/build" "$build_dir"
  # Every tracked source older than every object, so the compile that follows sees only what
  # the new version.h touches. Same tree as the one the objects were built from.
  git ls-files -z | xargs -0 touch -t 200001010000
  echo "promote-build: HIT: restored tree $tree for $PROMOTE_RUNNER into $build_dir"
}

cmd_prune() {
  local days="${PROMOTE_KEEP_DAYS:-14}" keep="${PROMOTE_KEEP_COUNT:-20}"
  [ -d "$STORE" ] || exit 0
  find "$STORE" -mindepth 1 -maxdepth 1 -name '.incoming.*' -mmin +120 -exec rm -rf {} + 2>/dev/null || true
  find "$STORE" -mindepth 1 -maxdepth 1 -type d -name '[0-9a-f]*' -mtime "+$days" -exec rm -rf {} + 2>/dev/null || true
  # Newest first; everything past the first $keep goes.
  ls -1t "$STORE" 2>/dev/null | grep -E '^[0-9a-f]{40}$' | tail -n "+$((keep + 1))" \
    | while read -r old; do rm -rf "${STORE:?}/$old"; done
  echo "promote-build: pruned (kept <= $keep entries, <= $days days)"
}

case "${1:-}" in
  save)    shift; cmd_save "$@" ;;
  restore) shift; cmd_restore "$@" ;;
  prune)   shift; cmd_prune ;;
  key)     tree_of_head ;;
  *) echo "usage: $0 save|restore <build-dir> | prune | key" >&2; exit 2 ;;
esac
