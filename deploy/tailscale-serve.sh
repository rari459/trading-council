#!/usr/bin/env bash
# Idempotent helper to expose the Trading Council v2 Discussion Board UI over
# Tailscale Serve (tailnet-only HTTPS, proxying to local loopback).
#
# Default command:
#   tailscale serve --bg --https=33107 http://127.0.0.1:33107
#
# Usage:
#   deploy/tailscale-serve.sh [options]
#
# Options:
#   --https-port PORT   Tailscale HTTPS port (default: 33107, env: TRADING_COUNCIL_TAILSCALE_HTTPS_PORT)
#   --host HOST         Upstream loopback host (default: 127.0.0.1, env: TRADING_COUNCIL_UI_HOST)
#   --port PORT         Upstream UI port (default: 33107, env: TRADING_COUNCIL_UI_PORT)
#   --path PATH         Optional URL mount path, e.g. /council (env: TRADING_COUNCIL_TAILSCALE_PATH)
#   --dry-run           Print the exact tailscale serve command without executing it
#   --status            Show current tailscale serve status
#   --reset             Remove the configured tailscale serve mapping for --https-port
#   -h, --help          Show this help message

set -euo pipefail

HTTPS_PORT="${TRADING_COUNCIL_TAILSCALE_HTTPS_PORT:-33107}"
UPSTREAM_HOST="${TRADING_COUNCIL_UI_HOST:-127.0.0.1}"
UPSTREAM_PORT="${TRADING_COUNCIL_UI_PORT:-33107}"
SERVE_PATH="${TRADING_COUNCIL_TAILSCALE_PATH:-}"
DRY_RUN=0
ACTION="apply"

usage() {
  sed -n '2,20p' "$0" | sed 's/^# \{0,1\}//'
}

validate_port() {
  local label="$1"
  local value="$2"
  if [[ ! "$value" =~ ^[0-9]+$ ]] || (( value < 1 || value > 65535 )); then
    echo "Error: ${label} must be an integer between 1 and 65535 (got '${value}')." >&2
    exit 2
  fi
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --https-port)
      [[ $# -ge 2 ]] || { echo "Error: --https-port requires a value." >&2; exit 2; }
      HTTPS_PORT="$2"
      shift 2
      ;;
    --host)
      [[ $# -ge 2 ]] || { echo "Error: --host requires a value." >&2; exit 2; }
      UPSTREAM_HOST="$2"
      shift 2
      ;;
    --port)
      [[ $# -ge 2 ]] || { echo "Error: --port requires a value." >&2; exit 2; }
      UPSTREAM_PORT="$2"
      shift 2
      ;;
    --path)
      [[ $# -ge 2 ]] || { echo "Error: --path requires a value." >&2; exit 2; }
      SERVE_PATH="$2"
      shift 2
      ;;
    --dry-run)
      DRY_RUN=1
      shift
      ;;
    --status)
      ACTION="status"
      shift
      ;;
    --reset)
      ACTION="reset"
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Error: unknown argument '$1'." >&2
      usage >&2
      exit 2
      ;;
  esac
done

validate_port "--https-port" "$HTTPS_PORT"
validate_port "--port" "$UPSTREAM_PORT"

if [[ -z "$UPSTREAM_HOST" ]]; then
  echo "Error: --host must not be empty." >&2
  exit 2
fi

if [[ -n "$SERVE_PATH" && "${SERVE_PATH:0:1}" != "/" ]]; then
  echo "Error: --path must start with '/' (got '${SERVE_PATH}')." >&2
  exit 2
fi

UPSTREAM_URL="http://${UPSTREAM_HOST}:${UPSTREAM_PORT}"

case "$ACTION" in
  status)
    CMD=(tailscale serve status)
    ;;
  reset)
    CMD=(tailscale serve "--https=${HTTPS_PORT}" off)
    ;;
  apply)
    CMD=(tailscale serve --bg "--https=${HTTPS_PORT}")
    if [[ -n "$SERVE_PATH" ]]; then
      CMD+=("--set-path=${SERVE_PATH}")
    fi
    CMD+=("${UPSTREAM_URL}")
    ;;
esac

if (( DRY_RUN )); then
  printf '[dry-run] %s\n' "${CMD[*]}"
  exit 0
fi

if ! command -v tailscale >/dev/null 2>&1; then
  echo "Error: 'tailscale' CLI not found in PATH." >&2
  exit 127
fi

# `tailscale serve --bg` is idempotent for identical port/path/target mappings.
"${CMD[@]}"
