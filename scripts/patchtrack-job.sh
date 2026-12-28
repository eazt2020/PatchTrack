#!/usr/bin/env bash
# Run a single PatchTrack background job by hand.
#
# Scheduled work runs inside each service (see docs/configuration.md#5-scheduler).
# This script is the manual tool for running one job immediately, for example
# after changing an integration.
#
# The gateway is the only published port, and its /api routes need a browser
# session cookie — the wrong credential for an unattended job. Jobs therefore
# call the owning service directly on loopback, presenting the shared service
# token, exactly as the gateway would on a user's behalf. Nothing here needs a
# user password; the token is per-deployment.
#
#   scripts/patchtrack-job.sh sync assetexplorer
#   scripts/patchtrack-job.sh sync satellite
#   scripts/patchtrack-job.sh daily
#   scripts/patchtrack-job.sh tick
#   scripts/patchtrack-job.sh purge
#   scripts/patchtrack-job.sh audit-purge
#
# This release ships the native deployment only: each service binds
# 127.0.0.1:$PORT under systemd, and the request is made from here. The token
# is read from PATCHTRACK_SERVICE_TOKEN, or from the file named by
# PATCHTRACK_SERVICE_TOKEN_FILE, or from the default secret file the installer
# writes. Run the script as root or as the patchtrack service account so that
# file is readable.
#
# `tick` runs every reporting schedule that is due; the reporting service also
# does this on its own interval. `purge` applies report retention. `audit-purge`
# applies the audit-retention window and is likewise run daily by identity.
#
# Exit status is non-zero when the job reports a failure.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ACTION="${1:-}"
PYTHON="${PATCHTRACK_PYTHON:-/opt/patchtrack-venv/bin/python}"

port_for() {
  local service="$1" port=""
  if [[ -r "/etc/patchtrack/ports/$service" ]]; then
    port="$(sed -n 's/^PORT=//p' "/etc/patchtrack/ports/$service" | tr -d "\"' \t")"
  fi
  if [[ -z "$port" ]]; then
    case "$service" in
      identity) port=8001 ;; inventory) port=8002 ;;
      compliance) port=8003 ;; reporting) port=8004 ;; gateway) port=8005 ;;
    esac
  fi
  printf '%s' "$port"
}

service_token() {
  if [[ -n "${PATCHTRACK_SERVICE_TOKEN:-}" ]]; then
    printf '%s' "$PATCHTRACK_SERVICE_TOKEN"
    return 0
  fi
  local path="${PATCHTRACK_SERVICE_TOKEN_FILE:-/etc/patchtrack/secrets/service_token}"
  if [[ ! -r "$path" ]]; then
    echo "cannot read the service token at $path; run as root or patchtrack" >&2
    return 1
  fi
  # The secret file is one line; strip only the trailing newline.
  local value
  value="$(<"$path")"
  printf '%s' "$value"
}

# The request program. The base URL is an argument so the same program can be
# used for any service port. The token comes from this process's environment.
request_program() {
  cat <<'PY'
import json, os, sys, urllib.error, urllib.request

path, body, base = sys.argv[1], sys.argv[2], sys.argv[3]
if not base:
    base = f"http://127.0.0.1:{os.environ.get('PORT', '8000')}"
request = urllib.request.Request(
    base + path,
    data=body.encode() if body else b"",
    method="POST",
    headers={
        # The scheduler acts as itself, not as any human user.
        "x-patchtrack-internal": os.environ["PATCHTRACK_SERVICE_TOKEN"],
        "x-patchtrack-user": "scheduler",
        "x-patchtrack-role": "administrator",
        "x-patchtrack-user-id": "",
        "content-type": "application/json",
    },
)
try:
    with urllib.request.urlopen(request, timeout=900) as response:
        payload = response.read().decode()
except urllib.error.HTTPError as exc:
    print(exc.read().decode(), file=sys.stderr)
    sys.exit(1)
except urllib.error.URLError as exc:
    print(f"cannot reach the service: {exc.reason}", file=sys.stderr)
    sys.exit(1)
print(payload)
try:
    result = json.loads(payload)
except ValueError:
    sys.exit(0)
if isinstance(result, dict) and result.get("status") == "failed":
    sys.exit(1)
PY
}

# post <service> <path> [json-body]
post() {
  local service="$1" path="$2" body="${3:-}"
  PATCHTRACK_SERVICE_TOKEN="$(service_token)"
  export PATCHTRACK_SERVICE_TOKEN
  request_program | "$PYTHON" -I - "$path" "$body" \
    "http://127.0.0.1:$(port_for "$service")"
}

case "$ACTION" in
  sync)
    integration="${2:?usage: $0 sync <assetexplorer|satellite|sccm|solaris>}"
    post inventory /sync "{\"integration\": \"$integration\"}"
    ;;
  daily)  post compliance /jobs/daily ;;
  tick)   post reporting  /jobs/tick ;;
  purge)  post reporting  /jobs/purge ;;
  audit-purge) post identity /jobs/audit-purge ;;
  *)
    echo "usage: $0 sync <integration> | daily | tick | purge | audit-purge" >&2
    exit 2
    ;;
esac
