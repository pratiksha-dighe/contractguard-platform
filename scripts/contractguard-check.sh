#!/usr/bin/env bash
# CI step for a service that publishes an OpenAPI contract.
#
#   On a merge/pull request: POST /diff against the latest registered contract; fail on breaking changes.
#   On the main branch:      POST /contracts to register the new version (alerts affected consumers).
#
# Env: CONTRACTGUARD_URL, CONTRACTGUARD_TOKEN, SERVICE_NAME, MODE=check|register,
#      SPEC_FILE (default openapi.yaml), CONSUMERS_FILE (default consumers.yaml), VERSION, GIT_SHA, BRANCH.
# Needs curl and jq.
set -euo pipefail

: "${CONTRACTGUARD_URL:?}" "${CONTRACTGUARD_TOKEN:?}" "${SERVICE_NAME:?}"
MODE="${MODE:-check}"
SPEC_FILE="${SPEC_FILE:-openapi.yaml}"
CONSUMERS_FILE="${CONSUMERS_FILE:-consumers.yaml}"

consumers='null'
[[ -f "$CONSUMERS_FILE" ]] && consumers="$(jq -Rs . <"$CONSUMERS_FILE")"

if [[ "$MODE" == "register" ]]; then
  body="$(jq -n --arg service "$SERVICE_NAME" --rawfile spec "$SPEC_FILE" --argjson consumers "$consumers" \
    --arg version "${VERSION:-}" --arg sha "${GIT_SHA:-}" --arg branch "${BRANCH:-}" \
    '{service: $service, spec: $spec, consumers: $consumers,
      version: ($version | if . == "" then null else . end),
      gitSha: ($sha | if . == "" then null else . end),
      branch: ($branch | if . == "" then null else . end)}')"
  path=/contracts
else
  body="$(jq -n --arg service "$SERVICE_NAME" --rawfile spec "$SPEC_FILE" --argjson consumers "$consumers" \
    '{service: $service, newSpec: $spec, consumers: $consumers}')"
  path=/diff
fi

response="$(mktemp)"
status="$(curl -sS -o "$response" -w '%{http_code}' -X POST "$CONTRACTGUARD_URL$path" \
  -H "Authorization: Bearer $CONTRACTGUARD_TOKEN" -H 'Content-Type: application/json' --data-binary "$body")"

if [[ "$MODE" == "check" && "$status" == "404" ]]; then
  echo "No contract registered yet for $SERVICE_NAME; nothing to compare."
  exit 0
fi
if [[ "$status" != 2* ]]; then
  echo "ContractGuard returned HTTP $status:"; cat "$response"; exit 2
fi

jq -r '.changes[] | "[\(.severity | ascii_upcase)] \(.endpoint // "-"): \(.message)" +
  (if (.impactedConsumers | length) > 0 then "  (affects: \(.impactedConsumers | join(", ")))" else "" end)' "$response"
jq -r '"Summary: \(.summary.breaking) breaking, \(.summary.warning) warning, \(.summary.info) info"' "$response"

if [[ "$MODE" == "check" && "$(jq -r .hasBreakingChanges "$response")" == "true" ]]; then
  echo "Breaking contract changes found. Coordinate with the affected consumers before merging."
  exit 1
fi
