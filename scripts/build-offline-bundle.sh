#!/usr/bin/env bash
# Build a complete offline PatchTrack bundle for Satellite-only and air-gapped
# RHEL 9 / Rocky 9 hosts.
#
#   scripts/build-offline-bundle.sh [VERSION] [OUTPUT_DIR]
#
# Prerequisites on the build host:
#   * a Python 3.12 interpreter with pip;
#   * access to PyPI (or an internal mirror) for the Python wheels;
#   * access to Red Hat Satellite (or the same dnf repositories as the target)
#     and the dnf download plugin.
#
# The target host needs no PyPI and no container runtime. A Satellite-connected
# host can use the bundle's wheels/ directory and let dnf use Satellite for the
# RPMs. A fully air-gapped host uses both wheels/ and rpms/.
#
#   Satellite-connected target:
#     sudo ./install.sh --offline --wheelhouse /path/to/wheels
#
#   Air-gapped target:
#     sudo ./install.sh --offline --wheelhouse /path/to/wheels \
#       --rpm-dir /path/to/rpms
#
# The bundle is architecture- and Python-version-specific. Build it on (or for)
# the target architecture: x86_64 or aarch64, CPython 3.12.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DEFAULT_VERSION="$(
  sed -n 's/^DEFAULT_VERSION = "\(.*\)"$/\1/p' \
    "$ROOT/scripts/patchtrack_install.py" | head -n 1
)"
VERSION="${1:-$DEFAULT_VERSION}"
OUT="${2:-$ROOT/dist/patchtrack-offline-$VERSION}"
PYTHON="${PATCHTRACK_BUNDLE_PYTHON:-python3.12}"
REQUIREMENTS="$ROOT/deploy/requirements"
PIP_ARGS="${PATCHTRACK_BUNDLE_PIP_ARGS:-}"

fail() { printf 'build-offline-bundle: %s\n' "$*" >&2; exit 1; }

command -v "$PYTHON" >/dev/null 2>&1 || fail \
  "Python 3.12 is required on the build host (set PATCHTRACK_BUNDLE_PYTHON)"
"$PYTHON" -m pip --version >/dev/null 2>&1 || fail \
  "$PYTHON has no pip; install python3.12-pip on the build host"
command -v dnf >/dev/null 2>&1 || fail "dnf is required on the build host"
dnf download --help >/dev/null 2>&1 || fail \
  "dnf download is unavailable; install dnf-plugins-core on the build host"

if [ -e "$OUT" ] && [ -n "$(find "$OUT" -mindepth 1 -maxdepth 1 -print -quit 2>/dev/null)" ]; then
  fail "$OUT already exists and is not empty; choose another output directory"
fi
mkdir -p "$OUT/wheels" "$OUT/rpms"

printf '==> Building the release archive %s\n' "$VERSION"
"$ROOT/scripts/build-release.sh" "$VERSION"
cp -f "$ROOT/dist/patchtrack-$VERSION.tar.gz" "$OUT/"
[ -f "$ROOT/dist/patchtrack-$VERSION.tar.gz.sha256" ] && \
  cp -f "$ROOT/dist/patchtrack-$VERSION.tar.gz.sha256" "$OUT/"

printf '==> Downloading the Python wheels for CPython 3.12\n'
PIP_DOWNLOAD=(
  -m pip download --dest "$OUT/wheels" --only-binary=:all:
  --disable-pip-version-check --no-cache-dir
)
if [ -f "$REQUIREMENTS/requirements.lock.txt" ]; then
  PIP_DOWNLOAD+=(--require-hashes -r "$REQUIREMENTS/requirements.lock.txt")
else
  PIP_DOWNLOAD+=(-r "$REQUIREMENTS/requirements.txt")
fi
# The optional variable lets an operator target another compatible platform,
# e.g. PATCHTRACK_BUNDLE_PIP_ARGS='--platform manylinux2014_aarch64 ...'.
# shellcheck disable=SC2086
"$PYTHON" "${PIP_DOWNLOAD[@]}" $PIP_ARGS
[ -n "$(find "$OUT/wheels" -maxdepth 1 -name '*.whl' -print -quit)" ] || \
  fail "no wheels were downloaded"

printf '==> Downloading the distribution packages and their dependencies\n'
dnf download --resolve --alldeps --destdir "$OUT/rpms" \
  python3.12 python3.12-pip \
  postgresql-server postgresql postgresql-contrib \
  tzdata ca-certificates

for pattern in '^python3\.12-' '^python3\.12-pip-' '^postgresql-server-' \
               '^postgresql-[0-9]' '^postgresql-contrib-' '^tzdata-' \
               '^ca-certificates-'; do
  ls "$OUT/rpms" | grep -Eq "$pattern" || \
    fail "the RPM bundle is missing a package matching $pattern"
done

printf '==> Writing instructions and checksums\n'
cat > "$OUT/INSTALL.txt" <<EOF
PatchTrack offline bundle
=========================
Release : $VERSION
Host    : $(uname -m), RHEL/Rocky 9, CPython 3.12
Built   : $(date -u +%Y-%m-%dT%H:%M:%SZ)

Verify before use:
    sha256sum -c SHA256SUMS

The release archive is patchtrack-$VERSION.tar.gz. Unpack it, then choose
(<bundle> is this directory, wherever you placed it on the target):

A. Satellite-connected host (RPMs come from Satellite; PyPI is not needed)
     tar -xzf patchtrack-$VERSION.tar.gz
     cd patchtrack-$VERSION
     sudo ./install.sh --check --offline --wheelhouse <bundle>/wheels
     sudo ./install.sh --offline --wheelhouse <bundle>/wheels

B. Fully air-gapped host (no network at all)
     tar -xzf patchtrack-$VERSION.tar.gz
     cd patchtrack-$VERSION
     sudo ./install.sh --check --offline --wheelhouse <bundle>/wheels \\
       --rpm-dir <bundle>/rpms
     sudo ./install.sh --offline --wheelhouse <bundle>/wheels \\
       --rpm-dir <bundle>/rpms

--rpm-dir installs the RPMs with every dnf repository disabled. The target
host must be RHEL/Rocky 9 on the same architecture and must already have a
RHEL/Rocky base installation. The bundle is not a substitute for a licensed
Satellite subscription; it only removes the need for network access at
installation time.

Satellite does not carry the Python application dependencies. The wheels/
directory is the only source of those packages, so build this bundle on a host
with PyPI (or an internal PyPI mirror) access, for the target architecture.
EOF
(
  cd "$OUT"
  find . -type f ! -name SHA256SUMS -print0 \
    | sort -z \
    | xargs -0 sha256sum > SHA256SUMS
)

printf '\nBundle ready: %s\n' "$OUT"
printf '  release : %s\n' "$OUT/patchtrack-$VERSION.tar.gz"
printf '  wheels  : %s\n' "$OUT/wheels"
printf '  RPMs    : %s\n' "$OUT/rpms"
printf '  install : %s\n' "$OUT/INSTALL.txt"
