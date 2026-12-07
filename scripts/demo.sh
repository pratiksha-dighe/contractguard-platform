#!/usr/bin/env bash
# ContractGuard demo, one command per step:
#
#   scripts/demo.sh reset    clear demo data and register the 1.0.0 baseline of both services
#   scripts/demo.sh check    PR check of shipment-service with Shipment.status renamed -> fails (exit 1)
#   scripts/demo.sh break    register that change as 1.1.0 -> alerts tracking-service's owners
#   scripts/demo.sh ask ["question"]
#   scripts/demo.sh status   list registered services
#
# Env: CONTRACTGUARD_URL (default http://localhost:8000) and CONTRACTGUARD_TOKEN (asked for if unset).
# `reset` deletes data in the database named by DATABASE_URL_UNPOOLED/DATABASE_URL in .env (or the env).
# The service repos are expected next to this one (override with SERVICES_DIR). Their files are not changed.
# Needs curl, jq and uv.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
SERVICES_DIR="${SERVICES_DIR:-$(cd "$ROOT/.." && pwd)}"
SHIPMENT="$SERVICES_DIR/shipment-service"
TRACKING="$SERVICES_DIR/tracking-service"
CHECK="$ROOT/scripts/contractguard-check.sh"
export CONTRACTGUARD_URL="${CONTRACTGUARD_URL:-http://localhost:8000}"
export PYTHONPATH="$ROOT${PYTHONPATH:+:$PYTHONPATH}"  # so scripts/demo_db.py can import app
CONTRACTGUARD_URL="${CONTRACTGUARD_URL%/}"

bold() { printf '\n\033[1m%s\033[0m\n' "$*"; }

need_token() {
  if [[ -z "${CONTRACTGUARD_TOKEN:-}" ]]; then
    read -rsp "API token for $CONTRACTGUARD_URL: " CONTRACTGUARD_TOKEN; echo
  fi
  export CONTRACTGUARD_TOKEN
}

wake() {
  printf 'Waiting for %s ' "$CONTRACTGUARD_URL"
  for _ in $(seq 1 45); do
    if curl -sf "$CONTRACTGUARD_URL/ready" >/dev/null; then echo "ready"; return; fi
    printf '.'; sleep 2
  done
  echo; echo "Service is not ready (a sleeping free instance can take a minute; try again)."; exit 2
}

renamed_copy() {
  local dir; dir="$(mktemp -d)"
  cp "$SHIPMENT/consumers.yaml" "$dir/"
  (cd "$ROOT" && uv run -q python scripts/demo_db.py rename-status "$SHIPMENT/openapi.yaml" "$dir/openapi.yaml") || return 1
  echo "$dir"
}

register() {  # register <repo dir> <service> <version> [git sha]
  (cd "$1" && SERVICE_NAME="$2" MODE=register VERSION="$3" GIT_SHA="${4:-}" BRANCH=main "$CHECK")
}

cmd="${1:-help}"
case "$cmd" in
  reset)
    host="$(cd "$ROOT" && uv run -q python -c 'from app.config import Settings; from psycopg.conninfo import conninfo_to_dict as d; s=Settings(); print(d(s.database_url_unpooled or s.database_url).get("host"))')"
    if [[ "${2:-}" != "--yes" ]]; then
      read -rp "Delete ALL ContractGuard data in the database on $host? Type 'reset' to continue: " answer
      [[ "$answer" == "reset" ]] || { echo "Cancelled."; exit 1; }
    fi
    need_token; wake
    (cd "$ROOT" && uv run -q python scripts/demo_db.py reset)
    bold "Registering tracking-service 1.0.0"
    register "$TRACKING" tracking-service 1.0.0 "$(git -C "$TRACKING" rev-parse HEAD 2>/dev/null || true)"
    bold "Registering shipment-service 1.0.0"
    register "$SHIPMENT" shipment-service 1.0.0 "$(git -C "$SHIPMENT" rev-parse HEAD 2>/dev/null || true)"
    bold "Baseline ready. Open $CONTRACTGUARD_URL"
    ;;
  check)
    need_token; wake
    dir="$(renamed_copy)" || { echo "Could not prepare the changed spec."; exit 2; }
    bold "Pull request check: shipment-service renames Shipment.status -> shipmentStatus"
    set +e; (cd "$dir" && SERVICE_NAME=shipment-service MODE=check "$CHECK"); code=$?; set -e
    bold "CI exit code: $code $([[ $code == 1 ]] && echo '(build fails, as it should)')"
    ;;
  break)
    need_token; wake
    dir="$(renamed_copy)" || { echo "Could not prepare the changed spec."; exit 2; }
    bold "Merged anyway: registering shipment-service 1.1.0"
    (cd "$dir" && SERVICE_NAME=shipment-service MODE=register VERSION=1.1.0 BRANCH=main "$CHECK" >/dev/null)
    curl -sS "$CONTRACTGUARD_URL/services/shipment-service/versions?limit=1" \
      -H "Authorization: Bearer $CONTRACTGUARD_TOKEN" | jq -r '.[0] | "Version \(.version): \(.breaking) breaking, \(.warnings) warnings"'
    bold "Open $CONTRACTGUARD_URL/#/services/shipment-service"
    ;;
  ask)
    need_token; wake
    question="${2:-Which breaking changes in shipment-service affect tracking-service?}"
    bold "Q: $question"
    curl -sS "$CONTRACTGUARD_URL/ask" -H "Authorization: Bearer $CONTRACTGUARD_TOKEN" -H 'Content-Type: application/json' \
      -d "$(jq -n --arg q "$question" '{question: $q, k: 6}')" |
      jq -r '(.answer // ("(no answer: " + (.answerError // "unknown") + ")")),
             "", "Sources:", (.sources[] | "  [\(.index + 1)] v\(.version) \(.title)")'
    ;;
  status)
    need_token
    curl -sS "$CONTRACTGUARD_URL/services" -H "Authorization: Bearer $CONTRACTGUARD_TOKEN" |
      jq -r '.[] | "\(.name)\t\(.latestVersion // "-")\tconsumers: \(.httpConsumers | keys | join(", ") | if . == "" then "none" else . end)"'
    ;;
  *)
    sed -n '2,13p' "$0" | sed 's/^# \{0,1\}//'
    ;;
esac
