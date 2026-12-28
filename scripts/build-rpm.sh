#!/usr/bin/env bash
# Build the PatchTrack RPM for this host's architecture.
#
#   scripts/build-rpm.sh [VERSION] [OUTPUT_DIR]
#
# The RPM contains the application tree, systemd units and every pinned Python
# wheel. Build it on the target architecture: the wheelhouse is
# architecture-specific. Install the result from Satellite or a local
# air-gapped repository:
#
#   sudo dnf install ./patchtrack-3.1.0-1.el9.x86_64.rpm
#   sudo patchtrack-setup
#
# Build host prerequisites:
#   rpm-build, python3.12, python3.12-pip, git, and PyPI (or an internal mirror)
#   for the wheel download.
#
# The release archive comes from git archive HEAD, so commit the release first
# (or use ALLOW_DIRTY=1 for a local test, which still archives HEAD).
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DEFAULT_VERSION="$(
  sed -n 's/^DEFAULT_VERSION = "\(.*\)"$/\1/p' \
    "$ROOT/scripts/patchtrack_install.py" | head -n 1
)"
VERSION="${1:-${PATCHTRACK_RPM_VERSION:-$DEFAULT_VERSION}}"
OUT="${2:-$ROOT/dist/rpm-$VERSION}"
OUT="$(realpath -m "$OUT")"
PYTHON="${PATCHTRACK_BUNDLE_PYTHON:-python3.12}"

fail() { printf 'build-rpm: %s\n' "$*" >&2; exit 1; }

command -v rpmbuild >/dev/null 2>&1 || fail "rpmbuild is required (dnf install rpm-build)"
command -v git >/dev/null 2>&1 || fail "git is required"
command -v "$PYTHON" >/dev/null 2>&1 || fail \
  "Python 3.12 is required (set PATCHTRACK_BUNDLE_PYTHON)"
"$PYTHON" -m pip --version >/dev/null 2>&1 || fail \
  "$PYTHON has no pip; install python3.12-pip"

if [ -n "$(git -C "$ROOT" status --porcelain)" ] && [ "${ALLOW_DIRTY:-0}" != "1" ]; then
  fail "working tree is dirty; commit the release first (or ALLOW_DIRTY=1 for a local test)"
fi
if [ -e "$OUT" ] && [ -n "$(find "$OUT" -mindepth 1 -maxdepth 1 -print -quit 2>/dev/null)" ]; then
  fail "$OUT already exists and is not empty; choose another output directory"
fi

TOPDIR="$OUT/rpmbuild"
SOURCES="$TOPDIR/SOURCES"
WHEELS="$OUT/wheels"
mkdir -p "$SOURCES" "$WHEELS" "$TOPDIR/BUILD" "$TOPDIR/RPMS" "$TOPDIR/SRPMS"

if [ "${BUILD_FROM_WORKTREE:-0}" = "1" ]; then
  printf '==> Archiving %s from the working tree (test build)\n' "$VERSION"
  tar -czf "$SOURCES/patchtrack-$VERSION.tar.gz" \
    --exclude='./.git' --exclude='./.runtime' --exclude='./dist' \
    --exclude='./.env' --exclude='*/__pycache__' --exclude='*.pyc' \
    --transform "s,^\.,patchtrack-$VERSION," \
    -C "$ROOT" .
else
  printf '==> Archiving %s from HEAD\n' "$VERSION"
  git -C "$ROOT" archive --format=tar.gz \
    --prefix="patchtrack-$VERSION/" \
    --output="$SOURCES/patchtrack-$VERSION.tar.gz" HEAD
fi

printf '==> Downloading pinned wheels for CPython 3.12\n'
"$PYTHON" -m pip download --dest "$WHEELS" \
  --only-binary=:all: --disable-pip-version-check --no-cache-dir \
  --require-hashes \
  -r "$ROOT/deploy/requirements/requirements.lock.txt"
[ -n "$(find "$WHEELS" -maxdepth 1 -name '*.whl' -print -quit)" ] || \
  fail "no wheels were downloaded"

printf '==> Building the RPM\n'
rpmbuild -bb "$ROOT/packaging/rpm/patchtrack.spec" \
  --define "_version $VERSION" \
  --define "_sourcedir $SOURCES" \
  --define "_topdir $TOPDIR" \
  --define "_wheelsdir $WHEELS" \
  --define "dist .el9"

RPM="$(find "$TOPDIR/RPMS" -type f -name 'patchtrack-*.rpm' -print -quit)"
[ -n "$RPM" ] || fail "rpmbuild did not produce an RPM"
cp -f "$RPM" "$OUT/"
RPM="$OUT/$(basename "$RPM")"

printf '==> Verifying %s\n' "$RPM"
rpm -qpi "$RPM" | sed -n '1,12p'
WHEEL_COUNT="$(rpm -qlp "$RPM" | grep -c '^/usr/share/patchtrack/wheels/.*\.whl$' || true)"
UNIT_COUNT="$(rpm -qlp "$RPM" | grep -c '^/usr/lib/systemd/system/patchtrack.*\.\(service\|target\)$' || true)"
[ "$WHEEL_COUNT" -gt 0 ] || fail "the RPM contains no wheels"
[ "$UNIT_COUNT" -eq 5 ] || fail "the RPM contains $UNIT_COUNT systemd units, expected 5"

printf '\nRPM ready: %s\n' "$RPM"
printf '  wheels : %s\n' "$WHEEL_COUNT"
printf '  units  : %s\n' "$UNIT_COUNT"
printf '  install: sudo dnf install %s && sudo patchtrack-setup\n' "$RPM"
